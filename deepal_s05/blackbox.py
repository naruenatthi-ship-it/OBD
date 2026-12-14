"""Replay the rolling minute either side of a trigger from the Pi's drive log."""

from bisect import bisect_left, bisect_right
from collections import deque
import re

from . import dtc, predict

TRACES = {"power": "กำลังแพ็ก (kW)", "pack_voltage": "แรงดันแพ็ก (V)",
          "speed_kmh": "ความเร็ว (กม./ชม.)", "motor_temp": "มอเตอร์ (°C)",
          "batt_temp_max": "แบตเตอรี่ (°C)", "inverter_temp": "อินเวอร์เตอร์ (°C)"}


def dtc_events(folder):
    # Keep a separate last successful scan for each ECU. A missing reply
    # followed by a known code is not evidence of a new fault.
    last, events = {}, []
    scans = dtc.load_history(folder / "dtc_history.json")
    for scan in scans if isinstance(scans, list) else []:
        try:
            at = predict.parse_time(scan["time"])
            if not at or at.tzinfo:
                continue
            current = {h: set() for h in scan["answered"] if re.fullmatch("7[0-9A-F]{2}", h)}
            for c in scan["codes"]:
                if re.fullmatch("[PCBU][0-3][0-9A-F]{3}(-[0-9A-F]{2})?", c["code"]):
                    current[c["header"]].add(c["code"])
        except (KeyError, TypeError):
            continue
        new = sorted(h + " " + code for h in current if h in last
                     for code in current[h] - last[h])
        if new:
            events.append([at.isoformat(), "ตรวจพบ DTC ใหม่ " + ", ".join(new[:6])])
        last.update(current)
    return events


def triggers(rows):
    recent, sent = deque(), {}
    for r in rows:
        t = r["_t"]
        while recent and (t - recent[0]["_t"]).total_seconds() > 60:
            recent.popleft()
        if recent and (t - recent[-1]["_t"]).total_seconds() > 20:
            recent.clear()
        keys = []
        if recent:
            a = recent[-1]
            p, q = a["power"], r["power"]
            if (a["motor_rpm"] is not None and r["motor_rpm"] is not None and
                    a["motor_torque"] is not None and r["motor_torque"] is not None):
                before = abs(a["motor_rpm"]) * a["motor_torque"] / 9550
                after = abs(r["motor_rpm"]) * r["motor_torque"] / 9550
                if before >= 30 and after <= before * .45 and (r["speed_kmh"] or 0) >= 15:
                    keys.append("กำลังมอเตอร์โดยประมาณลดเร็ว")
            if None not in (p, q):
                if p >= 30 and q <= 0.45 * p and (r["speed_kmh"] or 0) >= 15:
                    keys.append("กำลังจ่ายจากแพ็กลดเร็ว")
                if (p < -3 and q > -1 and r["soc"] < 99 and
                        all(x["speed_kmh"] is not None and x["speed_kmh"] < 2
                            and x["power"] is not None and x["power"] < -2
                            for x in recent) and (t - recent[0]["_t"]).total_seconds() >= 30
                        and r["speed_kmh"] is not None and r["speed_kmh"] < 2):
                    keys.append("การชาร์จหยุดก่อนเต็ม")
            if None not in (a["pack_voltage"], r["pack_voltage"]) and (
                    a["pack_voltage"] - r["pack_voltage"] >= 18):
                keys.append("แรงดันแพ็กลดเร็ว")
            for field, limit in (("motor_temp", 10), ("batt_temp_max", 4),
                                 ("inverter_temp", 10)):
                if (r[field] is not None and recent[0][field] is not None and
                        r[field] - recent[0][field] >= limit):
                    keys.append(TRACES[field].split()[0] + " ร้อนขึ้นเร็ว")
        for key in keys:
            if key not in sent or (t - sent[key]).total_seconds() > 120:
                yield r["time"], key
                sent[key] = t
        recent.append(r)


def capture(rows, faults):
    times = [r["_t"].timestamp() for r in rows]
    result = []
    for when, reason in list(triggers(rows)) + faults:
        t = predict.parse_time(when).timestamp()
        lo, hi = bisect_left(times, t - 60), bisect_right(times, t + 60)
        if lo == hi:
            continue
        # Limit replay size on fast loggers and preserve the trigger itself.
        indexes = set(range(lo, hi, max(1, (hi - lo + 59) // 60)))
        indexes.update([hi - 1, min(hi - 1, bisect_left(times, t))])
        series = [[round(times[i] - t, 1)] + [rows[i][k] for k in TRACES]
                  for i in sorted(indexes)]
        result.append({"time": when, "reason": reason, "series": series})
    return sorted(result, key=lambda e: e["time"])[-20:]


def timeline(trips, faults):
    events = {(e["time"], e["reason"]): e for t in trips for e in t["clips"]}
    for when, reason in faults:
        events.setdefault((when, reason), {"time": when, "reason": reason, "series": []})
    return [events[k] for k in sorted(events, reverse=True)[:12]]
