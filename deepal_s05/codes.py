"""Project existing S05 analysis into one row per ECU and DID. No vehicle I/O."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3

from . import bms_hunt, discovery, pids, progress, roadlab

FOCUS = {
    "7A1_F264": ("พลังงานสะสม", "เทียบไฟเข้าและออกแยกกัน ช่วงละอย่างน้อย 5 kWh สุทธิ"),
    "700_F1FB": ("อุณหภูมิน้ำหล่อเย็น", "เทียบช่วงรถเย็นกับช่วงมอเตอร์ร้อน ยังไม่ทราบตำแหน่งเซนเซอร์"),
    "7A1_F238": ("ความจุแบตเตอรี่ / SOH", "ต้องแยกค่าพิกัดคงที่จากความจุที่เปลี่ยนตามสุขภาพแบต"),
    "7A1_F23B": ("ความจุแบตเตอรี่ / SOH", "เทียบความจุจากหลายทริปที่ระดับแบตต่างกัน"),
    "7A1_F27D": ("SOH จากกล่องแบตโดยตรง", "ผลทดสอบเดิมของ S05 รุ่นไทยไม่ตอบรหัสนี้ "
                "ค่า SOH ที่คำนวณจากการขับเป็นคนละค่า"),
}


def local_samples(folder):
    """Read only counts from the Pi's last checkpoint, never return sample data."""
    path = folder / ".discovery.db"
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True,
                                     timeout=.1)) as db:
            return {key: n for key, n in db.execute(
                "SELECT name, json_array_length(data) FROM history WHERE json_valid(data)")
                if n and 0 < n <= discovery.MAX_SAMPLES and progress.key(key)}
    except sqlite3.Error:
        return {}


def date_text(value, day=False):
    try:
        return datetime.fromisoformat(value).strftime("%d/%m/%Y" if day else "%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        return None


def check(item, thresholds):
    """Only counts are public. Use the same acceptance rules as the analyser."""
    if not isinstance(item, dict):
        return None
    keys = {"samples", "hits"} | (set(thresholds) - {"percent"})
    if not all(type(item.get(k)) is int and 0 <= item[k] <= 100000000 for k in keys):
        return None
    if not item["samples"] or item["hits"] > item["samples"] or any(
            item[k] > item["hits"] for k in keys - {"samples", "hits"}):
        return None
    counts = {k: item[k] for k in keys}
    return dict(counts, state=bms_hunt.status_for(counts, thresholds),
                last=date_text(item.get("last_day"), True))


def board(report, local=None, survey=None):
    rows = {}

    def row(key, title="ยังไม่ทราบความหมาย", note="รอรูปแบบซ้ำในหลายช่วงการขับ"):
        if key not in rows:
            rows[key] = dict(key=key, title=title, note=note, state="waiting", clues=[])
        return rows[key]

    bms = report.get("bms_tests", {})
    for did, label in bms_hunt.INDEX.items():
        entry = row("7A1_" + did, "หมายเลข" + label,
                    "เทียบกับลำดับที่อ่านได้จาก" +
                    (" 120 เซลล์" if did in ("F254", "F255") else " 16 + 4 จุดวัดอุณหภูมิ") +
                    " เฉพาะรอบที่อ่านใหม่ ข้ามรอบที่ค่าซ้ำเกินหนึ่งในสี่")
        stats = check(bms.get("positions", {}).get(did), bms_hunt.INDEX_MIN)
        if stats:
            entry.update(state=stats["state"], index=stats)
    for key, (name, note) in FOCUS.items():
        row(key, name, note)
    # Previously disproved interpretations stay visible, with the specific
    # formula named. They do not disprove every possible use of that DID.
    row("7A1_F233", "เพดานกำลังชาร์จ × 0.1 kW",
        "ผลทดสอบเดิมพบกำลังชาร์จจริงเกินค่าที่สูตรนี้คำนวณได้")["state"] = "conflict"
    row("7A1_F231", "ระดับแบต SOC × 0.1%",
        "ผลทดสอบเดิมไม่ตรงกับระดับแบตที่แสดงบนหน้าปัด")["state"] = "conflict"
    row("7A1_F27F", "จำนวนรอบชาร์จเต็มเทียบเท่า EFC",
        "ผลทดสอบเดิมของ S05 รุ่นไทยไม่ตอบรหัสนี้")
    counter = rows["7A1_F264"]
    counter["windows"] = progress.number(report.get("windows"))
    for direction in ("out", "in"):
        stats = check(bms.get("counters", {}).get(direction), bms_hunt.COUNTER_MIN)
        if stats:
            counter[direction] = stats
            if counter["state"] != "lead":
                counter["state"] = stats["state"]

    # Only the vehicle profile may mark a meaning as validated.
    for sig in pids.SIGNALS + pids.MOTOR_SIGNALS + pids.ODOMETER_SIGNALS:
        if sig.status == pids.VALIDATED:
            key = "%s_%04X" % (sig.header, sig.did)
            row(key, sig.label, "ยืนยันในโปรไฟล์ Deepal S05 · หน่วย " + sig.unit)["state"] = "verified"

    tracked = set(rows)
    hunt = report.get("hunt", {})
    data = progress.evidence(hunt)
    for key, t in data["targets"].items():
        if key in rows and t["points"]:
            rows[key].update(points=t["points"], sessions=t["sessions"], span=t["soc_span_pct"])
    for key, sample in hunt.get("samples", {}).items():
        if not progress.key(key) or not isinstance(sample, list) or len(sample) != 3:
            continue
        n, sessions, day = sample
        if progress.number(n, 1) and progress.number(sessions, 1, 120):
            row(key).update(points=n, sessions=sessions, last=date_text(day, True))
    for key, n in (local or {}).items():
        if progress.key(key) and progress.number(n, 1, discovery.MAX_SAMPLES):
            row(key)["saved"] = n

    def clue(key, label):
        if not progress.key(key):
            return
        entry = row(key)
        if label not in entry["clues"]:
            entry["clues"].append(label)
        # A correlation cannot confirm a different hypothesis about the same DID.
        if entry["state"] == "waiting" and key not in tracked:
            entry.update(title=entry["clues"][0], state="lead",
                         note="พบความสัมพันธ์ ต้องเทียบกับค่าจริงก่อนยืนยัน")

    for c in data["thermal_candidates"]:
        key = c["did"]
        clue(key, "สัมพันธ์กับอุณหภูมิ" + c["reference"])
        if c["r2"] is not None and c["points"]:
            rows[key]["clues"].append("เทียบกับ%s %d จุด · R² %.2f" %
                                      (c["reference"], c["points"], c["r2"]))
        if key == "700_F1FB":
            rows[key]["state"] = "lead"
    for c in data["soh_candidates"]:
        key = c["did"]
        clue(key, "อาจเกี่ยวกับสุขภาพแบต SOH")
        if c["median_error_pp"] is not None and c["sessions"]:
            rows[key]["clues"].append("เทียบกับ SOH ประเมิน %d ช่วง · คลาดเคลื่อนมัธยฐาน %g จุดเปอร์เซ็นต์" %
                                      (c["sessions"], c["median_error_pp"]))
        if key in ("7A1_F238", "7A1_F23B"):
            rows[key]["state"] = "lead"
    for key in data["fan_candidates"]:
        clue(key, "อาจเกี่ยวกับพัดลมหรือปั๊ม")
    for item in report.get("pressure", []):
        for key in item.get("keys", []):
            clue(key, "อาจเกี่ยวกับแรงดันลมยาง")
    for key in report.get("leads", {}):
        clue(key, "เปลี่ยนตามเหตุการณ์ซ้ำหลายครั้ง")
    for entry in rows.values():
        if entry["state"] == "waiting" and any(entry.get(k) for k in ("points", "saved", "windows")):
            entry["state"] = "testing"
    scan = survey or report.get("survey") or {}
    return {"rows": list(rows.values()), "last": date_text(report.get("last")),
            "legacy": bool(report and "positions" not in bms),
            "skipped": progress.number(report.get("skipped")),
            "scan": {k: progress.number(scan.get(k)) for k in ("planned", "completed", "answered")},
            "paused": scan.get("paused") is True or scan.get("waiting_for_wake") is True,
            "indexMin": bms_hunt.INDEX_MIN, "counterMin": bms_hunt.COUNTER_MIN}


def snapshot(folder):
    folder = Path(folder)
    report = roadlab.read_json(folder / roadlab.REPORT)
    local = local_samples(folder)
    if not isinstance(report, dict) or report.get("version") != 1:
        if (folder / roadlab.REPORT).exists():
            return dict(board({}, local), damaged=True)
        report = {}
    try:
        return board(report, local, progress.survey_progress(folder))
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        return dict(board({}, local), damaged=True)
