"""Natural experiments from ordinary readings. All labels are observational."""

from collections import Counter, defaultdict
from statistics import median

from . import pids

LABELS = {
    "start": "เริ่มเคลื่อนที่", "accelerate": "เร่งความเร็ว",
    "regen": "ชะลอพร้อมรับไฟกลับ", "load": "โหลดเพิ่มขณะจอด",
    "ac": "เริ่มรับไฟขณะจอด กระแสต่ำ (อาจเป็น AC)",
    "dc": "เริ่มรับไฟขณะจอด กระแสสูง (อาจเป็น DC)",
    "cold": "เริ่มบันทึกหลังพักอย่างน้อย 6 ชั่วโมง",
}


def event(before, after, seconds):
    if not 0 < seconds <= 45:
        return
    old, new = before.get("speed_kmh"), after.get("speed_kmh")
    amps, prev = after.get("pack_current"), before.get("pack_current")
    if old is None or new is None:
        return
    if old < 1 and new >= 5:
        return "start"
    if new - old >= 12 and amps is not None and amps > 10:
        return "accelerate"
    if old - new >= 8 and new >= 2 and amps is not None and amps < -5:
        return "regen"
    if max(old, new) < 1 and None not in (amps, prev):
        if amps < -2 <= prev:
            return "dc" if amps < -pids.DC_CHARGE_A else "ac"
        if 0 <= prev and amps - prev >= 3:
            return "load"


def observations(rows):
    """Match the nearest before/after samples, ignoring unobserved DIDs."""
    counts = Counter()
    changes = defaultdict(Counter)
    last = {}
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        t = b["_t"]
        tag = b.get("lab_event")
        name = tag if tag in LABELS else event(a, b, (t - a["_t"]).total_seconds())
        if not name or name in last and (t - last[name]).total_seconds() < 90:
            continue
        last[name] = t
        counts[name] += 1
        before, after = {}, {}
        for j in range(i - 1, -1, -1):
            if (t - rows[j]["_t"]).total_seconds() > 45:
                break
            for key, raw in rows[j]["raw"].items():
                before.setdefault(key, raw)
        for j in range(i, len(rows)):
            if (rows[j]["_t"] - t).total_seconds() > 45:
                break
            for key, raw in rows[j]["raw"].items():
                after.setdefault(key, raw)
        for key in before.keys() & after.keys():
            if len(before[key]) != len(after[key]):
                continue
            for pos, (old, new) in enumerate(zip(before[key], after[key]), 1):
                diff = new - old
                changes[(name, *key, pos)][(diff > 0) - (diff < 0)] += 1
    return dict(counts), [[*key, c[1], c[-1], c[0]] for key, c in changes.items()]


def event_report(trips):
    total = Counter()
    signals = defaultdict(Counter)
    for trip in trips:
        total.update(trip["events"])
        for name, header, did, pos, up, down, same in trip["changes"]:
            counts = signals[(name, header, did, pos)]
            counts.update(up=up, down=down, same=same, sessions=1)
    candidates = []
    for (name, header, did, pos), counts in signals.items():
        n = counts["up"] + counts["down"] + counts["same"]
        hits = max(counts["up"], counts["down"])
        if hits < 4 or hits / n < 0.8 or counts["sessions"] < 2:
            continue
        direction = "เพิ่ม" if counts["up"] > counts["down"] else "ลด"
        candidates.append((hits, header + "_" + did,
                           "%s %s ไบต์ %d %sเมื่อ%s %d จาก %d ครั้ง" %
                           (header, did, pos, direction, LABELS[name], hits, n)))
    leads = {}
    for _, key, text in sorted(candidates, reverse=True):
        leads.setdefault(key, text)
    # A long gap is a cold-start proxy. Compare the first minute against
    # the pack thermometer over multiple different starting temperatures.
    cold = defaultdict(list)
    for a, b in zip(trips, trips[1:]):
        if b["start_s"] - a["end_s"] >= 21600:
            total["cold"] += 1
            for header, did, pos, offset, temp, reference in b["cold"]:
                cold[header, did, pos, offset].append((temp, reference))
    for (header, did, pos, offset), pairs in cold.items():
        refs = [ref for _, ref in pairs]
        hits = sum(abs(temp - ref) <= 3 for temp, ref in pairs)
        if hits >= 3 and hits >= len(pairs) * 0.8 and max(refs) - min(refs) >= 4:
            leads.setdefault(header + "_" + did,
                             "%s %s ไบต์ %d ลบ %d ใกล้อุณหภูมิแบตหลังพักยาว"
                             " ±3 °C ใน %d จาก %d ครั้ง" %
                             (header, did, pos, offset, hits, len(pairs)))
    return dict(total), dict(list(leads.items())[:12])


def startup_readings(rows):
    seen = set()
    readings = []
    for row in rows:
        if (row["_t"] - rows[0]["_t"]).total_seconds() > 60:
            break
        reference = row["batt_temp_max"]
        if reference is None:
            continue
        for key, raw in row["raw"].items():
            if key in seen:
                continue
            seen.add(key)
            for pos, byte in enumerate(raw, 1):
                for offset in (40, 50):
                    readings.append([*key, pos, offset, byte - offset, reference])
    return readings


def split_power(a, b, dt):
    """Integrate a linear ramp on each side of zero; both results in kWh."""
    if a * b < 0:
        positive = max(a, b) ** 2 / abs(a - b)
        negative = min(a, b) ** 2 / abs(a - b)
    else:
        positive, negative = max(a + b, 0), max(-a - b, 0)
    return positive * dt / 7200, negative * dt / 7200


def energy_windows(rows):
    """Independent F264 intervals. Integrate signed terminal power, never
    extrapolate across missing measurements or a gap in a drive."""
    samples = []
    start = None
    energy = 0
    previous = None
    for r in rows:
        power = r.get("power")
        if power is None:
            start = previous = None
            continue
        if previous is not None:
            dt = (r["_t"] - previous["_t"]).total_seconds()
            if 0 < dt <= 45:
                energy += (previous["power"] + power) * dt / 7200
            else:
                start = None
        previous = r
        raw = r.get("f264")
        if raw is None:
            continue
        if start is None:
            start, energy = raw, 0
        elif abs(energy) >= 0.5:
            samples.append([start - raw, round(energy, 4)])
            start, energy = raw, 0
    return samples


def hypotheses(trips):
    blocks = [t["windows"] for t in trips if t["windows"]]
    samples = [point for block in blocks for point in block]
    # Fit the sign and scale on early sessions and freeze them for testing.
    # Compare the learned scale with two existing energy interpretations.
    if len(blocks) < 2 or len(samples) < 6:
        return [], len(samples)
    cut = len(blocks) // 2
    train = [pair for block in blocks[:cut] for pair in block]
    test = [pair for block in blocks[cut:] for pair in block]
    if min(len(train), len(test)) < 3:
        return [], len(samples)
    formulas = [("พลังงานคงเหลือ × 0.01 kWh ต่อหน่วย", 0.01),
                ("พลังงานที่ใช้ไป × 0.001 kWh ต่อหน่วย", -0.001)]
    inferred = [kwh / delta for delta, kwh in train if delta]
    if len(inferred) >= 3:
        factor = median(inferred)
        formulas.append(("สูตรจากทริปก่อนหน้า Δค่าดิบ × %.5g kWh" % factor, factor))
    results = []
    for label, scale in formulas:
        errors = [abs(delta * scale - kwh) / abs(kwh) for delta, kwh in test]
        typical = median(errors)
        hits = sum(e <= 0.2 for e in errors)
        status = "มีข้อมูลสนับสนุน" if hits >= 0.8 * len(test) else (
            "ข้อมูลขัดแย้ง" if typical > 0.4 else "ยังสรุปไม่ได้")
        results.append("%s · %s · คลาดเคลื่อนมัธยฐาน %.1f%% (%d ช่วงทดสอบ)"
                       % (label, status, typical * 100, len(test)))
    if sum(abs(delta) > 0 for delta, _ in test) >= 3:
        results.append("ค่าดิบเปลี่ยนหลายครั้งในช่วงสั้น จึงไม่ควรใช้เป็นค่า"
                       "สุขภาพแบตเตอรี่โดยตรง")
    return results, len(samples)
