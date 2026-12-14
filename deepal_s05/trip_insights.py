"""Small per-recording features and cross-trip comparisons (S05 Max)."""

from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
from statistics import median

from . import analysis, pids, predict, soh

SPEEDS = (80, 100, 120, 140)


def peak(rows, key):
    return max((r[key] for r in rows if r.get(key) is not None), default=None)


def edge(r):
    return {k: r[k] for k in ("time", "soc", "batt_temp_max", "odometer_km", "speed_kmh")}


def summarize(kind, rows):
    out = {"type": kind, "first": edge(rows[0]), "last": edge(rows[-1])}
    if kind == "idle":
        return out
    m = soh.measure(rows, discharge=kind == "drive", partial=True)
    if m and kind == "drive" and 250 <= m["kwh"] * 1000 / m["ah"] <= 470:
        out["integral"] = [m["gain"], m["ah"], m["kwh"]]
    if m and m["gain"] >= (soh.MIN_DROP if kind == "drive" else soh.MIN_GAIN) and (
            60 <= m["capacity_ah"] <= 180 and 22 <= m["capacity_kwh"] <= 70):
        out["capacity"] = {"kind": m["kind"], "kwh": round(m["capacity_kwh"], 2),
                           "ah": round(m["capacity_ah"], 2)}
    if kind == "drive":
        s = analysis.trip_summaries(rows)
        if s:
            out["trip"] = s[-1]
            out["trip"]["delta"] = peak(rows, "delta")
        out["motor"] = motor_samples(rows)
        eco = analysis.eco_table({"trip": rows})["trip"]
        out["cruise"] = {str(v): entry for v, entry in eco.items()
                         if v in SPEEDS and 4 < entry["kwh_100"] < 60}
    elif sum((r["pack_current"] or 0) < -pids.DC_CHARGE_A for r in rows) >= 3:
        out["dc"] = dc_samples(rows)
    return out


def join_drives(trips):
    """Accumulate short drives up to the measurement threshold. Never
    integrate a gap or combine samples separated by a charge."""
    previous = None
    gain = ah = kwh = 0
    for trip in trips:
        for p in trip["parts"]:
            first = p["first"]
            if previous:
                gap = (datetime.fromisoformat(first["time"]) -
                       datetime.fromisoformat(previous["time"])).total_seconds()
                if not 0 <= gap <= soh.MAX_DRIVE_JOIN_S or first["soc"] > previous["soc"] + 1:
                    gain = ah = kwh = 0
            previous = p["last"]
            if p["type"] == "charge" or "capacity" in p:
                gain = ah = kwh = 0
            elif "integral" in p:
                dg, da, dk = p["integral"]
                gain, ah, kwh = gain + dg, ah + da, kwh + dk
                if gain >= soh.MIN_DROP:
                    if 60 <= ah*100/gain <= 180 and 22 <= kwh*100/gain <= 70:
                        p["capacity"] = {"kind": "ขับ", "kwh": round(kwh*100/gain, 2),
                                         "ah": round(ah*100/gain, 2)}
                    gain = ah = kwh = 0


def motor_samples(rows):
    # Compare similar speed and pack input only. Torque is still experimental.
    groups = defaultdict(list)
    for r in rows:
        rpm, torque, speed, kw = (r[k] for k in
                                  ("motor_rpm", "motor_torque", "speed_kmh", "power"))
        if None in (kw, rpm, torque, speed) or speed < 20 or kw < 10 or torque <= 0:
            continue
        shaft = torque * abs(rpm) / 9550
        if 0.3 <= shaft / kw <= 1.0:
            groups[(round(speed / 20), round(kw / 10))].append((shaft, kw, r))
    return [{"v": v * 20, "kw": k * 10, "n": len(group),
             "ratio": round(100 * median(s / p for s, p, _ in group), 1),
             "loss": round(median(p - s for s, p, _ in group), 1),
             "motor": peak([r for _, _, r in group], "motor_temp"),
             "inv": peak([r for _, _, r in group], "inverter_temp")}
            for (v, k), group in groups.items() if len(group) >= 6]


def motor_report(parts):
    buckets = defaultdict(lambda: defaultdict(list))
    for part in parts:
        for g in part.get("motor", []):
            buckets[g["v"], g["kw"]][part["first"]["time"][:7]].append(g)
    if not buckets:
        return []
    # Use one consistent operating point across months.
    months = max(buckets.values(), key=lambda m: (len(m), sum(map(len, m.values()))))
    history = []
    for month in sorted(months)[-12:]:
        group = months[month]
        central = median(g["ratio"] for g in group)
        record = dict(group[0], month=month, ratio=round(central, 1),
                      n=sum(g["n"] for g in group), motor=peak(group, "motor"),
                      inv=peak(group, "inv"), loss=round(median(g["loss"] for g in group), 1))
        record["watch"] = bool(history and central <= median(x["ratio"] for x in history) - 8
                               and any(record[k] is not None and history[-1][k] is not None
                                       and record[k] >= history[-1][k] + 8
                                       for k in ("motor", "inv")))
        history.append(record)
    return history


def dc_samples(rows):
    bins = defaultdict(list)
    for a, b in zip(rows, rows[1:]):
        dt = (b["_t"] - a["_t"]).total_seconds()
        if dt > 30 or any(r["power"] is None or r["power"] >= -1 or
                          r["speed_kmh"] is None or r["speed_kmh"] > 2 or
                          r["batt_temp_max"] is None for r in (a, b)):
            continue
        if 0 <= b["soc"] - a["soc"] <= 2 and a["soc"] < 100:
            bins[int(a["soc"] // 5) * 5].append(
                (dt, -(a["power"] + b["power"]) / 2, a["batt_temp_max"], a["soc"], b["soc"]))
    out = []
    for band, points in bins.items():
        sec = sum(p[0] for p in points)
        if sec >= 30:
            out.append({"soc": band, "kw": round(sum(p[0]*p[1] for p in points) / sec, 2),
                        "temp": median(p[2] for p in points), "low": min(p[3] for p in points),
                        "high": max(p[4] for p in points)})
    return out


def charging(parts, now, capacity):
    bins = defaultdict(list)
    drops, curve, eta = [], [], {}
    sessions = [p["dc"] for p in parts if p.get("dc")][-30:]
    for i, session in enumerate(sessions):
        for pt in session:
            band = pt["soc"]
            history = [p["kw"] for p in bins[band] if abs(p["temp"] - pt["temp"]) <= 5]
            if i == len(sessions) - 1 and len(history) >= 3 and pt["kw"] < 0.7 * median(history):
                drops.append(band)
            bins[band].append(pt)
    for band in sorted(bins):
        points = [p for p in bins[band] if now["batt_temp_max"] is not None
                  and abs(p["temp"] - now["batt_temp_max"]) <= 5]
        if points:
            curve.append({"soc": band, "n": len(points),
                          "kw": round(median(p["kw"] for p in points), 1),
                          "temp": median(p["temp"] for p in points)})
    for target in (80, 90, 100):
        cursor, minutes = now["soc"], 0
        if cursor >= target:
            continue
        for band in curve:
            if band["soc"] <= cursor < band["soc"] + 5 and cursor < target:
                end = min(band["soc"] + 5, target)
                covered = [p for p in bins[band["soc"]] if p["low"] <= cursor and
                           p["high"] >= end and abs(p["temp"] - now["batt_temp_max"]) <= 5]
                if not covered:
                    break
                minutes += (end - cursor) * capacity * 0.6 / median(p["kw"] for p in covered)
                cursor = end
        if cursor == target:
            eta[str(target)] = round(minutes, 1)
    return {"curve": curve, "drops": drops, "eta": eta, "n": len(sessions)}


def ranges(parts, now, capacity):
    values = []
    for v in SPEEDS:
        samples = [p["cruise"][str(v)] for p in parts if str(v) in p.get("cruise", {})
                   and now["batt_temp_max"] is not None and p["first"]["batt_temp_max"] is not None
                   and abs(p["first"]["batt_temp_max"] - now["batt_temp_max"]) <= 5][-20:]
        sec = sum(s["sec"] for s in samples)
        item = {"speed": v, "seconds": int(sec), "n": len(samples)}
        if sec >= 120 and len(samples) >= 2:
            use = median(s["kwh_100"] for s in samples)
            item.update(km=int(capacity * max(0, now["soc"] - 5) / use), use=round(use, 1))
        values.append(item)
    return values


def balance(rows):
    runs, run = [], []
    for r in rows:
        if r["soc"] < 90 or r["pack_current"] is None or abs(r["pack_current"]) > 4:
            run = []
        elif r["cells"]:
            if run and ((r["_t"] - run[-1]["_t"]).total_seconds() > 180 or
                        abs(r["pack_current"] - run[0]["pack_current"]) > 1.5):
                run = []
            if not run:
                runs.append(run)
            run.append(r)
    found = []
    for run in runs:
        dt = (run[-1]["_t"] - run[0]["_t"]).total_seconds()
        if len(run) < 5 or dt < 300:
            continue
        start, end = [[median(c) for c in zip(*(r["cells"] for r in group))]
                      for group in (run[:2], run[-2:])]
        before, after = [round(1000 * (max(c) - min(c)), 1) for c in (start, end)]
        m, n = median(start), median(end)
        cells = [i for i, (x, y) in enumerate(zip(start, end), 1)
                 if x - m >= .005 and (x - m) - (y - n) >= .004]
        if cells and before - after >= 4:
            found.append({"time": run[0]["time"], "before": before, "after": after,
                          "cells": cells, "minutes": round(dt / 60, 1)})
    return found[-4:]


def parked(folder, trips, capacity):
    intervals = []
    for a, b in zip(trips, trips[1:]):
        x, y = a["parts"][-1]["last"], b["parts"][0]["first"]
        hours = (b["start_s"] - a["end_s"]) / 3600
        if hours < 1 or any(r["speed_kmh"] is None or r["speed_kmh"] > 2 for r in (x, y)):
            continue
        if not x["odometer_km"] or x["odometer_km"] != y["odometer_km"]:
            continue
        loss = x["soc"] - y["soc"]
        intervals.append({"start": x["time"], "end": y["time"], "hours": round(hours, 1),
                          "loss": loss, "kwh": round(capacity * loss / 100, 2) if loss >= 0 else None})
    if not intervals:
        return []
    # Only low-voltage samples from the existing sleep logger, never DC/DC charging.
    volts = []
    for r in predict.read_rows(sorted(folder.glob("aux12v_*.csv"))[-3:]):
        t, v = predict.parse_time(r.get("time")), predict.num(r.get("aux_12v"))
        if t and not t.tzinfo and v is not None and 9 < v < 13:
            volts.append((t, v))
    volts.sort()
    for i, item in enumerate(intervals):
        lo, hi = [bisect_left(volts, (datetime.fromisoformat(item[k]),)) for k in ("start", "end")]
        if hi - lo >= 2:
            item["v"] = [volts[lo][1], volts[hi - 1][1]]
        normal = [p["loss"] for p in intervals[max(0, i-30):i]
                  if p["loss"] >= 0 and abs(p["hours"] - item["hours"]) <= item["hours"] * .35]
        item["watch"] = (len(normal) >= 4 and item["loss"] >= median(normal) + 2 or
                         "v" in item and item["v"][0] - item["v"][1] >= .5)
    return intervals[-8:]


def report(folder, trips):
    parts = [p for t in trips for p in t["parts"]]
    if not parts:
        return {}
    now = parts[-1]["last"]
    measures = [p["capacity"] for p in parts if p.get("capacity") and p["type"] == "drive"][-8:]
    capacity = min(56.1, median(m["kwh"] for m in measures)) if measures else 56.1
    return {"now": now, "capacity": round(capacity, 2), "samples": len(measures),
            "ranges": ranges(parts, now, capacity), "motor": motor_report(parts),
            "charging": charging(parts, now, capacity), "park": parked(folder, trips, capacity),
            "balance": [b for t in trips for b in t["balance"]][-6:],
            "drives": [p["trip"] for p in parts if "trip" in p][-20:]}
