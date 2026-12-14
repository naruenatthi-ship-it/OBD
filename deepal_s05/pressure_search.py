"""Look for four related tyre-like signals in ordinary drive logs.

No pressure scale or wheel assignment is assumed. A match is experimental:
other groups (notably pack temperatures) can also rise slowly during a drive.
"""

from collections import Counter, defaultdict, namedtuple
from statistics import median

from .reverse import pearson

Trace = namedtuple("Trace", "start end cold hot counter")

MIN_POINTS = 6
MIN_DRIVE_S = 300
MAX_GAP_S = 300
COOL_S = 4 * 3600


def _traces(points):
    """Slowly varying channels, indexed by (encoding, byte offset)."""
    if len(points) < MIN_POINTS:
        return {}
    # A long gap could itself account for a change. Keep one continuous
    # run per DID so a power interruption cannot count as warming up.
    runs = []
    for t, speed, raw in points:
        if not runs or t - runs[-1][-1][0] > MAX_GAP_S:
            runs.append([])
        if not runs[-1] or t > runs[-1][-1][0]:
            runs[-1].append((t, speed, raw))
    run = max(runs, key=lambda r: r[-1][0] - r[0][0])
    start, end = run[0][0], run[-1][0]
    if len(run) < MIN_POINTS or end - start < MIN_DRIVE_S:
        return {}
    speeds = [v for _, v, _ in run if v is not None]
    if sum(v >= 10 for v in speeds) < 3:
        return {}
    width = len(run[0][2])
    if any(len(raw) != width for _, _, raw in run):
        return {}
    traces = {}
    edge = max(2, len(run) // 5)
    for encoding, size in (("u8", 1), ("big", 2), ("little", 2)):
        for pos in range(width - size + 1):
            if size == 1:
                values = [raw[pos] for _, _, raw in run]
            else:
                values = [int.from_bytes(raw[pos:pos + 2], encoding)
                          for _, _, raw in run]
                # Avoid aliases of one-byte values padded with zeroes.
                if max(values) < 256 or len({x % 256 for x in values}) == 1:
                    continue
            if min(values) < 12 or max(values) > (254 if size == 1 else 5000):
                continue
            first, last = median(values[:edge]), median(values[-edge:])
            if last <= first or last > first * 1.6:
                continue
            jumps = [b - a for a, b in zip(values, values[1:])]
            if max(map(abs, jumps)) > first * 0.10:
                continue  # implausibly fast change
            if sum(map(abs, jumps)) > 4 * (last - first) + 2:
                continue
            same_time = [x for (_, v, _), x in zip(run, values) if v is not None]
            if max(speeds) - min(speeds) >= 15 and \
                    abs(pearson(speeds, same_time)) > 0.9:
                continue  # wheel speed follows acceleration immediately
            traces[encoding, pos] = Trace(start, end, first, last,
                                          len(set(jumps)) == 1)
    return traces


def _layouts(key, channels):
    """Four adjacent/strided fields, or one field in four successive DIDs."""
    header, did = key
    following = [(header, "%04X" % (int(did, 16) + i)) for i in range(4)]
    separate = all(k in channels for k in following)
    for encoding, pos in channels[key]:
        for stride in (1, 2, 3, 4):
            if stride == 1 and encoding != "u8":
                continue
            offsets = [pos + stride * i for i in range(4)]
            if all((encoding, p) in channels[key] for p in offsets):
                yield encoding, [key] * 4, offsets
        if separate and all((encoding, pos) in channels[k] for k in following):
            yield encoding, following, [pos] * 4


def _temperature(channels, encoding, keys, offsets, changes):
    """Look for four nearby, distinct temperature-like bytes. A common
    candidate temperature encoding is °C + 40; never assume it is proven."""
    size = 1 if encoding == "u8" else 2
    occupied = {(k, pos + i) for k, pos in zip(keys, offsets) for i in range(size)}
    for shift in (size, -1, 4 * size, -4):
        fields = [(k, pos + shift) for k, pos in zip(keys, offsets)]
        if occupied.intersection(fields):
            continue
        temps = [channels[k].get(("u8", p)) for k, p in fields]
        if not all(temps):
            continue
        rises = [t.hot - t.cold for t in temps]
        if all(40 <= t.cold < t.hot <= 130 for t in temps) and \
                max(rises) <= 35 and median(rises) >= 2:
            # The ideal gas law predicts an absolute temperature rise of
            # roughly 2/3 of the fractional *gauge* pressure rise.
            predicted = [ratio * (t.cold + 233.15) * 0.67
                         for ratio, t in zip(changes, temps)]
            if sum(abs(x - y) <= max(2, 0.4 * x)
                   for x, y in zip(predicted, rises)) >= 3:
                return shift
    return None


def summarize(rows):
    """Return compact JSON-safe evidence for one trip, never raw frames."""
    points = defaultdict(list)
    for row in rows:
        when = row.get("_t")
        if when is None:
            continue
        t = when.toordinal() * 86400 + when.hour * 3600 + when.minute * 60 + when.second
        for key, raw in row.get("raw", {}).items():
            if raw and len(raw) <= 32:
                points[key].append((t, row.get("speed_kmh"), raw))
    channels = {key: _traces(series) for key, series in points.items()}
    result = {}
    for key, traces in channels.items():
        if not traces:
            continue
        for encoding, keys, offsets in _layouts(key, channels):
            group = [channels[k][encoding, pos] for k, pos in zip(keys, offsets)]
            start, end, cold, hot, counters = zip(*group)
            if all(counters) or min(end) - max(start) < MIN_DRIVE_S:
                continue
            if max(cold) > min(cold) * 1.25 or max(hot) > min(hot) * 1.25:
                continue
            if len(set(zip(cold, hot))) == 1:
                continue  # four copies of a single channel
            changes = [(b - a) / a for a, b in zip(cold, hot)]
            if min(changes) < 0.005 or max(changes) > 0.19 or \
                    max(changes) - min(changes) > 0.09:
                continue
            names = list(dict.fromkeys("%s_%s" % k for k in keys))
            position = ",".join(str(p + 1) for p in sorted(set(offsets)))
            label = "%s/%s/%s" % ("+".join(names), encoding, position)
            result[label] = {
                "begin": min(start), "end": max(end),
                "cold": cold, "hot": hot,
                "temp": _temperature(channels, encoding, keys, offsets, changes),
            }
    return result


def rank(summaries):
    """Require independent warming trips separated by a cold restart."""
    evidence = defaultdict(list)
    for summary in summaries:
        for label, item in summary.items():
            trips = evidence[label]
            if not trips or item["begin"] > trips[-1]["end"]:
                trips.append(item)
    scored = []
    for label, trips in evidence.items():
        cooled = 0
        for before, after in zip(trips, trips[1:]):
            if after["begin"] - before["end"] < COOL_S:
                continue
            drops = [(a - b) / a for a, b in zip(before["hot"], after["cold"])]
            if sum(0.005 <= d <= 0.2 for d in drops) >= 3:
                cooled += 1
        if not cooled:
            continue
        names, encoding, position = label.split("/")
        keys = names.split("+")
        location = keys[0].replace("_", " ")
        if len(keys) > 1:
            location += "–" + keys[-1].split("_")[1]
        kind = {"u8": "8 บิต", "big": "16 บิต สูงก่อน", "little": "16 บิต ต่ำก่อน"}
        text = ("%s · ไบต์ %s (%s) · 4 ค่าเพิ่มช้า ๆ ใน %d ทริป "
                "ลดหลังเว้น ≥4 ชม. %d ครั้ง" %
                (location, position, kind[encoding], len(trips), cooled))
        shifts = Counter(t["temp"] for t in trips if t["temp"] is not None)
        shift, paired = shifts.most_common(1)[0] if shifts else (0, 0)
        if paired >= 2:
            text += " · อาจมีอุณหภูมิคู่กันที่ระยะ %+d ไบต์" % shift
        text += " · อาจเป็นลมยาง ยังไม่ยืนยัน"
        scored.append(((cooled, paired, len(trips)), {"keys": keys, "text": text}))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [candidate for _, candidate in scored[:5]]
