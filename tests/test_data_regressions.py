"""Regression checks for interrupted recordings and partial S05 scans."""

import csv
import datetime
import json

import pytest

from deepal_s05 import analysis, cost, predict, remote, snapshot, vehicles, visual


@pytest.mark.parametrize("missing", [None, 0.0])
def test_incomplete_cells_do_not_shift_physical_numbers(missing):
    cells = vehicles.deepal_s05().groups[0]
    readings = dict.fromkeys(cells.members, 3.3)
    readings[cells.members[3]] = missing
    readings[cells.members[5]] = 3.2
    readings["cell_v_min"] = 3.19
    errors = {}
    assert cells.collect(readings) == []
    assert snapshot.apply_groups(readings, errors, {}, [cells]) == {}
    assert "cells" in errors and "cells_min_no" not in readings
    assert readings["cell_v_min"] == 3.19


def test_complete_cells_fill_failed_pack_reading():
    cells = vehicles.deepal_s05().groups[0]
    readings = dict.fromkeys(cells.members, 3.3)
    readings[cells.members[5]] = 3.2
    readings["cell_v_min"] = None
    snapshot.apply_groups(readings, {}, {}, [cells])
    assert readings["cells_min_no"] == 6
    assert readings["cell_v_min"] == 3.2


def test_csv_reopen_isolates_cut_row_even_without_schema_change(tmp_path):
    path = tmp_path / "drive_20261201.csv"
    path.write_bytes(b"time,soc,label,elapsed_s\n2026-12-01T10:00:00,32\x00")
    with snapshot.CsvLog(str(path)) as log:
        log.write(snapshot.Snapshot(1_800_000_000, {"soc": 41}))
    assert [row["soc"] for row in visual.read_csv(path)] == ["41"]


def test_new_columns_do_not_rehabilitate_shifted_values(tmp_path):
    path = tmp_path / "drive_20261201.csv"
    path.write_text("time,soc,label,elapsed_s\n"
                    "2026-12-01T10:00:00,32\0" "2026-12-01T10:00:02,34,x,4\n"
                    "2026-12-01T10:00:03,30,x,5\n")
    with snapshot.CsvLog(str(path)) as log:
        log.write(snapshot.Snapshot(1_800_000_000, {"soc": 41, "aux_12v": 14}))
    assert [row["soc"] for row in visual.read_csv(path)] == ["30", "41"]


def test_vps_uses_last_complete_row_without_compacting_cells(tmp_path):
    header = "time,soc,cells_1,cells_2,cells_3,aux_12v,did_700_F111\n"
    (tmp_path / "drive_20261203.csv").write_text(header)
    (tmp_path / "drive_20261202.csv").write_text(
        header + "2026-12-02T11:00:00,44,3.2,,3.4,inf,123\n"
        "2026-12-02T11:01:00,99,1,1,1,1,1,overflow\n"
        "2026-12-02T11:02:00,56")
    (tmp_path / "drive_20261201.csv").write_text(
        header + "2026-12-01T11:00:00,40,3.2,3.3,3.4,12,111\n")
    latest = remote.LatestFile(str(tmp_path))
    data = json.loads(latest.json())
    assert data["values"] == {"soc": 44}
    assert "cells" not in data["arrays"] and "cells" in data["errors"]
    assert data == json.loads(latest.json())
    (tmp_path / "drive_20261203.csv").write_text(
        header + "2026-12-03T11:00:00,45,3.2,3.3,3.4,14,111\n")
    assert json.loads(latest.json())["values"]["soc"] == 45


def test_malformed_motor_reading_does_not_abort_charts():
    damaged = {"time": "2026-12-01T11:00:00", "did_7A7_FD07": "0z",
               "pack_power_kw": "10", "pack_voltage": "400",
               "pack_current": "25", "motor_torque": "10"}
    assert visual.drive_samples([damaged]) == []
    assert analysis.trip_summaries([damaged]) == []
    assert predict.num("inf") is None


def test_no_gap_charge_counted_separately_after_driving(tmp_path):
    with (tmp_path / "drive_20261201.csv").open("w") as f:
        writer = csv.writer(f)
        writer.writerow(["time", "motor_rpm", "pack_current", "pack_voltage"])
        start = datetime.datetime(2026, 12, 1)
        for i in range(20):
            time = start + datetime.timedelta(seconds=20 * i)
            rpm, current = (4000, 30) if i < 6 else (0, -100)
            writer.writerow([time.isoformat(), rpm, current, 400])
    charge, = cost.charges(tmp_path)
    assert charge["kind"] == "DC"
    assert charge["kwh"] == pytest.approx(40 * 13 * 20 / 3600)


def test_clock_moving_back_splits_sessions_and_skips_invalid_energy_steps():
    t = datetime.datetime(2026, 12, 1)
    rows = [{"time": (t + datetime.timedelta(seconds=i)).isoformat(),
             "motor_rpm": 3000, "pack_current": 30, "pack_voltage": 400}
            for i in (0, 5, 10, 15, 20, 0, 5, 10, 15, 20)]
    assert len(predict.sessions(rows)) == 2
    assert predict.energy_kwh(rows) == pytest.approx(12 * 40 / 3600)


def test_regeneration_with_speed_only_is_not_a_charge():
    t = datetime.datetime(2026, 12, 1)
    rows = [{"time": (t + datetime.timedelta(seconds=i)).isoformat(),
             "speed_kmh": 60, "pack_current": -30, "pack_voltage": 400}
            for i in range(20)]
    assert [kind for kind, _ in predict.sessions(rows)] == ["drive"]
