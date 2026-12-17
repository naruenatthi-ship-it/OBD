"""S05 drive replay, using entirely synthetic day files."""

from datetime import timedelta

import pytest

from deepal_s05 import replay, replay_page, roadlab
from test_trip_insights import START, sample, save

DAY = "20260120"


@pytest.mark.parametrize("a,b,draw,regen", [
    (20, -20, 5, 5), (-30, 10, 1.25, 11.25), (0, -10, 0, 5), (20, 20, 20, 0)])
def test_integral_on_both_sides_of_zero(a, b, draw, regen):
    assert replay.split_power(a, b, 36) == pytest.approx((draw/100, regen/100))


def test_power_cut_and_cache_refresh(tmp_path):
    rows = [sample(i) for i in range(13)]
    path = save(tmp_path, rows)
    first, = replay.trips(tmp_path, DAY)
    assert (first["km"], first["out"], first["in"]) == (1.33, .333, 0)
    assert not first["partial"]
    assert "in" not in first["marks"]
    rows += [sample(i, START + timedelta(seconds=120)) for i in range(13)]
    rows[-3]["pack_current"] = "NaN"
    save(tmp_path, rows)
    with path.open("ab") as f:
        f.write(b"\x00incomplete,1,2,3\n2026-01-20T10:05:00,80")
    last, older = replay.trips(tmp_path, DAY)
    assert older == first
    assert last["start"] == "10:02:00" and last["partial"]
    assert last["out"] == .278 and last["points"][-3][2] is None


def test_ignore_parked_charging_and_short_recordings(tmp_path):
    rows = [sample(i) for i in range(10)]
    rows += [sample(i, speed_kmh=0, motor_rpm=0, pack_current=-125) for i in range(10, 32)]
    rows += [sample(i, speed_kmh=10) for i in range(32, 40)]
    save(tmp_path, rows)
    drive, = replay.trips(tmp_path, DAY)
    assert drive["count"] == 10 and drive["in"] == 0
    save(tmp_path, rows[10:32])
    assert not replay.trips(tmp_path, DAY)


def test_long_drive_preserves_extrema_and_scan_at_peak():
    rows = [sample(i, delta=0, cells=[3.3]*120) for i in range(1200)]
    rows[97].update(power=-35, motor_temp=81)
    rows[1].update(power=None)
    rows[221].update(power=89)
    rows[499].update(delta=40, cells=[3.26]+[3.3]*119)
    drive = replay.summarize(rows)
    points, scans = drive["points"], drive["scans"]
    assert len(points) <= replay.MAX_POINTS and len(scans) <= replay.MAX_SCANS
    assert points[1][2] is None or 1 in drive["breaks"]["2"]
    assert points[0][0] == 0 and points[-1][0] == 5995
    for name, pos in [("out", 221), ("in", 97), ("motor", 97), ("spread", 499)]:
        assert points[drive["marks"][name]][0] == pos * 5
    assert {t for t, _ in scans} <= {pt[0] for pt in points}
    assert [499*5, [3260]+[3300]*119] in scans


def test_private_fields_and_cached_cell_readings_are_not_sent(tmp_path):
    rows = [sample(i, **dict.fromkeys(roadlab.COLUMNS, 3.3), cells_fresh=int(i == 3),
                   cells_delta_mv=99,
                   lab_event="</script>secret", did_701_1111="AABBCCEE", odometer_km=987654)
            for i in range(20)]
    save(tmp_path, rows)
    drive, = replay.trips(tmp_path, DAY)
    assert drive["scans"] == [[15, [3300]*120]]
    assert drive["marks"]["spread"] == 3
    html, status = replay_page.page(tmp_path, None)
    assert status == 200 and 'id="recordings"' in html
    assert all(s not in html for s in ("secret", "AABBCCEE", "987654"))
    save(tmp_path, [sample(i, lab_car="crv-hybrid") for i in range(10)])
    assert not replay.trips(tmp_path, DAY)


def test_file_selection_and_empty_day(tmp_path):
    assert replay_page.page(tmp_path, None)[1] == 200
    path = save(tmp_path, [sample(0)])
    (tmp_path/"drive_20260231.csv").touch()
    (tmp_path/"drive_20260122.csv").symlink_to(path)
    assert replay.days(tmp_path) == [DAY]
    for day in ("../20260120", "20260231", "20260122"):
        with pytest.raises(ValueError):
            replay.trips(tmp_path, day)
        assert replay_page.page(tmp_path, day)[1] == 404
    html, status = replay_page.page(tmp_path, DAY)
    assert status == 200 and 'id="recordings"' not in html


def test_newest_drives_first_and_limited(tmp_path):
    save(tmp_path, [sample(i, START + timedelta(minutes=n*2))
                    for n in range(25) for i in range(10)])
    trips = replay.trips(tmp_path, DAY)
    assert len(trips) == replay.MAX_TRIPS and trips[0]["start"] == "10:48:00"
