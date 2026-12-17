"""Test fixed BMS hypotheses against independent S05 measurements.

No new decoder, threshold or alert is inferred from these tests.
"""

from collections import defaultdict

from .road_events import split_power

# F250..F253 are extrema. Test whether the next four bytes identify
# the corresponding sensors, using the order of the existing arrays.
INDEX = {"F254": "เซลล์แรงดันสูงสุด", "F255": "เซลล์แรงดันต่ำสุด",
         "F256": "จุดร้อนสุด", "F257": "จุดเย็นสุด"}
PROBES = tuple(("7A1", did) for did in INDEX if did != "F255")
TEMPS = ["temps_%d" % i for i in range(1, 17)] + [
    "bms_temp_%d" % i for i in range(1, 5)]


def positions(row, record):
    """Only called for a complete, fresh sweep. Keep ties, not just the first."""
    matches = {}
    for did in INDEX:
        raw = record["raw"].get(("7A1", did))
        if raw is not None:
            if len(raw) != 1:
                continue
            index = raw[0]
        elif did == "F255":
            # Old CSV files retained the legacy conversion, not the byte.
            try:
                value = float(row["charge_temp"]) * 1.8 + 32
                index = round(value)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not 0 <= index <= 255 or abs(index - value) > .001:
                continue
        else:
            continue
        if did in ("F254", "F255"):
            values = [round(v * 1000) for v in record["cells"]]
        else:
            try:
                values = [float(row[k]) for k in TEMPS]
            except (ValueError, KeyError, TypeError):
                continue
            if not all(-40 <= t <= 90 and t.is_integer() for t in values):
                continue
        bound = (max if did in ("F254", "F256") else min)(values)
        # An all-equal pack or a large tie is not useful validation.
        if values.count(bound) > len(values) // 4:
            continue
        hit = 1 <= index <= len(values) and values[index - 1] == bound
        matches[did] = index if hit else 0
    return matches


def summarize(rows):
    observed = defaultdict(list)
    for r in rows:
        for did, match in r.get("positions", {}).items():
            observed[did].append(match)
    return {did: [len(values), sum(bool(i) for i in values), sorted(set(values) - {0})]
            for did, values in observed.items()}


def counters(rows):
    """Compare a whole-kWh counter with both directions of pack energy.

    A one-unit step can be pure rounding. Use non-overlapping intervals
    large enough to separate the two predictions. Reject resets and gaps.
    """
    out = []
    start = previous = None
    for r in rows:
        raw = r.get("f264")
        if r["power"] is None:
            previous = start = None
            continue
        if previous is not None and start is not None:
            dt = (r["_t"] - previous["_t"]).total_seconds()
            if not 0 < dt <= 30 or (r["_t"] - seen).total_seconds() > 120:
                start = None
            else:
                used, gained = split_power(previous["power"], r["power"], dt)
                draw += used
                charge += gained
        previous = r
        if raw is None:
            continue
        seen = r["_t"]
        if start is not None and raw >= last:
            last = raw
            if abs(draw - charge) < 5:
                continue
            out.append([raw - start, round(draw, 3), round(charge, 3)])
        start = last = raw
        draw = charge = 0
    return out


def report(trips):
    notes, leads = [], []
    for did, label in INDEX.items():
        samples = [(t["time"][:10], t["positions"][did]) for t in trips if did in t["positions"]]
        if not samples:
            continue
        n = sum(s[0] for _, s in samples)
        hits = sum(s[1] for _, s in samples)
        distinct = {i for _, s in samples for i in s[2]}
        days = {day for day, s in samples if s[1]}
        # Repeatedly pointing at the same cell does not establish a mapping.
        ready = n >= 12 and len(days) >= 2 and len(distinct) >= 3 and hits >= .85*n
        status = "มีเบาะแส ยังไม่ยืนยัน" if ready else (
            "ข้อมูลขัดแย้ง" if n >= 12 and hits < .5*n else "ยังสรุปไม่ได้")
        notes.append("%s เทียบหมายเลข%s ตรง %d/%d รอบ · %s" %
                     (did, label, hits, n, status))
        if ready:
            leads.append(notes[-1])
    windows = [(t["time"][:10], w) for t in trips for w in t["counters"]]
    if windows:
        for col, direction in ((1, "จ่ายออก"), (2, "รับเข้า")):
            good = [(day, w) for day, w in windows if abs(w[0]-w[col]) <= 1 + .1*w[col]]
            # Require actual increases as well as a check in the other direction.
            active = [(d, w) for d, w in good if w[col] > w[3-col] and w[0] > 0]
            ready = (len(active) >= 3 and len({d for d, _ in active}) >= 2 and
                     any(w[col] < w[3-col] for _, w in good) and len(good) >= .85*len(windows))
            status = "มีเบาะแส ยังไม่ยืนยัน" if ready else "ยังสรุปไม่ได้"
            notes.append("F264 เทียบไฟ%sสะสมที่ 1 kWh ต่อหน่วย ใกล้เคียง %d/%d ช่วง · %s" %
                         (direction, len(good), len(windows), status))
            if ready:
                leads.append(notes[-1])
    return {"notes": notes, "leads": leads}
