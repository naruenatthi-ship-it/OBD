"""Bounded, repeatable S05 analysis of the ordinary drive logs on the VPS."""

import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
from statistics import median
import sys
import tempfile

from . import (blackbox, bms_hunt, formula_research, signal_hunt, trip_insights,
               cell_history, discovery, pids, predict, pressure_search,
               road_events, snapshot, vehicles)

REPORT = ".vps_lab"
CACHE = ".lab-cache-v2"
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


def read_blocks(path, *, measurements_only=False):
    """Only one continuous session in memory. Cache hits skip CSV parsing."""
    if not measurements_only:
        from .cli import PRIVATE_DIDS
        known = discovery.known_keys(vehicles.deepal_s05())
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
            for key, bounds in {
                    "motor_rpm": (-22000, 22000), "soc": (0, 100),
                    "speed_kmh": (0, 250), "motor_temp": (-40, 180),
                    "batt_temp_max": (-40, 90), "batt_temp_min": (-40, 90),
                    "inverter_temp": (-40, 180), "motor_torque": (-500, 500),
                    "odometer_km": (0, 2000000), "pack_current": (-999, 999),
                    "pack_voltage": (151, 599), "cell_v_max": (2, 4), "cell_v_min": (2, 4)
            }.items():
                r[key] = number(row.get(key), *bounds)
            r["delta"] = number(row.get("cells_delta_mv") or row.get("cell_delta_mv"), 0, 2000)
            if r["soc"] is None:
                continue
            if r["speed_kmh"] is None and r["motor_rpm"] is not None:
                r["speed_kmh"] = abs(r["motor_rpm"]) / pids.RPM_PER_KMH
            amps, volts = r["pack_current"], r["pack_voltage"]
            r["power"] = (amps * volts / 1000 if amps is not None and volts
                          and 150 < volts < 600 and abs(amps) < 1000 else None)
            if not measurements_only:
                r["research"] = {}
                for did in formula_research.REFERENCE:
                    raw = row.get("ref_" + did)
                    if raw and re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,2}", raw):
                        r["research"]["7A1_" + did] = raw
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
                    elif key == ("7A1", "F255") and len(raw) == 2:
                        r["raw"][key] = bytes.fromhex(raw)
                        continue
                    elif discovery.eligible_key(key, known, PRIVATE_DIDS):
                        r["raw"][key] = bytes.fromhex(raw)
                    else:
                        continue
                    if len(raw) <= 8:
                        r["research"]["_".join(key)] = raw
            if measurements_only and row.get("cells_fresh") == "0":
                r["delta"] = number(row.get("cell_delta_mv"), 0, 2000)
            if row.get("cells_120") and row.get("cells_fresh") != "0":
                cells = [number(row.get(k), 2, 4) for k in COLUMNS]
                # Older firmware repeats cached values between cell scans.
                if None not in cells and (cells != last_cells or
                                          row.get("cells_fresh") == "1"):
                    r["cells"] = last_cells = cells
                    r["delta"] = round(1000 * (max(cells) - min(cells)), 1)
                    if not measurements_only:
                        r["positions"] = bms_hunt.positions(row, r)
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


def summarize(rows, faults=None):
    counts, changes = road_events.observations(rows)
    profiles = []
    parts = []
    for kind, segment in predict.sessions(rows):
        parts.append(trip_insights.summarize(kind, segment))
        value = profile(kind, segment)
        if value:
            profiles.append(value)
    return {"time": rows[0]["time"], "end": rows[-1]["time"],
            "start_s": rows[0]["_t"].timestamp(), "end_s": rows[-1]["_t"].timestamp(),
            "parts": parts, "clips": blackbox.capture(rows, faults or []),
            "balance": trip_insights.balance(rows), "hunt": signal_hunt.summarize(rows),
            "research": formula_research.samples(rows),
            "cold": road_events.startup_readings(rows),
            "profiles": profiles, "events": counts, "changes": changes,
            "windows": road_events.energy_windows(rows),
            "positions": bms_hunt.summarize(rows), "counters": bms_hunt.counters(rows),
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


def analyze(folder, research=False):
    from .progress import survey_progress
    folder = Path(folder)
    cache = folder / CACHE
    cache.mkdir(exist_ok=True)
    trips = []
    skipped = 0
    faults = blackbox.dtc_events(folder)
    for path in sorted(folder.glob("drive_????????.csv")):
        target = cache / path.stem
        try:
            stat = path.stat()
            day_faults = [e for e in faults if e[0][:10].replace("-", "") == path.stem[6:]]
            stamp = [stat.st_mtime_ns, stat.st_size, day_faults, "bms-indices-v1"]
            day = read_json(target)
            if not isinstance(day, dict) or day.get("stamp") != stamp:
                blocks = [summarize(rows, day_faults) for rows in read_blocks(path)
                          if len(rows) >= 5]
                day = {"stamp": stamp, "trips": blocks}
                atomic_write(target, json.dumps(day, allow_nan=False))
            for trip in day["trips"]:
                trips.append(trip)
                # Keep large feature sets only for the windows used below.
                if len(trips) > 120:
                    trips[-121]["hunt"] = {}
                if len(trips) > 40:
                    trips[-41]["research"] = {}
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
    trip_insights.join_drives(trips)
    hunt = signal_hunt.report(trips[-120:])
    sources = formula_research.catalog(folder) if research else {}
    return {"survey": survey_progress(folder),
            "bms_tests": bms_hunt.report(trips),
            "hunt": hunt, "insights": trip_insights.report(folder, trips),
            "clips": blackbox.timeline(trips, faults),
            "research": formula_research.rank(trips, sources),
            "version": 1, "last": trips[-1]["end"] if trips else None,
            "trips": len(trips), "skipped": skipped, "events": events,
            "leads": leads, "pressure": pressure, "cells": cells,
            "hypotheses": hypotheses, "windows": n, "baseline": comparisons,
            "priority": list(dict.fromkeys(priority + hunt["focus"]))}


def trip_message(drive, clips):
    def value(key):
        x = drive.get(key)
        return "–" if x is None else "%.1f" % x
    text = ("%.1f กม. · สุทธิ %.2f kWh · %.1f kWh/100 กม.\n"
            "ชาร์จกลับ %.2f kWh · แบต %s / มอเตอร์ %s / อินเวอร์เตอร์* %s °C สูงสุด\n"
            "ส่วนต่างเซลล์สูงสุด %s mV · *ยังไม่ยืนยัน" %
            (drive["km"], drive["kwh"], drive["kwh_100km"], drive["regen_kwh"],
             value("batt_max"), value("motor_max"), value("inverter_max"), value("delta")))
    flags = sorted({e["reason"] for e in clips if drive["start"] <= e["time"] <= drive["end"]})
    if flags:
        text += "\nเหตุการณ์ที่ควรดู " + " · ".join(flags[:3])
    return text


def notify(folder, report, send, now=None):
    from .progress import phone_lines
    now = now or datetime.now()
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
    hunt = report.get("hunt", {})
    for key, name in (("soh", "SOH"), ("cooling", "น้ำหล่อเย็น"), ("fan", "ปั๊ม/พัดลม")):
        for candidate in hunt.get(key, [])[:2]:
            findings[key + candidate[:10]] = "เบาะแส%s ยังไม่ยืนยัน · %s" % (name, candidate)
    info = report.get("insights", {})
    if info.get("motor") and info["motor"][-1]["watch"]:
        findings["motor_" + info["motor"][-1]["month"]] = "ประสิทธิภาพโดยประมาณลดลงพร้อมความร้อน"
    if info.get("park") and info["park"][-1]["watch"]:
        findings["park_" + info["park"][-1]["end"]] = "พบการเปลี่ยนแปลงช่วงจอดที่ควรตรวจดู"
    for e in report.get("clips", []):
        if "DTC" in e["reason"] and 0 <= (now - predict.parse_time(e["time"])).total_seconds() <= 86400:
            findings["dtc_" + e["time"]] = e["reason"]
    due = sorted(set(findings) - seen)
    # Success markers survive a later failure in the same delivery batch.
    sent = set(read_json(Path(folder) / ".vps_trip_sent", []))
    ready = []
    for drive in info.get("drives", []):
        age = (now - predict.parse_time(drive["end"])).total_seconds()
        if drive["start"] > max(sent, default="") and 600 <= age <= (604800 if sent else 86400):
            ready.append(drive)
    # Fold progress into an existing message. If there is no trip or
    # finding to send, deliver it once after the day's recording goes quiet.
    last = predict.parse_time(report.get("last"))
    day_key = "progress_" + last.date().isoformat() if last and not last.tzinfo else None
    digest = ""
    if day_key and day_key not in seen and report.get("trips") and (
            ready or due or (now - last).total_seconds() >= 600):
        digest = "ความคืบหน้าแกะรหัส · ข้อมูลถึง %s\n%s" % (
            last.strftime("%d/%m/%Y %H:%M"), "\n".join(phone_lines(report)))
    for drive in ready[:5]:
        text = trip_message(drive, report.get("clips", []))
        if drive is ready[-1] and digest:
            text += "\n\n" + digest
        if drive is ready[-1] and due:
            text += "\nผลใหม่จากการวิเคราะห์เบื้องต้น\n" + "\n".join(findings[k] for k in due[:6])
        send("สรุปทริป S05 " + drive["start"][:16].replace("T", " "), text[:3400], "default")
        sent.add(drive["start"])
        atomic_write(Path(folder) / ".vps_trip_sent", json.dumps(sorted(sent)[-100:]))
        if drive is ready[-1]:
            if digest:
                seen.add(day_key)
                digest = ""
            seen.update(due[:6])
            atomic_write(state, json.dumps(sorted(seen)))
            due = due[6:]
    if due or digest:
        text = "\n".join(findings[key] for key in due[:6])
        if digest:
            text = digest + ("\n\n" + text if text else "")
        send("ผลวิเคราะห์ S05 เบื้องต้น", text[:3000] +
             "\nดูรายละเอียดในหน้า วิเคราะห์อัตโนมัติ", "default")
        if digest:
            seen.add(day_key)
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
            report = analyze(folder, research=os.getenv("OBD_RESEARCH") == "1")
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
