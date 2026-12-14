"""Synthetic, deliberately uncalibrated drive data for the TPMS search."""

import datetime
import json

from deepal_s05.pressure_search import rank, summarize

START = datetime.datetime(2026, 1, 1, 8)
ECU = ("700", "A000")
SPEEDS = (0, 12, 30, 60, 20, 80, 76, 55, 68, 15, 60, 0)


def trip(hour, make_raw, speeds=SPEEDS):
    start = START + datetime.timedelta(hours=hour)
    return [{"_t": start + datetime.timedelta(minutes=i),
             "speed_kmh": speed, "raw": make_raw(i)}
            for i, speed in enumerate(speeds)]


def pressure(i):
    return [a + i // 2 for a in (100, 101, 98, 99)]


def interleaved(i):
    return {ECU: bytes(v for p in pressure(i) for v in (p, 68 + i))}


def test_rank_requires_independent_trips_and_cooling():
    one = summarize(trip(0, interleaved))
    assert rank([]) == []
    assert rank([one, one]) == []
    assert rank([one, summarize(trip(1, interleaved))]) == []
    second = summarize(trip(24, interleaved))
    matches = rank(json.loads(json.dumps([one, second])))
    assert matches[0]["keys"] == ["700_A000"]
    text = matches[0]["text"]
    assert "1,3,5,7" in text and "2 ทริป" in text
    assert "อุณหภูมิ" in text and "ยังไม่ยืนยัน" in text
    continuing = summarize(trip(24, lambda i: interleaved(i + 12)))
    assert rank([one, continuing]) == []


def test_separate_dids_offset_in_time_and_little_endian():
    def run(hour):
        rows = []
        for i, speed in enumerate(SPEEDS):
            for wheel, v in enumerate(pressure(i)):
                rows.append({
                    "_t": START + datetime.timedelta(hours=hour, minutes=i,
                                                      seconds=wheel * 10),
                    "speed_kmh": speed,
                    "raw": {("780", "B00%d" % wheel):
                            (25 * v).to_bytes(2, "little")}})
        return summarize(rows)
    found = rank([run(0), run(12)])
    assert found[0]["keys"] == ["780_B00%d" % i for i in range(4)]
    assert "ต่ำก่อน" in found[0]["text"]


def test_rejects_wheel_speeds_counters_and_repeated_copies():
    # A narrow speed range, including values a one-byte decoder might
    # otherwise mistake for pressure. The signal follows speed precisely.
    speeds = [98, 100, 102, 102, 103, 105, 106, 109, 110, 110, 112, 113]

    def wheels(i):
        return {ECU: bytes(speeds[i] + j for j in range(4))}

    def counter(i):
        return {ECU: bytes(90 + i + j for j in range(4))}

    def copies(i):
        return {ECU: bytes([100 + i // 2] * 4)}

    assert not summarize(trip(0, wheels, speeds))
    assert not summarize(trip(0, counter))
    assert not summarize(trip(0, copies))
    assert not summarize(trip(0, interleaved, [None] * 12))
    assert not summarize(trip(0, interleaved, [0] * 12))


def test_gap_and_missing_samples_cannot_fake_a_continuous_drive():
    rows = trip(0, lambda i: {ECU: bytes(pressure(i))})
    assert summarize(rows)
    assert not summarize(rows[:3] + rows[-3:])
    rows[5]["raw"] = {}
    assert summarize(rows)
    rows[7]["raw"] = {ECU: b"\x00"}
    assert not summarize(rows)


def test_big_endian_contiguous_fields_and_sparse_sampling():
    def frame(i):
        packed = b"".join((25 * p).to_bytes(2, "big") for p in pressure(i))
        return {ECU: packed}

    days = []
    for hour in (0, 24):
        rows = trip(hour, frame)
        # Irregular watch rotation, including a plateau and one skipped step.
        days.append(summarize([rows[i] for i in (0, 2, 4, 5, 8, 10)]))
    matches = rank(days)
    assert "สูงก่อน" in matches[0]["text"]
    assert "1,3,5,7" in matches[0]["text"]
