"""Offline regression tests. No live vehicle, bot, or remote requests."""

import csv
from datetime import datetime, timedelta
import json

import pytest

from deepal_s05 import (autopilot, blackbox, formula_research, roadlab, roadlab_page,
                        signal_hunt, trip_insights, vehicles)
from deepal_s05.cli import PRIVATE_DIDS
from test_autopilot import make

START = datetime(2026, 1, 20, 10)


def sample(i, start=START, **fields):
    at = start + timedelta(seconds=5*i)
    r = dict(time=at.isoformat(), _t=at, soc=80, motor_rpm=5000, motor_torque=30,
             speed_kmh=80, pack_voltage=400, pack_current=50, motor_temp=42,
             batt_temp_max=28, inverter_temp=37, odometer_km=4500, raw={},
             f264=None, cells=None)
    r.update(fields)
    r["power"] = r["pack_voltage"] * r["pack_current"] / 1000
    return r


def save(folder, rows):
    path = folder / rows[0]["_t"].strftime("drive_%Y%m%d.csv")
    with path.open("w") as f:
        w = csv.DictWriter(f, fieldnames=[k for k in rows[0] if k not in ("_t", "raw", "cells")],
                           extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def test_events_time_axis_missing_data_and_later_scan(tmp_path):
    rows = [sample(i, pack_current=110 if i < 20 else 12,
                   motor_torque=95 if i < 20 else 8, motor_temp=42 if i < 20 else 57,
                   pack_voltage=400 if i < 20 else 371) for i in range(41)]
    save(tmp_path, rows)
    before = roadlab.analyze(tmp_path)
    assert len(before["clips"]) == 4
    scan = {"time": rows[20]["time"], "answered": ["700"],
            "codes": [{"header": "700", "code": "P0562-16", "status": 1}]}
    history = [dict(scan, time=rows[0]["time"], codes=[]), scan,
               dict(scan, answered=[], codes=[]), scan]
    (tmp_path / "dtc_history.json").write_text(json.dumps(history))
    report = roadlab.analyze(tmp_path)
    assert len(report["clips"]) == 5
    event, = [e for e in report["clips"] if "DTC" in e["reason"]]
    assert event["series"][0][0] == -60 and event["series"][-1][0] == 60
    html = roadlab_page.render(report)
    assert "P0562-16" in html and 'class="curve"' in html
    assert blackbox.timeline([], blackbox.dtc_events(tmp_path))[0]["series"] == []


def test_no_charge_interrupt_when_log_ends_or_vehicle_moves():
    rows = [sample(i, speed_kmh=0, pack_current=-100, motor_rpm=0) for i in range(16)]
    assert not blackbox.capture(rows, [])
    assert not blackbox.capture(rows+[sample(16)], [])
    rows.append(sample(16, speed_kmh=0, motor_rpm=0))
    assert "ชาร์จหยุด" in blackbox.capture(rows, [])[0]["reason"]


def test_range_temperature_and_motor_trend(tmp_path):
    for month in (1, 2):
        save(tmp_path, [sample(i, START.replace(month=month), motor_torque=30 if month == 1 else 24,
                               motor_temp=40 if month == 1 else 55) for i in range(45)])
    d = roadlab.analyze(tmp_path)["insights"]
    assert d["ranges"][0]["km"] == 168
    assert all("km" not in r for r in d["ranges"][1:])
    assert d["motor"][-1]["watch"] and d["motor"][-1]["loss"] > 7
    save(tmp_path, [sample(i, START.replace(month=3), batt_temp_max=40) for i in range(45)])
    assert "km" not in roadlab.analyze(tmp_path)["insights"]["ranges"][0]


def test_parking_12v_only_during_gap_with_known_odometer(tmp_path):
    for day in range(1, 8):
        save(tmp_path, [sample(i, START.replace(day=day), speed_kmh=0, motor_rpm=0,
                               odometer_km=4500 if day < 7 else 4505,
                               soc=78 if day == 6 else 80) for i in range(10)])
    (tmp_path / "aux12v_202601.csv").write_text(
        "time,aux_12v\n2026-01-05T11:00:00,12.6\n2026-01-05T12:00:00,12.3\n"
        "2026-01-05T13:00:00,14\n2026-01-05T17:00:00,bad\n")
    items = roadlab.analyze(tmp_path)["insights"]["park"]
    assert len(items) == 5 and items[-1]["watch"]
    assert items[-1]["kwh"] == 1.12 and items[-1]["v"] == [12.6, 12.3]


def test_charge_curve_only_when_covered_and_same_temperature():
    rows = [sample(i, speed_kmh=0, motor_rpm=0, pack_current=-125,
                   soc=70 + i//10) for i in range(201)]
    part = trip_insights.summarize("charge", rows)
    now = {"soc": 70, "batt_temp_max": 29}
    slow = dict(part, dc=[dict(pt, kw=22) for pt in part["dc"]])
    curve = trip_insights.charging([part]*3+[slow], now, 56.1)
    assert curve["eta"] == {"80": 6.7, "90": 13.5}
    assert curve["drops"] == [70, 75, 80, 85]
    assert not trip_insights.charging([part], dict(now, batt_temp_max=40), 56)["eta"]
    part["dc"].pop(1)
    assert not trip_insights.charging([part], now, 56)["eta"]


def test_balance_needs_stable_current_and_fresh_cells():
    rows = [sample(i*12, pack_current=.1, soc=95, cells=[3.35]*119+[3.38-.003*i])
            for i in range(7)]
    b, = trip_insights.balance(rows)
    assert b["cells"] == [120] and b["minutes"] == 6 and b["before"] == 28.5 and b["after"] == 13.5
    rows[3]["pack_current"] = 55
    assert not trip_insights.balance(rows)
    for r in rows:
        r.update(pack_current=0, cells=None)
    assert not trip_insights.balance(rows)


def test_notify_wait_retry_and_dedup(tmp_path):
    rows = [sample(i, cells_delta_mv=18) for i in range(42)]
    save(tmp_path, rows)
    report = roadlab.analyze(tmp_path)
    report["leads"] = {"x": "สัญญาณใหม่"}
    sent = []
    def receive(*args):
        sent.append(args)
    def fail(*args):
        raise OSError()
    end = rows[-1]["_t"]
    roadlab.notify(tmp_path, dict(report, leads={}), receive, end)
    assert not sent
    with pytest.raises(OSError):
        roadlab.notify(tmp_path, report, fail, end+timedelta(hours=2))
    for _ in range(2):
        roadlab.notify(tmp_path, report, receive, end+timedelta(hours=2))
    assert len(sent) == 1 and "18.0 mV" in sent[0][1] and "\nสัญญาณใหม่" in sent[0][1]


def test_signal_hunt_constants_and_thermal_pairs():
    trips = []
    for i in range(4):
        rows = []
        for j in range(16):
            r = sample(j*12, soc=88-j, motor_temp=28+j, batt_temp_max=28+j//2)
            r["raw"] = {("700", "F1FB"): bytes([68+j, 70+j, int(j % 8 >= 4)]),
                        ("7A1", "F238"): bytes([148]), ("7A1", "F201"): bytes([96+i//2]),
                        ("7A1", "F202"): bytes([88-j])}
            rows.append(r)
        trips.append({"hunt": signal_hunt.summarize(rows), "start_s": 86400*i, "end_s": 86400*i+1000,
                      "parts": [{"type": "drive", "capacity": {"ah": 141}}]})
    result = signal_hunt.report(trips)
    assert "คงที่ 148" in result["fixed"][0]
    assert result["soh"] and all("F201" in text for text in result["soh"])
    assert "F1FB" in result["cooling"][0] and result["pairs"]


def test_research_formula_filters_and_independent_sessions(tmp_path, monkeypatch):
    f = formula_research
    data = {"current": {"ecu": "7A9", "command": "22F229", "equation": "(((A<<8)+B)-6000)/10"},
            "soc": {"header": "700", "command": "22F190", "formula": "A"},
            "voltage": {"header": "700", "command": "22F228", "formula": "A**100"},
            "soh": {"header": "7A1", "command": "2EF27D", "formula": "A"},
            "odometer": {"header": "706", "command": "22F1AE", "formula": "A"}}
    def fetch(url):
        if "api.github" in url:
            return {"tree": [{"type": "blob", "path": "mazda/mazda6e.json"}]}
        return data
    monkeypatch.setattr(f, "fetch", fetch)
    sources = f.refresh({})
    assert all(len(x["formulas"]) == 1 for x in sources.values())
    monkeypatch.setattr(f, "fetch", lambda url: pytest.fail())
    assert f.refresh(sources) == sources
    for day in range(2):
        save(tmp_path, [sample(i, START.replace(day=day+1), ref_F229="1973") for i in range(20)])
        monkeypatch.setattr(f, "catalog", lambda folder: sources)
        report = roadlab.analyze(tmp_path, research=True)
        if not day:
            assert not report["research"]["rank"]
    assert "0/2" in report["research"]["rank"][0]
    assert "F190" not in json.dumps(report)
    assert "7A1_F229" not in report["priority"]


@pytest.mark.parametrize("expr", ["A**2", "A//2", "A<<B", "A+__import__('x')", "A<<8000", "A"*100])
def test_untrusted_equations(expr):
    with pytest.raises(ValueError):
        formula_research.compile_math(expr)


def test_local_survey_required_for_thermal_focus(tmp_path):
    pilot, *_ = make(tmp_path, [14], vehicle=vehicles.deepal_s05(), private=PRIVATE_DIDS)
    pilot.watch.rounds = 1
    pilot.watch.lengths = {("700", "F190"): 1}
    assert not pilot.discovery_keys(None)
    pilot.watch.lengths.update({("700", "F1FB"): 1, ("700", "F212"): 1})
    assert pilot.discovery_keys(None) == [("700", "F1FB"), ("700", "F212")]
    assert not pilot.discovery_keys(12)


def test_partial_drive_totals_never_join_across_charge(tmp_path):
    for day in (1, 2):
        save(tmp_path, [sample(i, START.replace(day=day), pack_voltage=380,
                               pack_current=104, soc=90-12*day-i//10) for i in range(121)])
    report = roadlab.analyze(tmp_path)
    assert report["insights"]["samples"] == 1
    assert report["hunt"]["estimate"] == pytest.approx(98.9, abs=.1)
    assert report == roadlab.analyze(tmp_path)
    save(tmp_path, [sample(i, START.replace(day=2), soc=85-i//10) for i in range(121)])
    assert roadlab.analyze(tmp_path)["hunt"]["estimate"] is None


def test_only_reference_bytes_are_retained(tmp_path, monkeypatch):
    pilot, elm, _, _, take = make(tmp_path, [14], vehicle=vehicles.deepal_s05(), private=PRIVATE_DIDS)
    pilot.bms_read = True
    def with_bytes(*args, **kwargs):
        snap = take(*args, **kwargs)
        snap.raw = {"soc": bytes([80]), "pack_voltage": bytes([15, 160]), "unrelated": b"skip"}
        return snap
    monkeypatch.setattr(autopilot.snapshot, "take", with_bytes)
    elm.read_did = lambda header, did: bytes([0, 1])
    pilot.step()
    pilot.close_drive_log()
    path = next(tmp_path.glob("drive_*.csv"))
    r = next(roadlab.read_blocks(path))[0]
    assert r["research"]["7A1_F22F"] == "50" and r["research"]["7A1_F228"] == "0fa0"
    assert "unrelated" not in path.read_text() and "736b6970" not in path.read_text()


def test_catalog_timeout_preserves_previous_profiles(tmp_path, monkeypatch):
    f = formula_research
    saved = {"ABRP": {"date": "2025-01-01", "formulas": [["ABRP", "7A1_F22F", "soc", "A"]]}}
    (tmp_path / f.CACHE).write_text(json.dumps(saved))
    def timeout(*args, **kwargs):
        raise f.subprocess.TimeoutExpired("lookup", 24)
    monkeypatch.setattr(f.subprocess, "run", timeout)
    after = f.catalog(tmp_path)
    assert after["ABRP"]["error"] and after["ABRP"]["formulas"] == saved["ABRP"]["formulas"]
    monkeypatch.setattr(f.subprocess, "run", lambda *a, **k: pytest.fail())
    assert after == f.catalog(tmp_path)


def test_charging_graph_and_escaped_notes(tmp_path):
    save(tmp_path, [sample(i, speed_kmh=0, motor_rpm=0, pack_current=-125, soc=70+i//10)
                    for i in range(201)])
    report = roadlab.analyze(tmp_path)
    report["research"]["notes"] = ["<script>alert(1)</script>"]
    html = roadlab_page.render(report)
    assert "ช่วงเร็วสุด" in html and "ถึง 100%" in html and "&lt;script&gt;" in html
    assert "<script>alert(1)" not in html
    assert not report["insights"]["drives"]
