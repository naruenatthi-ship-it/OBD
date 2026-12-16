"""Run the Pi → VPS → Pi workflow entirely with synthetic data."""

import csv
import datetime
import json
import os
import subprocess
import sys

import pytest

from deepal_s05 import (autopilot, discovery, road_events, roadlab,
                       roadlab_page, vehicles)
from deepal_s05.cli import PRIVATE_DIDS
from test_autopilot import make


def drive(folder, day, amps=25):
    start = datetime.datetime(2026, 1, day, 8)
    file = folder / ("drive_%s.csv" % start.strftime("%Y%m%d"))
    with file.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "soc", "pack_current", "pack_voltage", "speed_kmh",
                    "motor_temp", "batt_temp_max", "probe_id_1", "probe_raw_1",
                    "did_700_F210", "did_700_F190", "did_700_F222"])
        for n in range(61):
            at = start + datetime.timedelta(seconds=20 * n)
            speed = 60 if n % 10 else 0
            raw = 4000 - round(amps * 400 * n * 20 / 36000)
            w.writerow([at.isoformat(), 80 - n // 10, amps, 400, speed,
                        35 + n // 5, 25 + day, "7A1_F264", "%04X" % raw,
                        "FF" if speed else "00", "FA", "%02X" % (65 + day)])
        w.writerow(["truncated", "bad\x00"])
    return file


def test_twin_hypotheses_and_incremental_daily_cache(tmp_path, monkeypatch):
    for day in range(1, 7):
        drive(tmp_path, day, 45 if day == 6 else 25)
    data = roadlab.analyze(tmp_path)
    assert data["trips"] == 6 and not data["skipped"]
    entry = next(m for m in data["baseline"] if m["key"] == "drive_use")
    assert entry["watch"] and entry["n"] == 5
    assert data["events"]["start"] == 36 and data["events"]["cold"] == 5
    assert "700_F210" in data["priority"] and "700_F222" in data["priority"]
    assert "F190" not in json.dumps(data)
    assert "มีข้อมูลสนับสนุน" in data["hypotheses"][0]
    assert "ข้อมูลขัดแย้ง" in data["hypotheses"][1]
    monkeypatch.setattr(roadlab, "read_blocks", lambda p: pytest.fail(str(p)))
    assert roadlab.analyze(tmp_path) == data


def test_missing_samples_and_out_of_order_time_break_energy_windows():
    now = datetime.datetime.now()
    rows = [{"_t": now + datetime.timedelta(seconds=dt), "power": 40,
             "f264": 500 - dt} for dt in (0, 30, 400, 420, 30, 55)]
    assert not road_events.energy_windows(rows)
    rows[1]["power"] = None
    assert not road_events.energy_windows(rows)


@pytest.mark.parametrize("old,new,tag", [
    ((0, 1), (12, 10), "start"), ((25, 10), (48, 45), "accelerate"),
    ((45, 21), (30, -15), "regen"), ((0, 2), (0, 6), "load"),
    ((0, 0), (0, -10), "ac"), ((0, 0), (0, -50), "dc")])
def test_natural_events(old, new, tag):
    a, b = [{"speed_kmh": v, "pack_current": i} for v, i in (old, new)]
    assert road_events.event(a, b, 12) == tag
    assert road_events.event(a, b, 600) is None


def test_receive_and_publish_and_notify_only_once(tmp_path):
    source = tmp_path / "vps"
    source.mkdir()
    for day in range(1, 4):
        drive(source, day)
    env = os.environ.copy()
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        env.pop(key, None)

    def run(mode, path, data=None):
        return subprocess.run([sys.executable, "-m", "deepal_s05.roadlab",
                               mode, str(path)], input=data, env=env,
                              capture_output=True, check=True).stdout

    built = run("build", source)
    run("receive", tmp_path, built)
    page = roadlab_page.page(tmp_path)
    assert "700 F210" in page
    assert (source / "roadlab.html").read_text() == page
    with pytest.raises(subprocess.CalledProcessError):
        run("receive", tmp_path, built[:20])
    assert roadlab_page.page(tmp_path) == page
    sent = []
    for _ in range(2):
        roadlab.notify(tmp_path, json.loads(built), lambda *a: sent.append(a))
    assert len(sent) == 1


def test_feedback_cannot_request_unseen_or_private_dids(tmp_path):
    engine = discovery.Discovery(tmp_path, vehicles.deepal_s05(), PRIVATE_DIDS)
    (tmp_path / roadlab.REPORT).write_text(json.dumps(
        {"priority": ["700_F190", "706_F208", "700_F222", "700_FFFF"]}))
    lengths = {("700", "F190"): 8, ("706", "F208"): 4,
               ("700", "F212"): 1, ("700", "F222"): 2}
    assert engine.select(lengths, set()) == [("700", "F212"), ("700", "F222")]


def test_autopilot_fixed_slots_capture_energy_and_events(tmp_path, monkeypatch):
    values = {"soc": 80, "pack_current": 12, "speed_kmh": 0}
    pilot, elm, clock, _, take = make(tmp_path, [14], values=values,
                                      vehicle=vehicles.deepal_s05(), private=PRIVATE_DIDS)
    pilot.bms_read = True
    monkeypatch.setattr(autopilot.snapshot, "take", take)
    elm.read_did = lambda header, did: bytes.fromhex("1234")
    pilot.step()
    clock.t += 10
    values["speed_kmh"] = 18
    pilot.step()
    pilot.close_drive_log()
    path = next(tmp_path.glob("drive_*.csv"))
    rows = next(roadlab.read_blocks(path))
    assert rows[0]["f264"] == 0x1234
    assert rows[1]["lab_event"] == "start"


def test_phone_summary_in_one_existing_message(tmp_path):
    drive(tmp_path, 1)
    (tmp_path / "survey.json").write_text(json.dumps(
        {"tasks": [{"start": 0, "end": 19, "next": 10}], "found": 3}))
    report = roadlab.analyze(tmp_path)
    report["hunt"]["estimate"] = 95.5
    report["hunt"]["evidence"]["targets"]["700_F1FB"] = {"points": 72}
    page = roadlab_page.render(report)
    sent = []
    now = datetime.datetime(2026, 1, 1, 9)
    for i in range(3):
        roadlab.notify(tmp_path, report, lambda *args: sent.append(args), now)
    assert len(sent) == 1 and "สรุปทริป" in sent[0][0]
    text = sent[0][1]
    for expected in ("สำรวจแล้ว 10 จาก 20", "ตอบกลับ 3", "SOH ประเมินจากการขับ 95.5%",
                     "น้ำหล่อเย็นยังไม่ยืนยัน", "700 F1FB ได้ 72 จุด", "ลมยาง"):
        assert expected in text and expected in page
    assert "\\n" not in text
    assert "01/01/2026 08:20" in text
    assert not (tmp_path / "connection").exists()


def test_phone_summary_without_trip_waits_retries_and_uses_recording_date(tmp_path):
    report = roadlab.analyze(tmp_path)
    sent = []
    send = lambda *args: sent.append(args)
    now = datetime.datetime(2026, 1, 1, 9)
    roadlab.notify(tmp_path, report, send, now)
    assert not sent
    report.update(last=now.isoformat(), trips=1)
    roadlab.notify(tmp_path, report, send, now)
    assert not sent
    def offline(*args):
        raise OSError()
    later = now + datetime.timedelta(minutes=20)
    with pytest.raises(OSError):
        roadlab.notify(tmp_path, report, offline, later)
    roadlab.notify(tmp_path, report, send, later)
    assert len(sent) == 1 and "SOH ยังอ่านตรง" in sent[0][1]
    tomorrow = later + datetime.timedelta(days=1)
    roadlab.notify(tmp_path, report, send, tomorrow)
    assert len(sent) == 1
    report.update(last=(now + datetime.timedelta(days=1)).isoformat())
    roadlab.notify(tmp_path, report, send, tomorrow)
    assert len(sent) == 2 and "02/01/2026" in sent[1][1]
