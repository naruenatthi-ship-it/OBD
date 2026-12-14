import datetime
import json

from deepal_s05 import cell_history


def drive(resistance=0.6, lag_mv=0.0, interval=45):
    """S05 at rest, discharging and coasting. Cell 19 has a different IR."""
    start = datetime.datetime(2026, 4, 5, 10)
    rows = []
    for i, current in enumerate([0, 50, 0, 0, 60, 0, 0, 40, 0]):
        cells = [3.3 - 0.0003 * current] * 120
        cells[18] = 3.3 - resistance * current / 1000
        if i % 3 == 2:
            cells[18] -= lag_mv / 1000
        rows.append({"_t": start + datetime.timedelta(seconds=i * interval),
                     "cells": cells, "pack_current": current,
                     "soc": 50, "batt_temp_max": 32})
    return rows


def test_ir_sag_and_recovery_survive_cache_round_trip():
    rows = drive(lag_mv=2)
    rows.insert(2, {"cells": None})
    trip = cell_history.summarize(rows)
    report = cell_history.report([("2026-04-05", json.loads(json.dumps(trip)))])
    month, = report["months"]
    cells = month["cells"]
    assert month["month"] == "2026-04" and len(cells) == 120
    assert cells[0] == {"ir": 0.3, "sag": 15, "recovery": 0, "n": 6}
    assert 0.56 < cells[18]["ir"] < 0.60
    assert cells[18]["sag"] == 30 and cells[18]["recovery"] == 2
    assert not report["watch"]


def test_rejects_short_gappy_partial_and_mismatched_sweeps():
    assert not cell_history.summarize(drive()[:5])
    assert not cell_history.summarize(drive(interval=300))
    for key, bad in (("cells", [3.31] * 119), ("cells", [None] * 120),
                     ("cells", [float("nan")] * 120), ("soc", 97),
                     ("batt_temp_max", 39), ("pack_current", None)):
        rows = drive()
        rows[4][key] = bad
        assert not cell_history.summarize(rows)
    assert not cell_history.report([("2026-04-05", {})])["months"]


def test_no_ir_for_wrong_sign_or_inconsistent_voltage():
    rows = drive(resistance=-0.3)
    rows[4]["cells"][42] += 0.09
    trip = cell_history.summarize(rows)
    assert trip["ir"][18] is None
    assert trip["ir"][42] is None
    assert trip["ir"][119] == 0.3


def test_no_recovery_without_a_return_to_light_load():
    rows = drive()
    for row in rows:
        row["pack_current"] += 20
    month, = cell_history.report([
        ("2026-04-05", cell_history.summarize(rows))])["months"]
    assert month["cells"][0]["recovery"] is None


def test_watch_requires_independent_days_and_expires():
    weak = cell_history.summarize(drive())
    normal = cell_history.summarize(drive(0.3))
    duplicate = [("2026-05-01", weak)] * 5
    assert cell_history.report(duplicate)["watch"] == []
    records = [("2026-05-%02d" % n, weak) for n in range(1, 4)]
    assert cell_history.report(records)["watch"] == [19]
    records.extend(("2026-05-%02d" % n, normal) for n in range(4, 7))
    assert cell_history.report(records)["watch"] == []


def test_monthly_trend_uses_pack_median():
    records = [("2026-%02d-01" % n, cell_history.summarize(drive(ir)))
               for n, ir in enumerate([0.30, 0.35, 0.40], 1)]
    result = cell_history.report(records)
    assert [m["month"] for m in result["months"]] == [
        "2026-01", "2026-02", "2026-03"]
    assert any("#19" in note and "สูงขึ้น" in note for note in result["notes"])
    assert not result["watch"]


def test_repeated_module_note_requires_multiple_cells_and_days():
    trip = cell_history.summarize(drive())
    trip["groups"] = [[1, 10], [11, 20], [21, 120]]
    records = [("2026-04-%02d" % n, trip) for n in range(1, 4)]
    assert not any("โมดูล" in s for s in cell_history.report(records)["notes"])
    trip["ir"][19] = trip["ir"][18]
    result = cell_history.report(records)
    assert result["watch"] == [19, 20]
    assert any("#11–20" in s and "ยังไม่ยืนยัน" in s for s in result["notes"])
