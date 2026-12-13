import csv
import json

from deepal_s05 import autopilot, discovery, vehicles
from deepal_s05.cli import PRIVATE_DIDS
from test_autopilot import make


def learner(folder):
    return discovery.Discovery(folder, vehicles.deepal_s05(), PRIVATE_DIDS)


def test_learns_without_marks_and_rejects_contradictions(tmp_path):
    engine = learner(tmp_path)
    for i in range(24):
        soc = 62 + i % 12
        engine.observe({"soc": soc}, {
            "did_700_F1AF": (soc * 10).to_bytes(2, "little").hex().upper()})
    line, = engine.report()["matches"]
    assert "SOC" in line and "เทียบคนละช่วง" in line
    engine.save()
    engine.db.close()
    engine = learner(tmp_path)
    for i in range(10):
        soc = 80 + i
        engine.observe({"soc": soc}, {
            "did_700_F1AF": (soc * 10).to_bytes(2, "little").hex().upper()})
    line, = engine.report()["matches"]
    assert "ข้าม" in line
    for _ in range(70):
        engine.observe({"soc": 10}, {"did_700_F1AF": "0000"})
    assert not engine.report()["matches"]
    assert len(engine.samples["700", "F1AF"]) <= discovery.MAX_SAMPLES


def test_rejects_fit_that_fails_on_later_points():
    samples = [("first", "%02X" % i, {"soc": i}) for i in range(20)]
    samples += [("second", "%02X" % i, {"soc": 70 - i}) for i in range(20)]
    assert discovery.analyse(samples) is None


def test_bit_amid_unrelated_noise_and_missing_speed(tmp_path):
    engine = learner(tmp_path)
    for i in range(32):
        moving = i % 2
        raw = "%02X" % ((i * 46 % 256) | moving)
        engine.observe({"speed_kmh": 25 * moving}, {"did_700_FE05": raw})
    line, = engine.report()["matches"]
    assert "บิต 0 เป็น 1" in line
    for _ in range(32):
        engine.observe({}, {"did_700_FE05": "AA"})
    assert engine.report()["matches"] == []


def test_seed_once_from_old_logs_and_skip_private_and_damaged_rows(tmp_path):
    for day in (1, 2):
        path = tmp_path / ("drive_2025010%d.csv" % day)
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["time", "soc", "did_700_F1AF", "did_700_F190",
                             "did_706_F301"])
            writer.writerow(["bad", 75, "FF", "01", "02", "extra"])
            writer.writerow(["bad", 75, "GG", "", ""])
            for i in range(15):
                writer.writerow(["12:00", 60 + i, "%02X\0" % (60 + i),
                                 "01", "02"])
    engine = learner(tmp_path)
    assert list(engine.samples) == [("700", "F1AF")]
    assert len(engine.samples["700", "F1AF"]) == 30
    engine.db.close()
    engine = learner(tmp_path)
    engine.observe({}, {})
    assert len(engine.samples["700", "F1AF"]) == 30
    assert "ข้าม" in engine.report()["matches"][0]


def test_rotation_prioritises_changes_and_keeps_exploring(tmp_path):
    engine = learner(tmp_path)
    eligible = {("700", "F201"), ("700", "F202"), ("700", "F203")}
    excluded = {("700", "F190"), ("700", "F213"), ("706", "F201"),
                ("7A1", "F22F"), ("7DF", "F201"), ("700", "F204"),
                ("700", "1"), ("700", "F18A"), ("780", "FD0C")}
    lengths = {key: 1 for key in eligible | excluded}
    for raw in ("00", "01"):
        engine.observe({}, {"did_700_F201": raw})
    seen = set()
    for _ in range(3):
        keys = engine.select(lengths, {("700", "F204")})
        assert ("700", "F201") in keys and len(keys) <= 2
        seen.update(keys)
    assert seen == eligible


def test_normal_autopilot_runs_discovery_within_watch_budget(tmp_path, monkeypatch):
    (tmp_path / "survey_results.csv").write_text(
        "header,did,raw\n700,F201,01\n700,F202,02\n700,F213,03\n")
    pilot, elm, clock, _, take = make(
        tmp_path, [12, 14], vehicle=vehicles.deepal_s05(), private=PRIVATE_DIDS)
    pilot.bms_read = True
    monkeypatch.setattr(autopilot.snapshot, "take", take)
    requests = []

    def read(header, did):
        requests.append((header, did))
        return bytes([len(requests) % 256])

    elm.read_did = read
    pilot.step()
    assert requests == []
    for _ in range(12):
        requests.clear()
        clock.t += 10
        pilot.step()
        assert len(requests) == autopilot.WATCH_PER_ROUND
        assert ("700", 0xF213) not in requests
    assert ("700", "F201") in pilot.discovery.samples
    assert ("700", "F202") in pilot.discovery.samples
    assert json.loads(pilot.state.json())["discovery"]["changing"] > 0
    pilot.close_drive_log()
    with next(tmp_path.glob("drive_*.csv")).open() as f:
        header = next(csv.reader(f))
    assert "did_700_F201" not in header
    assert "did_700_F1AF" in header
    (tmp_path / "watch_live.csv").write_text("header,did\n700,FE05\n")
    requests.clear()
    pilot.step()
    assert requests == [("700", 0xFE05)]


def test_bad_cache_does_not_stop_logging(tmp_path, monkeypatch):
    (tmp_path / ".discovery.db").write_bytes(b"damaged" * 100)
    pilot, _, _, _, take = make(tmp_path, [14], vehicle=vehicles.deepal_s05())
    pilot.bms_read = True
    monkeypatch.setattr(autopilot.snapshot, "take", take)
    pilot.step()
    pilot.close_drive_log()
    assert next(tmp_path.glob("drive_*.csv")).stat().st_size > 0
    assert "error" in json.loads(pilot.state.json())["discovery"]


def test_unlabelled_switch_requires_repetition_in_both_blocks():
    samples = []
    for session in ("a", "b"):
        for i in range(16):
            samples.append((session, "EA" if i // 4 % 2 else "EB", {}))
    assert "ยังไม่ทราบหน้าที่" in discovery.analyse(samples)[2]
    assert discovery.analyse(samples[:16] + [("b", "EA", {})] * 16) is None
