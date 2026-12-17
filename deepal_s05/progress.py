"""Project S05 analysis onto a small allowlist. Never export raw rows or free text."""

from datetime import datetime, timezone
import math

from . import discovery, road_events, roadlab, signal_hunt


def number(value, lo=0, hi=100000000):
    if type(value) in (int, float) and lo <= value <= hi and math.isfinite(value):
        return round(value, 3)


def key(value):
    from .cli import PRIVATE_DIDS
    if isinstance(value, str) and discovery.eligible_key(tuple(value.split("_")), set(), PRIVATE_DIDS):
        return value


def keys(items):
    return sorted({key(k) for k in items if key(k)})[:20]


def survey_progress(folder):
    state = roadlab.read_json(folder / "survey.json")
    if not isinstance(state, dict):
        return None
    try:
        tasks = state["tasks"]
        total = sum(t["end"] - t["start"] + 1 for t in tasks)
        done = sum(t["next"] - t["start"] for t in tasks)
        if not 0 <= done <= total or not total:
            return None
        return {"planned": number(total), "completed": number(done),
                "checked": number(state.get("checked")), "answered": number(state.get("found")),
                "paused": state.get("paused") is True, "waiting_for_wake": state.get("pause_until_wake") is True}
    except (KeyError, TypeError, ValueError):
        return None


def evidence(hunt):
    data = hunt.get("evidence", {})
    targets = {}
    for header, did in signal_hunt.FOCUS + (("7A1", "F264"),):
        name = header + "_" + did
        item = data.get("targets", {}).get(name)
        if not item:
            continue
        entry = {"points": number(item.get("points")), "sessions": number(item.get("sessions")),
                 "soc_span_pct": number(item.get("soc_span"), 0, 100),
                 "first_byte_changes": item.get("first_byte_changes") is True}
        if name == "700_F1FB":
            entry["candidate_A_minus_40_c"] = [number(item.get(k), -40, 215)
                                                for k in ("min_c", "max_c")]
        targets[name] = entry
    thermal, health = [], []
    for did, r2, pos, shift, low, high, n, ref in data.get("thermal", [])[:5]:
        if key(did) and ref in ("มอเตอร์", "มอเตอร์ก่อนหน้า 60 วินาที", "แบต"):
            thermal.append({"did": did, "byte_index": number(pos, 0, 3),
                            "subtract_c": number(shift, 0, 50), "reference": ref,
                            "range_c": [number(x, -40, 215) for x in (low, high)],
                            "r2": number(r2, 0, 1), "points": number(n)})
    for did, error, pos, width, scale, unit, n in data.get("soh", [])[:4]:
        if key(did) and unit in ("%", "Ah"):
            health.append({"did": did, "byte_index": number(pos, 0, 3),
                           "bytes": number(width, 1, 3), "divide": number(scale, 1, 10000),
                           "unit": unit, "median_error_pp": number(error, 0, 100),
                           "sessions": number(n)})
    return {"targets": targets, "soh_candidates": health, "thermal_candidates": thermal,
            "fan_candidates": keys(data.get("fan", []))}


def summary(folder):
    report = roadlab.read_json(folder / roadlab.REPORT)
    if not isinstance(report, dict) or report.get("version") != 1:
        raise ValueError("missing report")
    last = report.get("last")
    day = datetime.fromisoformat(last).date().isoformat() if last else None
    hunt = report.get("hunt", {})
    info = report.get("insights", {})
    energy = []
    for hypothesis in report.get("hypotheses", [])[:3]:
        if "คลาดเคลื่อนมัธยฐาน" in hypothesis:
            energy.append(next((s for s in ("มีข้อมูลสนับสนุน", "ข้อมูลขัดแย้ง")
                                if s in hypothesis), "ยังสรุปไม่ได้"))
    return {
        "schema": "s05-progress-1",
        "sync_day_utc": datetime.now(timezone.utc).date().isoformat(),
        "last_recording_day": day, "sessions": number(report.get("trips")),
        "files_skipped": number(report.get("skipped")),
        "survey": survey_progress(folder),
        "observed_events": {k: number(report.get("events", {}).get(k, 0)) for k in road_events.LABELS},
        "candidate_dids": keys(report.get("leads", {})),
        "tyre_candidates": [keys(item.get("keys", [])) for item in report.get("pressure", [])[:5]],
        "cells_to_watch": [i for i in report.get("cells", {}).get("watch", [])
                           if type(i) is int and 1 <= i <= 120][:120],
        "drive_estimated_soh_pct": number(hunt.get("estimate"), 0, 130),
        "drive_capacity_kwh": number(info.get("capacity"), 0, 70) if info.get("samples") else None,
        "capacity_samples": number(info.get("samples")),
        "f264_energy_windows": number(report.get("windows")),
        "f264_tests": dict(zip(("remaining_x0.01", "used_x0.001", "learned"), energy)),
        "unverified": evidence(hunt),
    }


def phone_lines(report):
    """Short text for the Pi's existing phone notifications and dashboard."""
    lines = []
    scan = report.get("survey") or {}
    done, total = number(scan.get("completed")), number(scan.get("planned"))
    if total and done is not None and done <= total:
        text = "สำรวจแล้ว %s จาก %s รหัส" % (format(done, ","), format(total, ","))
        found = number(scan.get("answered"))
        if found is not None:
            text += " · ตอบกลับ %s" % format(found, ",")
        if scan.get("paused"):
            text += " · พักอยู่"
        elif scan.get("waiting_for_wake"):
            text += " · รอเปิดรถครั้งต่อไป"
        lines.append(text)
    hunt = report.get("hunt") or {}
    estimate = number(hunt.get("estimate"), 0, 130)
    if estimate is None:
        lines.append("SOH ยังอ่านตรงจากแบตไม่ได้ · รอข้อมูลขับเพิ่ม")
    else:
        lines.append("SOH ประเมินจากการขับ %g%% · ยังอ่านตรงจากแบตไม่ได้" % estimate)
    leads = evidence(hunt)
    if leads["soh_candidates"]:
        lines.append("รหัสที่อาจเกี่ยวกับ SOH %s · ยังไม่ยืนยัน" %
                     leads["soh_candidates"][0]["did"].replace("_", " "))
    target = leads["targets"].get("700_F1FB")
    if leads["thermal_candidates"]:
        top = leads["thermal_candidates"][0]
        lines.append("น้ำหล่อเย็นยังไม่ยืนยัน · รหัส %s เปลี่ยนตาม%s" %
                     (top["did"].replace("_", " "), top["reference"]))
    elif target and target["points"]:
        lines.append("น้ำหล่อเย็นยังไม่ยืนยัน · เก็บตัวอย่าง 700 F1FB ได้ %d จุด" %
                     target["points"])
    else:
        lines.append("น้ำหล่อเย็นยังไม่ยืนยัน · รอข้อมูลเพิ่ม")
    tyres = len(report.get("pressure", []))
    lines.append("ลมยางพบเบาะแส %d กลุ่ม · ยังไม่ยืนยัน" % tyres if tyres else
                 "ลมยางยังไม่พบรหัสที่เข้าเกณฑ์")
    lines.extend(report.get("bms_tests", {}).get("leads", [])[:6])
    return lines
