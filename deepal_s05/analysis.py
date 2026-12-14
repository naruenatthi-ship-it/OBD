"""Offline helpers: spot cell-voltage-like data and summarise sniffed
diagnostic traffic (ISO-TP over 11-bit CAN)."""

import math
import re

from . import pids

# UDS request service ids and their names (requests 0x10-0x3E)
SERVICE_NAMES = {
    0x10: "DiagnosticSessionControl",
    0x11: "ECUReset",
    0x14: "ClearDiagnosticInformation",
    0x19: "ReadDTCInformation",
    0x22: "ReadDataByIdentifier",
    0x23: "ReadMemoryByAddress",
    0x27: "SecurityAccess",
    0x28: "CommunicationControl",
    0x2E: "WriteDataByIdentifier",
    0x2F: "InputOutputControl",
    0x31: "RoutineControl",
    0x34: "RequestDownload",
    0x3E: "TesterPresent",
    0x85: "ControlDTCSetting",
}


def find_cell_run(data, lo_mv=2500, hi_mv=4300, min_run=8, max_spread_mv=400):
    """Longest run of big-endian 16-bit values that look like cell voltages
    in mV. Returns dict(offset, count, min_v, max_v) or None."""
    best = None
    for align in (0, 1):
        run_start, values = None, []
        for pos in range(align, len(data) - 1, 2):
            v = data[pos] << 8 | data[pos + 1]
            if lo_mv <= v <= hi_mv:
                if run_start is None:
                    run_start, values = pos, []
                values.append(v)
                continue
            best = _better(best, run_start, values, min_run, max_spread_mv)
            run_start, values = None, []
        best = _better(best, run_start, values, min_run, max_spread_mv)
    return best


def _better(best, start, values, min_run, max_spread_mv):
    if start is None or len(values) < min_run:
        return best
    if max(values) - min(values) > max_spread_mv:
        return best
    if best and best["count"] >= len(values):
        return best
    return {"offset": start, "count": len(values),
            "min_v": min(values) / 1000, "max_v": max(values) / 1000}


def describe_cell_run(run):
    return "อาจเป็นแรงดันรายเซลล์: %d ค่า %.3f-%.3f V (เริ่มไบต์ที่ %d)" % (
        run["count"], run["min_v"], run["max_v"], run["offset"])


LINE_RE = re.compile(r"^([0-9A-F]{3})((?:[0-9A-F]{2}){1,8})$")


def parse_sniff_line(line):
    """'7A1 03 22 F2 2F 00 00 00 00' (ATCAF0, ATH1) -> ('7A1', bytes)."""
    compact = line.replace(" ", "").upper()
    m = LINE_RE.match(compact)
    if not m:
        return None
    return m.group(1), bytes.fromhex(m.group(2))


def reassemble(frames):
    """Join raw ISO-TP frames [(time, can_id, data)] into messages
    [(time, can_id, payload)]. Flow-control frames are dropped."""
    pending = {}
    out = []
    for t, can_id, data in frames:
        if not data:
            continue
        kind = data[0] >> 4
        if kind == 0:
            length = data[0] & 0x0F
            if 0 < length <= len(data) - 1:
                out.append((t, can_id, bytes(data[1:1 + length])))
        elif kind == 1 and len(data) >= 2:
            length = ((data[0] & 0x0F) << 8) | data[1]
            pending[can_id] = [t, length, bytearray(data[2:])]
        elif kind == 2 and can_id in pending:
            entry = pending[can_id]
            entry[2].extend(data[1:])
            if len(entry[2]) >= entry[1]:
                out.append((entry[0], can_id, bytes(entry[2][:entry[1]])))
                del pending[can_id]
    return out


def is_request(payload):
    sid = payload[0]
    return 0x01 <= sid <= 0x0A or 0x10 <= sid <= 0x3E or sid == 0x85


def request_key(payload):
    """Requests are grouped by service plus identifier where there is one."""
    sid = payload[0]
    if sid in (0x22, 0x2E, 0x2F) and len(payload) >= 3:
        return payload[:3]
    if sid in (0x10, 0x11, 0x19, 0x27, 0x28, 0x3E, 0x85) and len(payload) >= 2:
        return payload[:2]
    if sid == 0x31 and len(payload) >= 4:
        return payload[:4]
    return payload[:1]


def summarise(messages):
    """Pair each request with the next response from request id + 8 and
    group them. Returns a list of dicts sorted by request id and key."""
    groups = {}
    waiting = {}  # response id -> group of the last request
    for t, can_id, payload in messages:
        if not payload:
            continue
        if is_request(payload):
            key = (can_id, request_key(payload))
            g = groups.setdefault(key, {
                "request_id": can_id, "request": payload,
                "service": SERVICE_NAMES.get(payload[0], "0x%02X" % payload[0]),
                "count": 0, "response_id": None, "responses": [],
            })
            g["count"] += 1
            rx = "%03X" % (int(can_id, 16) + 8)
            waiting[rx] = g
        elif can_id in waiting:
            g = waiting.pop(can_id)
            g["response_id"] = can_id
            g["responses"].append(payload)
    result = list(groups.values())
    for g in result:
        last = g["responses"][-1] if g["responses"] else b""
        g["last_response"] = last
        g["cell_run"] = find_cell_run(last) if len(last) > 16 else None
        g["changes"] = len(set(g["responses"])) > 1
    result.sort(key=lambda g: (g["request_id"], g["request"]))
    return result


def read_sniff_log(path):
    """Read a log written by the sniff command: '<seconds>\\t<line>'."""
    frames = []
    with open(path, encoding="utf-8") as f:
        for row in f:
            if row.startswith("#"):
                continue
            t, _, line = row.rstrip("\n").partition("\t")
            parsed = parse_sniff_line(line or t)
            if parsed:
                try:
                    ts = float(t) if line else 0.0
                except ValueError:
                    ts = 0.0
                frames.append((ts, parsed[0], parsed[1]))
    return frames


def linear_fit(xs, ys):
    """Least-squares fit y = a + b*x. Returns (a, b, r2) or None."""
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - a - b * x) ** 2 for x, y in zip(xs, ys))
    r2 = 1 - ss_res / ss_tot if ss_tot else 0.0
    return a, b, r2


def estimate_ir(currents, voltages, min_range_a=20.0):
    """Internal resistance from how voltage moves with current: the slope of
    V against I. The current sign convention does not matter because the
    magnitude of the slope is used. Returns a dict with r_mohm (None when the
    current did not vary enough), r2, n and i_range."""
    i_range = max(currents) - min(currents) if currents else 0.0
    out = {"n": len(currents), "i_range": i_range, "r_mohm": None,
           "r2": None}
    if i_range < min_range_a:
        return out
    fit = linear_fit(currents, voltages)
    if fit is None:
        return out
    out["r_mohm"] = abs(fit[1]) * 1000
    out["r2"] = fit[2]
    return out


def balance_status(history, window_s=1800, stable_mv=1.0, full_soc=99):
    """Judge balancing from [(time, soc, delta_mv)] samples, oldest first.

    Returns (state, text) where state is one of: no_data, not_full,
    collecting, improving, rising, stable."""
    usable = [(t, s, d) for t, s, d in history
              if d is not None and s is not None]
    if not usable:
        return "no_data", "ยังไม่มีข้อมูลส่วนต่างแรงดันเซลล์"
    t_now, soc_now, d_now = usable[-1]
    if soc_now < full_soc:
        return "not_full", ("SOC %.0f%% ยังไม่เต็ม BMS จะบาลานซ์ได้ดีตอนใกล้ 100%%"
                            % soc_now)
    full = [x for x in usable if x[1] >= full_soc]
    if t_now - full[0][0] < window_s:
        return "collecting", ("เต็มแล้ว กำลังเก็บข้อมูล (%d/%d นาที) ส่วนต่างตอนนี้ %.1f mV"
                              % ((t_now - full[0][0]) // 60, window_s // 60,
                                 d_now))
    past = [x for x in full if x[0] <= t_now - window_s][-1]
    change = d_now - past[2]
    minutes = (t_now - past[0]) / 60
    if abs(change) <= stable_mv:
        return "stable", ("ส่วนต่างนิ่งแล้วที่ %.1f mV (เปลี่ยนไม่เกิน %.1f mV ใน %.0f นาที)"
                          % (d_now, stable_mv, minutes))
    if change < 0:
        return "improving", ("ส่วนต่างลดลง %.1f mV ใน %.0f นาที (ตอนนี้ %.1f mV) BMS กำลังบาลานซ์"
                             % (-change, minutes, d_now))
    return "rising", ("ส่วนต่างเพิ่มขึ้น %.1f mV ใน %.0f นาที (ตอนนี้ %.1f mV)"
                      % (change, minutes, d_now))


CHARGING_V = 13.2  # above this the DC-DC converter is charging the 12 V


def aux12v_state(v):
    """Rough reading of a 12 V lead-acid battery voltage."""
    if v >= CHARGING_V:
        return "DC-DC กำลังชาร์จแบต 12V (รถตื่นอยู่)"
    if v >= 12.6:
        return "เต็ม"
    if v >= 12.4:
        return "ค่อนข้างดี"
    if v >= 12.2:
        return "ปานกลาง"
    return "ต่ำ ควรตรวจแบต 12V"


def aux12v_summary(readings):
    """[(time, volts)] -> min/max, times the DC-DC switched on, and the
    resting voltage trend in V per hour (readings below CHARGING_V)."""
    if not readings:
        return None
    volts = [v for _, v in readings]
    wakes = sum(1 for (_, a), (_, b) in zip(readings, readings[1:])
                if a < CHARGING_V <= b)
    rest = [(t, v) for t, v in readings if v < CHARGING_V]
    trend = None
    if len(rest) >= 3 and rest[-1][0] - rest[0][0] >= 600:
        fit = linear_fit([(t - rest[0][0]) / 3600 for t, _ in rest],
                         [v for _, v in rest])
        if fit:
            trend = fit[1]
    return {"min": min(volts), "max": max(volts), "wakes": wakes,
            "trend_v_per_h": trend, "n": len(readings),
            "hours": (readings[-1][0] - readings[0][0]) / 3600}


def charge_power_status(samples, expected_kw=None, taper_soc=95, runs=3):
    """Spot an AC charge that delivers less than it should, which is how an
    on-board charger protecting itself from heat shows up.

    samples: [(soc, power_kw)] oldest first; the sign of the power is
    ignored. Returns (state, text) with state ok / taper / low / drop /
    no_data."""
    usable = [(s, abs(p)) for s, p in samples
              if s is not None and p is not None]
    if not usable:
        return "no_data", ""
    soc, kw = usable[-1]
    if soc >= taper_soc:
        return "taper", "SOC สูง กำลังชาร์จลดลงตามปกติ"
    recent = [p for s, p in usable[-runs:] if s < taper_soc]
    if expected_kw and len(recent) >= runs and \
            all(p < 0.75 * expected_kw for p in recent):
        return "low", ("กำลังเข้าแบต %.1f kW ต่ำกว่าที่ควร (~%.1f kW) ต่อเนื่อง"
                       " อาจเป็น OBC ลดกำลังเพราะร้อน หรือไฟบ้านตก"
                       % (kw, expected_kw))
    peak = max((p for s, p in usable if s < taper_soc), default=0)
    if peak > 1 and len(recent) >= runs and \
            all(p < 0.8 * peak for p in recent):
        return "drop", ("กำลังชาร์จลดลง %.0f%% จากสูงสุด %.1f kW ทั้งที่ SOC"
                        " ยังไม่สูง อาจเป็น OBC ลดกำลังเพราะร้อน"
                        % ((1 - kw / peak) * 100, peak))
    return "ok", "กำลังชาร์จ %.1f kW" % kw


def power_drop(samples, taper_soc=95):
    """Largest fall from an earlier peak while SOC < taper_soc, as a
    fraction (0.25 = 25 %), for the report summary."""
    peak, worst = 0.0, 0.0
    for s, p in samples:
        if s is None or p is None or s >= taper_soc:
            continue
        p = abs(p)
        peak = max(peak, p)
        if peak > 1:
            worst = max(worst, 1 - p / peak)
    return worst


def _median(values):
    values = sorted(values)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] +
                                                 values[mid]) / 2


def drive_metrics(samples, rest_a=10.0, min_range_a=20.0):
    """Summarise a drive test from [(time, volts, amps)].

    The sign convention of the current is unknown, so the discharge
    direction is taken from the sample with the lowest voltage (the pack
    sags while it delivers power). Returns None for fewer than 3 samples."""
    if len(samples) < 3:
        return None
    low = min(range(len(samples)), key=lambda k: samples[k][1])
    sign = 1 if samples[low][2] >= 0 else -1
    dis = [(t, v, a * sign) for t, v, a in samples]
    power = [v * a / 1000 for _, v, a in dis]
    rest = [v for _, v, a in dis if abs(a) < rest_a]
    rest_v = _median(rest)
    min_v = min(v for _, v, _ in dis)
    energy = sum((power[k] + power[k + 1]) / 2 *
                 (dis[k + 1][0] - dis[k][0]) / 3600
                 for k in range(len(dis) - 1))
    ir = estimate_ir([a for _, _, a in dis], [v for _, v, _ in dis],
                     min_range_a)
    return {
        "duration_s": dis[-1][0] - dis[0][0],
        "peak_kw": max(power),
        "peak_a": max(a for _, _, a in dis),
        "regen_kw": -min(min(power), 0),
        "min_v": min_v,
        "rest_v": rest_v,
        "sag_v": rest_v - min_v if rest_v is not None else None,
        "energy_kwh": energy,
        "ir_mohm": ir["r_mohm"],
        "ir_r2": ir["r2"],
        "n": len(samples),
    }


def _num(v):
    try:
        value = float(v)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def compare_drivetests(cur, prev):
    """Findings [(level, text)] comparing two drive test rows (dicts of
    numbers or strings, as stored in drivetest_history.csv)."""
    from .alerts import INFO, WARN
    out = []
    if not prev:
        return out
    c = {k: _num(v) for k, v in cur.items()}
    p = {k: _num(v) for k, v in prev.items()}
    soc_ok = c.get("soc_start") is None or p.get("soc_start") is None or \
        abs(c["soc_start"] - p["soc_start"]) <= 15
    temp_ok = c.get("batt_temp_start") is None or \
        p.get("batt_temp_start") is None or \
        abs(c["batt_temp_start"] - p["batt_temp_start"]) <= 8
    if not (soc_ok and temp_ok):
        out.append((INFO, "SOC หรืออุณหภูมิแบตตอนเริ่มต่างจากครั้งก่อนมาก"
                    " ผลเทียบอาจคลาดเคลื่อน (ควรทดสอบที่ SOC/อุณหภูมิใกล้เคียงกัน)"))

    def rel(key):
        if c.get(key) is None or not p.get(key):
            return None
        return (c[key] - p[key]) / abs(p[key])

    r = rel("peak_kw")
    if r is not None and r <= -0.10:
        out.append((WARN, "กำลังสูงสุดลดลง %.0f%% (%.0f -> %.0f kW)" % (
            -r * 100, p["peak_kw"], c["peak_kw"])))
    r = rel("ir_mohm")
    if r is not None and r >= 0.15 and (c.get("ir_r2") or 0) >= 0.5:
        out.append((WARN, "IR แพ็กสูงขึ้น %.0f%% (%.0f -> %.0f mΩ)" % (
            r * 100, p["ir_mohm"], c["ir_mohm"])))
    r = rel("sag_v")
    if r is not None and r >= 0.15:
        out.append((INFO, "แรงดันตกตอนเร่งมากขึ้น (%.1f -> %.1f V)" % (
            p["sag_v"], c["sag_v"])))
    r = rel("wh_per_km")
    if r is not None and r >= 0.10:
        out.append((INFO, "ใช้พลังงานต่อกม. มากขึ้น %.0f%% (%.0f -> %.0f Wh/km)"
                    " (ขึ้นกับสภาพจราจร/อากาศด้วย)" % (
                        r * 100, p["wh_per_km"], c["wh_per_km"])))
    for key in sorted(c):
        if not key.endswith("_rise") or c[key] is None or p.get(key) is None:
            continue
        if c[key] - p[key] >= 5:
            name = key[:-5]
            level = INFO if name.startswith("batt_temp") else WARN
            out.append((level, "%s ร้อนขึ้นระหว่างทดสอบมากกว่าครั้งก่อน"
                        " (+%.0f -> +%.0f °C)" % (name, p[key], c[key])))
    return out


_MOTOR_BY_KEY = {s.key: s for s in pids.MOTOR_SIGNALS}


def motor_reading(row, key):
    """Use the same decoder as the car for raw historical recordings."""
    value = _num(row.get(key))
    if value is not None:
        return value
    signal = _MOTOR_BY_KEY[key]
    raw = row.get("did_%s_%04X" % (signal.header, signal.did))
    if not raw:
        return None
    try:
        return signal.value(bytes.fromhex(raw))
    except (TypeError, ValueError):
        return None


def _odo_km(samples):
    """Distance on the odometer over a trip, when it was read."""
    odo = [s["odo"] for s in samples if s.get("odo")]
    return odo[-1] - odo[0] if len(odo) >= 2 else None


def _drive_sample(row):
    """One drive-log row (dict) -> {t, time, speed, power, ...} or None when
    the row has no usable time, speed or battery power."""
    import datetime
    try:
        t = datetime.datetime.fromisoformat(row["time"]).timestamp()
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None
    speed = _num(row.get("speed_kmh"))
    rpm = motor_reading(row, "motor_rpm")
    if speed is None and rpm is not None:
        speed = abs(rpm) / pids.RPM_PER_KMH
    power = _num(row.get("pack_power_kw"))
    if power is None and _num(row.get("pack_current")) is not None \
            and _num(row.get("pack_voltage")) is not None:
        power = _num(row["pack_current"]) * _num(row["pack_voltage"]) / 1000
    if speed is None or power is None:
        return None
    return {"t": t, "time": row["time"], "speed": speed, "power": power,
            "odo": _num(row.get("odometer_km")),
            "soc": _num(row.get("soc")),
            "motor": _num(row.get("motor_temp")),
            "inverter": _num(row.get("inverter_temp")),
            "batt": _num(row.get("batt_temp_max"))}


def trip_summaries(rows, gap_s=300, max_step_s=30, min_km=0.3):
    """Split drive-log rows (dicts from drive_*.csv) into trips at gaps of
    more than `gap_s` seconds and total distance, energy and peaks.
    Energy is battery-side (V x I, positive = discharge), so it includes
    the air conditioning; regen is the energy that went back in."""
    trips, cur, prev = [], None, None
    for row in rows:
        sample = _drive_sample(row)
        if sample is None:
            continue
        t, speed, power = sample["t"], sample["speed"], sample["power"]
        if cur is None or t < prev["t"] or t - prev["t"] > gap_s:
            cur = {"start": row["time"], "samples": []}
            trips.append(cur)
        elif prev is not None:
            dt = min(t - prev["t"], max_step_s)
            v = (speed + prev["speed"]) / 2
            p = (power + prev["power"]) / 2
            cur["km"] = cur.get("km", 0) + v * dt / 3600
            cur["kwh"] = cur.get("kwh", 0) + p * dt / 3600
            if p < 0:
                cur["regen"] = cur.get("regen", 0) - p * dt / 3600
        cur["samples"].append(sample)
        prev = sample
    out = []
    for trip in trips:
        km = trip.get("km", 0)
        if km < min_km:
            continue
        s = trip["samples"]

        def peak(key):
            vals = [x[key] for x in s if x[key] is not None]
            return max(vals) if vals else None
        out.append({
            "start": trip["start"], "end": s[-1]["time"],
            "minutes": (s[-1]["t"] - s[0]["t"]) / 60, "km": km,
            "kwh": trip.get("kwh", 0), "regen_kwh": trip.get("regen", 0),
            "kwh_100km": trip.get("kwh", 0) / km * 100,
            "max_kmh": peak("speed"), "max_kw": peak("power"),
            "soc_start": s[0]["soc"], "soc_end": s[-1]["soc"],
            "motor_max": peak("motor"), "inverter_max": peak("inverter"),
            "km_odometer": _odo_km(s),
            "batt_max": peak("batt")})
    return out


def steady_windows(samples, window_s=30, spread_kmh=6, max_step_s=10):
    """Stretches of a drive log where the speed held steady (max - min within
    `spread_kmh`, no gap over `max_step_s`) for at least `window_s` seconds.
    Returns [{kmh, kw, sec}] - the speed ramps between them are skipped, so
    the power is a cruise (or standstill) figure, not an acceleration one."""
    out, i, n = [], 0, len(samples)
    while i < n:
        j, lo, hi = i, samples[i]["speed"], samples[i]["speed"]
        while j + 1 < n and samples[j + 1]["t"] - samples[j]["t"] <= max_step_s:
            nlo = min(lo, samples[j + 1]["speed"])
            nhi = max(hi, samples[j + 1]["speed"])
            if nhi - nlo > spread_kmh:
                break
            lo, hi, j = nlo, nhi, j + 1
        sec = samples[j]["t"] - samples[i]["t"]
        if j > i and sec >= window_s:
            win = samples[i:j + 1]
            out.append({"kmh": sum(x["speed"] for x in win) / len(win),
                        "kw": sum(x["power"] for x in win) / len(win),
                        "sec": sec})
            i = j + 1
        else:
            i += 1
    return out


def eco_table(groups, window_s=30, spread_kmh=6):
    """groups: {tag: [drive-log rows of one file, ...]} -> {tag: {bin: {sec,
    kw, kmh, kwh_100}}}. Speeds are binned to the nearest 10 km/h (bin 0 =
    standing still, where kwh_100 is None because no distance is covered)."""
    table = {}
    for tag, rows in groups.items():
        samples = [x for x in map(_drive_sample, rows) if x]
        samples.sort(key=lambda x: x["t"])
        acc = {}
        for w in steady_windows(samples, window_s, spread_kmh):
            b = 0 if w["kmh"] < 3 else int(round(w["kmh"] / 10.0)) * 10
            a = acc.setdefault(b, {"sec": 0.0, "kw_s": 0.0, "kmh_s": 0.0})
            a["sec"] += w["sec"]
            a["kw_s"] += w["kw"] * w["sec"]
            a["kmh_s"] += w["kmh"] * w["sec"]
        table[tag] = {}
        for b, a in sorted(acc.items()):
            kw, kmh = a["kw_s"] / a["sec"], a["kmh_s"] / a["sec"]
            table[tag][b] = {"sec": a["sec"], "kw": kw, "kmh": kmh,
                             "kwh_100": kw / kmh * 100 if b else None}
    return table


class DcSession:
    """Live view of a DC fast charge for the assistant card: the power the
    station delivers, the time to a target SOC and the cost so far. update() is called with every
    snapshot; it returns None when the car is not fast charging."""

    END_GAP_S = 120  # no DC sample for this long = session over

    def __init__(self, capacity_kwh, dc_price=7.5, target_soc=80,
                 hot_c=40):
        self.capacity, self.price = capacity_kwh, dc_price
        self.target, self.hot = target_soc, hot_c
        self.reset()

    def reset(self):
        self.kwh, self.last_t, self.start_soc = 0.0, None, None
        self.recent = []  # [(time, supply_kw)]

    def update(self, now, values):
        supply = values.get("dc_supply_kw")
        if supply is None:
            if self.last_t is not None and now - self.last_t > self.END_GAP_S:
                self.reset()
            return None
        soc = values.get("soc")
        if self.last_t is not None and now - self.last_t > self.END_GAP_S:
            self.reset()
        if self.last_t is not None:
            self.kwh += supply * (now - self.last_t) / 3600
        if self.start_soc is None:
            self.start_soc = soc
        self.last_t = now
        self.recent = [(t, p) for t, p in self.recent + [(now, supply)]
                       if now - t <= 120]
        avg = sum(p for _, p in self.recent) / len(self.recent)
        accept = values.get("dc_accept_kw")
        temp = values.get("batt_temp_max")
        state, text = self._verdict(accept, avg, temp)
        eta = None
        if soc is not None and soc < self.target and avg > 1:
            eta = (self.target - soc) / 100 * self.capacity / avg * 60
        return {"accept_kw": accept, "supply_kw": supply, "avg_kw": avg,
                "state": state, "text": text, "soc": soc,
                "target": self.target, "eta_min": eta,
                "reached": soc is not None and soc >= self.target,
                "kwh": self.kwh, "baht": self.kwh * self.price,
                "price": self.price, "temp": temp}

    def _verdict(self, accept, avg, temp):
        # F233 is not what the battery will take: on 13 Nov a station put
        # 79 kW in while it read 47.3, so it is only shown, never judged on
        if temp is not None and temp >= self.hot:
            return "battery_hot", ("ชาร์จเฉลี่ย %.0f kW · แบตร้อน %.0f °C"
                                   " BMS อาจลดกำลังลงเอง" % (avg, temp))
        return "charging", "ชาร์จเฉลี่ย %.0f kW" % avg
