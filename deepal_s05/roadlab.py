"""Bounded, repeatable S05 analysis of the ordinary drive logs on the VPS."""

import csv
import json
import os
from pathlib import Path
import re
from statistics import median
import sys
import tempfile

from . import (cell_history, discovery, pids, predict, pressure_search,
               road_events, snapshot, vehicles)

REPORT = ".vps_lab"
CACHE = ".lab-cache-v1"
COLUMNS = ["cells_%d" % i for i in range(1, 121)]
METRICS = {
    # label, unit, noise floor, direction that warrants attention
    "use": ("การใช้ไฟ", "kWh/100 กม.", 2, 1),
    "motor": ("มอเตอร์ร้อนขึ้น", "°C/kWh", 0.8, 1),
    "battery": ("แบตร้อนขึ้น", "°C/kWh", 0.25, 1),
    "rate": ("กำลังชาร์จเข้าแพ็ก", "kW", 0.5, -1),
    "per_soc": ("พลังงานเข้าแพ็กต่อ SOC", "kWh/%", 0.05, 1),
}


def number(value, lo=-10000, hi=10000):
    n = predict.num(value)
    return n if n is not None and lo <= n <= hi else None


def read_blocks(path):
    """Only one continuous session in memory. Cache hits skip CSV parsing."""
    from .cli import PRIVATE_DIDS
    vehicle = vehicles.deepal_s05()
    known = discovery.known_keys(vehicle)
    block = []
    last_cells = None
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(snapshot.no_nul(f))
        fields = reader.fieldnames or []
        columns = {k: tuple(k[4:].split("_")) for k in fields if k.startswith("did_")}
        for row in reader:
            at = predict.parse_time(row.get("time"))
            if None in row or None in row.values() or not at or at.tzinfo or row.get("lab_car") not in (
                    None, "", "deepal-s05"):
                continue
            if block:
                seconds = (at - block[-1]["_t"]).total_seconds()
                if seconds <= 0 or seconds > 90:
                    yield block
                    block, last_cells = [], None
            r = {"time": row["time"], "_t": at, "raw": {}, "cells": None,
                 "lab_event": row.get("lab_event")}
            for key in ("soc", "pack_current", "pack_voltage", "motor_temp",
                        "batt_temp_max", "motor_rpm", "speed_kmh"):
                r[key] = number(row.get(key), -30000, 30000)
            if r["soc"] is None or not 0 <= r["soc"] <= 100:
                continue
            if r["motor_rpm"] is not None and abs(r["motor_rpm"]) > 22000:
                r["motor_rpm"] = None
            if r["speed_kmh"] is None and r["motor_rpm"] is not None:
                r["speed_kmh"] = abs(r["motor_rpm"]) / pids.RPM_PER_KMH
            amps, volts = r["pack_current"], r["pack_voltage"]
            r["power"] = (amps * volts / 1000 if amps is not None and volts
                          and 150 < volts < 600 and abs(amps) < 1000 else None)
            pairs = [(key, row.get(col)) for col, key in columns.items() if row.get(col)]
            for slot in ("1", "2"):
                key = row.get("probe_id_" + slot)
                if key:
                    pairs.append((tuple(key.split("_")), row.get("probe_raw_" + slot)))
            r["f264"] = None
            for key, raw in pairs:
                if not raw or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,32}", raw):
                    continue
                if key == ("7A1", "F264") and len(raw) == 4:
                    r["f264"] = int(raw, 16)
                elif discovery.eligible_key(key, known, PRIVATE_DIDS):
                    r["raw"][key] = bytes.fromhex(raw)
            if row.get("cells_120") and row.get("cells_fresh") != "0":
                cells = [number(row.get(k), 2, 4) for k in COLUMNS]
                # Older firmware repeats cached values between cell scans.
                if None not in cells and (cells != last_cells or
                                          row.get("cells_fresh") == "1"):
                    r["cells"] = last_cells = cells
            block.append(r)
        if block:
            yield block


def profile(kind, rows):
    t0 = rows[0]["_t"]
    duration = (rows[-1]["_t"] - t0).total_seconds()
    if duration < 120 or kind == "idle":
        return
    elapsed = distance = net = throughput = 0
    for a, b in zip(rows, rows[1:]):
        dt = (b["_t"] - a["_t"]).total_seconds()
        if dt > 45 or None in (a["power"], b["power"]):
            continue
        if kind == "drive":
            if None in (a["speed_kmh"], b["speed_kmh"]):
                continue
            distance += (a["speed_kmh"] + b["speed_kmh"]) * dt / 7200
        energy = (a["power"] + b["power"]) * dt / 7200
        net += energy
        throughput += abs(energy)
        elapsed += dt
    if elapsed < 0.8 * duration or throughput < 1:
        return
    first = rows[0]
    result = {"type": kind, "time": first["time"], "temp": first["batt_temp_max"],
              "start": first["soc"], "duration": duration}
    if kind == "drive":
        if distance < 3 or net <= 0:
            return
        result.update(speed=distance * 3600 / elapsed, use=net * 100 / distance,
                      motor_start=first["motor_temp"])
        rise = predict.temp_rise(rows, "motor_temp")
        if rise is not None:
            result["motor"] = rise / throughput
    else:
        if net >= 0:
            return
        result["type"] = "dc" if any((r["pack_current"] or 0) <
                                     -pids.DC_CHARGE_A for r in rows) else "ac"
        result["rate"] = -net * 3600 / elapsed
        gain = rows[-1]["soc"] - first["soc"]
        if gain >= 10:
            result["per_soc"] = -net / gain
    rise = predict.temp_rise(rows, "batt_temp_max")
    if rise is not None:
        result["battery"] = rise / throughput
    return result


def comparable(current, old, metric):
    if current["type"] != old["type"] or metric not in old:
        return False
    limits = {"temp": 5, "start": 15, "duration": current["duration"] * 0.5}
    if current["type"] == "drive":
        limits["speed"] = 12
    if metric == "motor":
        limits["motor_start"] = 8
    return all(current.get(k) is not None and old.get(k) is not None and
               abs(current[k] - old[k]) <= limit for k, limit in limits.items())


def baseline(profiles):
    """Hold out the latest trip of each type, use a robust local baseline."""
    comparisons = []
    for kind in ("drive", "ac", "dc"):
        group = [p for p in profiles if p["type"] == kind]
        if not group:
            continue
        current = group[-1]
        for key, (label, unit, floor, sign) in METRICS.items():
            if key not in current:
                continue
            history = [p[key] for p in group[:-1] if comparable(current, p, key)]
            entry = {"key": kind + "_" + key, "type": kind, "label": label,
                     "value": round(current[key], 2), "unit": unit,
                     "n": len(history), "time": current["time"]}
            if len(history) >= 5:
                center = median(history)
                spread = median(abs(x - center) for x in history)
                threshold = max(floor, 4.45 * spread, abs(center) * 0.15)
                entry.update(normal=round(center, 2),
                             watch=sign * (current[key] - center) > threshold)
            comparisons.append(entry)
    return comparisons


def summarize(rows):
    counts, changes = road_events.observations(rows)
    profiles = []
    for kind, segment in predict.sessions(rows):
        value = profile(kind, segment)
        if value:
            profiles.append(value)
    return {"time": rows[0]["time"], "end": rows[-1]["time"],
            "start_s": rows[0]["_t"].timestamp(), "end_s": rows[-1]["_t"].timestamp(),
            "cold": road_events.startup_readings(rows),
            "profiles": profiles, "events": counts, "changes": changes,
            "windows": road_events.energy_windows(rows),
            "cells": cell_history.summarize(rows),
            "pressure": pressure_search.summarize(rows)}


def atomic_write(path, text):
    path = Path(path)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8",
                                     prefix=".lab-tmp-", dir=path.parent,
                                     delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def analyze(folder):
    folder = Path(folder)
    cache = folder / CACHE
    cache.mkdir(exist_ok=True)
    trips = []
    skipped = 0
    for path in sorted(folder.glob("drive_????????.csv")):
        target = cache / path.stem
        try:
            stat = path.stat()
            stamp = [stat.st_mtime_ns, stat.st_size]
            day = read_json(target)
            if not isinstance(day, dict) or day.get("stamp") != stamp:
                blocks = [summarize(rows) for rows in read_blocks(path)
                          if len(rows) >= 5]
                day = {"stamp": stamp, "trips": blocks}
                atomic_write(target, json.dumps(day, allow_nan=False))
            trips.extend(day["trips"])
        except (OSError, csv.Error, ValueError, KeyError):
            skipped += 1
    trips.sort(key=lambda t: t["time"])
    events, leads = road_events.event_report(trips)
    hypotheses, n = road_events.hypotheses(trips)
    cells = cell_history.report([(t["time"][:10], t["cells"]) for t in trips])
    pressure = pressure_search.rank([t["pressure"] for t in trips])
    comparisons = baseline([p for t in trips for p in t["profiles"]])
    # Also resample preliminary groups before reporting any tyre match.
    warm = [key for trip in trips[-5:] for label in trip["pressure"]
            for key in label.split("/")[0].split("+")]
    priority = list(dict.fromkeys([key for item in pressure for key in item["keys"]]
                                   + warm[:24] + list(leads)))
    return {"version": 1, "last": trips[-1]["end"] if trips else None,
            "trips": len(trips), "skipped": skipped, "events": events,
            "leads": leads, "pressure": pressure, "cells": cells,
            "hypotheses": hypotheses, "windows": n, "baseline": comparisons,
            "priority": priority}


def notify(folder, report, send):
    state = Path(folder) / ".vps_lab_notified"
    seen = set(read_json(state, []))
    findings = {item["key"] + item["time"][:10]: item["label"] +
                " ต่างจากค่าปกติของรถ"
                for item in report["baseline"] if item.get("watch")}
    findings.update(report["leads"])
    for item in report["pressure"]:
        findings["tyre_" + ",".join(item["keys"])] = item["text"]
    if report["cells"]["watch"]:
        cells = ", ".join(map(str, report["cells"]["watch"]))
        findings["cells_" + cells] = "ติดตามแนวโน้มเซลล์ " + cells
    if report["hypotheses"]:
        findings["energy"] = report["hypotheses"][0]
    due = sorted(set(findings) - seen)
    if due:
        text = "\n".join(findings[key] for key in due[:6])
        send("ผลวิเคราะห์ S05 เบื้องต้น", text[:3000] +
             "\nดูรายละเอียดในหน้า วิเคราะห์อัตโนมัติ", "default")
    atomic_write(state, json.dumps(sorted(seen.union(due[:6]))))


def publish(folder, result):
    from .roadlab_page import render
    html = render(result)
    atomic_write(Path(folder) / REPORT, json.dumps(result, allow_nan=False))
    # The already-running web server also serves saved reports in /files.
    atomic_write(Path(folder) / "roadlab.html", html)


def main():
    import fcntl
    mode, folder = sys.argv[1:]
    with open(Path(folder) / ".vps_lab_lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if mode == "build":
            report = analyze(folder)
            publish(folder, report)
            print(json.dumps(report, allow_nan=False))
        elif mode == "receive":
            report = json.load(sys.stdin)
            if report.get("version") != 1:
                raise ValueError("รุ่นรายงานไม่ตรงกัน")
            publish(folder, report)
            token = os.getenv("TELEGRAM_BOT_TOKEN")
            chat = os.getenv("TELEGRAM_CHAT_ID")
            if token and chat:
                from .alerts import telegram_sender
                try:
                    notify(folder, report, telegram_sender(token, chat))
                except Exception:
                    print("ส่ง Telegram ไม่สำเร็จ จะลองใหม่รอบหน้า", file=sys.stderr)
        else:
            raise ValueError("ไม่รู้จักคำสั่ง")


if __name__ == "__main__":
    main()
