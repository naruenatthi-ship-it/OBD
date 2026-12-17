"""Fixed S05 BMS index and counter hypotheses on synthetic recordings."""

import pytest

from deepal_s05 import bms_hunt, progress, roadlab, roadlab_page, vehicles
from deepal_s05.cli import PRIVATE_DIDS
from test_autopilot import make
from test_trip_insights import START, sample, save


def sweep(i, day=1):
    k = i % 3
    extra = dict.fromkeys(roadlab.COLUMNS, 3.3)
    extra.update(dict.fromkeys(bms_hunt.TEMPS, 32))
    extra.update(cells_fresh=1, did_7A1_F254="%02x" % (2+k),
                 charge_temp=(120-k-32) / 1.8,
                 probe_id_1="7A1_F256", probe_raw_1="%02x" % (20-k),
                 did_7A1_F257="%02x" % (6+k))
    extra["cells_%d" % (2+k)] = 3.35
    extra["cells_%d" % (120-k)] = 3.28
    extra["bms_temp_%d" % (4-k)] = 35
    extra["temps_%d" % (6+k)] = 30
    return sample(i, START.replace(day=day), **extra)


def test_realistic_pipeline_including_legacy_column_and_probes(tmp_path):
    for day in (1, 2):
        save(tmp_path, [sweep(i, day) for i in range(15)])
        report = roadlab.analyze(tmp_path)
        if day == 1:
            assert not report["bms_tests"]["leads"]
    notes = report["bms_tests"]["leads"]
    assert len(notes) == 4 and all("30/30" in s and "ยังไม่ยืนยัน" in s for s in notes)
    assert all(s in progress.phone_lines(report) for s in notes)
    html = roadlab_page.render(report)
    assert all(s in html for s in notes)
    assert 'id="lab-14"' in html
    assert roadlab.analyze(tmp_path)["bms_tests"]["leads"] == notes


def test_ties_cached_incomplete_and_contradictory_samples(tmp_path):
    rows = [sweep(i) for i in range(6)]
    rows[0].update(cells_1=3.35, did_7A1_F254="02")
    rows[1].update(cells_fresh=0)
    rows[2].update(cells_119="")
    rows[3].update(dict.fromkeys(roadlab.COLUMNS, 3.3))
    rows[3].update(temps_3="")
    rows[4].update(charge_temp="NaN", did_7A1_F254="00", did_7A1_F257="FF")
    rows[5].update(temps_1=500, did_7A1_F254="0004", charge_temp="2.34")
    path = save(tmp_path, rows)
    block, = roadlab.read_blocks(path)
    assert block[0]["positions"] == {"F254": 2, "F255": 120, "F256": 20, "F257": 6}
    assert not any(r.get("positions") for r in block[1:4])
    assert block[4]["positions"] == {"F254": 0, "F256": 19, "F257": 0}
    assert not block[5]["positions"]
    assert all("positions" not in r for r in next(roadlab.read_blocks(path, measurements_only=True)))


def test_wrong_direction_and_constant_indices_never_qualify(tmp_path):
    for d in (1, 2):
        rows = [sweep(i, d) for i in range(12)]
        for i, r in enumerate(rows):
            r.update(did_7A1_F254="%02X" % (120-i%3), temps_1=25, did_7A1_F257="01")
        save(tmp_path, rows)
    tests = roadlab.analyze(tmp_path)["bms_tests"]
    assert all("F254" not in line and "F257" not in line for line in tests["leads"])
    assert any("F254" in line and "0/24" in line for line in tests["notes"])


@pytest.mark.parametrize("direction,expected", [(1, "จ่ายออก"), (-1, "รับเข้า")])
def test_whole_kwh_counter_needs_both_directions(tmp_path, direction, expected):
    for day in (1, 2, 3):
        sign = direction if day < 3 else -direction
        save(tmp_path, [sample(i, START.replace(day=day), pack_current=180*sign,
                               did_7A1_F264="%04X" % (3000 + (i//10 if sign == direction else 0)))
                        for i in range(120)])
        report = roadlab.analyze(tmp_path)["bms_tests"]
        if day < 3:
            assert not report["leads"]
    lead, = report["leads"]
    assert expected in lead and "F264" in lead


def test_counter_resets_dropouts_and_missing_power():
    for failure in ("reset", "gap", "missing", "stale"):
        rows = [sample(i, pack_current=180, f264=900 + i//10) for i in range(60)]
        if failure == "reset":
            rows[23]["f264"] = 1
        if failure == "gap":
            del rows[18:28]
        if failure == "missing":
            rows[22]["power"] = None
        if failure == "stale":
            for r in rows[10:40]:
                r["f264"] = None
        assert not bms_hunt.counters(rows)


def test_index_sampling_only_from_local_survey_and_within_budget(tmp_path):
    pilot, *_ = make(tmp_path, [14], vehicle=vehicles.deepal_s05(), private=PRIVATE_DIDS)
    pilot.watch.rounds = 3
    pilot.watch.lengths = {}
    assert pilot.discovery_keys(None, fresh=True) == [("7A1", "F264")]
    pilot.watch.lengths = dict.fromkeys(bms_hunt.PROBES, 1)
    for key in bms_hunt.PROBES:
        assert pilot.discovery_keys(None, fresh=True) == [("7A1", "F264"), key]
    pilot.watch.refused.add(bms_hunt.PROBES[0])
    pilot.watch.lengths[bms_hunt.PROBES[1]] = 2
    assert pilot.discovery_keys(None, fresh=True)[-1] == bms_hunt.PROBES[2]
    assert not pilot.discovery_keys(12, fresh=True)
    pilot.watch.rounds = 4
    assert len(pilot.discovery_keys(None, fresh=True)) <= 2


def test_custom_watch_only_revisits_requested_indices(tmp_path):
    pilot, *_ = make(tmp_path, [14], vehicle=vehicles.deepal_s05(), private=PRIVATE_DIDS)
    pilot.watch_mtime = 123
    pilot.watch.rounds = 2
    pilot.watch.lengths = dict.fromkeys(bms_hunt.PROBES, 1)
    pilot.watch.keys = [bms_hunt.PROBES[2]]
    assert not pilot.discovery_keys(None, fresh=True)
    pilot.watch.keys.extend(("700", "F2%02X" % i) for i in range(20))
    assert pilot.discovery_keys(None, fresh=True) == [bms_hunt.PROBES[2]]
    assert not pilot.discovery_keys(None, fresh=False)
