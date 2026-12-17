"""Progress is per ECU and hypothesis. Public views never include raw history."""

import json
import sqlite3

import pytest

from deepal_s05 import bms_hunt, codes, codes_page, roadlab
from test_bms_hunt import sweep
from test_trip_insights import save


def keyed(data):
    rows = {r["key"]: r for r in data["rows"]}
    assert len(rows) == len(data["rows"])
    return rows


def test_fresh_sweeps_reach_dashboard_after_sync(tmp_path):
    for day in (1, 2):
        save(tmp_path, [sweep(i, day) for i in range(15)])
        report = roadlab.analyze(tmp_path)
        roadlab.publish(tmp_path, report)
        board = codes.snapshot(tmp_path)
        rows = keyed(board)
        for did in bms_hunt.INDEX:
            item = rows["7A1_"+did]
            assert item["index"]["hits"] == item["index"]["samples"] == day*15
            assert item["index"]["days"] == day and item["index"]["distinct"] == 3
            assert item["state"] == ("testing" if day == 1 else "lead")
            assert item["index"]["last"] == "0%d/01/2026" % day
        assert rows["7A1_F256"]["points"] == day*15
        assert rows["7A1_F256"]["sessions"] == day
        assert board["last"] == "0%d/01/2026 10:01" % day
        assert 'href="/codes"' in (tmp_path/"roadlab.html").read_text()


@pytest.mark.parametrize("hits,days,distinct,state", [
    (17, 2, 3, "lead"), (16, 2, 3, "testing"), (19, 1, 3, "testing"),
    (20, 3, 2, "testing"), (9, 2, 3, "conflict"), (10, 2, 3, "testing")])
def test_grade_boundary_and_no_automatic_confirmation(hits, days, distinct, state):
    fake = dict(samples=20, hits=hits, days=days, distinct=distinct, state="verified")
    report = {"bms_tests": {"positions": {"F254": fake}}, "leads": {"7A1_F254": "ignored"}}
    item = keyed(codes.board(report))["7A1_F254"]
    assert item["state"] == state
    assert item["index"]["state"] == state


def test_separate_counter_directions_and_same_did_on_other_ecu():
    trips = [dict(time="2026-01-0%d" % day, positions={}, counters=[[6, 6, 0], [0, 0, 5]])
             for day in (1, 2, 3)]
    report = {"bms_tests": bms_hunt.report(trips), "leads": {"700_F264": "ignored"}}
    rows = keyed(codes.board(report))
    assert rows["7A1_F264"]["out"]["active"] == 3
    assert rows["7A1_F264"]["out"]["opposite"] == 3
    assert rows["7A1_F264"]["in"]["state"] == "testing"
    assert rows["7A1_F264"]["state"] == "lead"
    assert "out" not in rows["700_F264"]


def test_offline_checkpoint_is_count_only_and_never_creates_db(tmp_path):
    path = tmp_path / ".discovery.db"
    initial = keyed(codes.snapshot(tmp_path))
    assert not path.exists()
    assert initial["7A1_F254"]["state"] == "waiting"
    assert initial["7A7_FD0A"]["state"] == "verified"
    assert initial["7A1_F27D"]["state"] == "waiting"
    assert initial["7A1_F233"]["state"] == "conflict"
    db = sqlite3.connect(path)
    db.execute("create table history(name text primary key, data text)")
    for key in ("700_F1FB", "700_F190", "706_F112", "700_F213", "position"):
        db.execute("insert into history values (?,?)", (key, json.dumps([["secret"]]*3)))
    db.commit()
    db.close()
    board = codes.snapshot(tmp_path)
    assert keyed(board)["700_F1FB"]["saved"] == 3
    assert board["last"] is None
    assert not any(x in json.dumps(board) for x in ("706_", "F190", "F213", "secret"))


def test_legacy_missing_and_corrupt_files(tmp_path):
    file = tmp_path / roadlab.REPORT
    file.write_text(json.dumps({"version": 1, "bms_tests": {"notes": ["secret"]},
                                "last": "2026-02-01T04:05:06"}))
    data = codes.snapshot(tmp_path)
    assert data["legacy"] and "secret" not in json.dumps(data)
    assert keyed(data)["7A1_F254"]["state"] == "waiting"
    for broken in ('{"version":1, "hunt":null}', '{"version":1,'):
        file.write_text(broken)
        assert codes.snapshot(tmp_path)["damaged"]


def test_only_valid_metadata_and_allowed_evidence_in_page(tmp_path):
    private = "</script>secret"
    report = dict(version=1, last=private, leads={"700_F213": private, "7A1_F228": private},
                  pressure=[{"keys": ["700_F202", "706_F222"], "text": private}],
                  hunt={"samples": {"700_F190": [1,1,private], "700_F211": [12,2,private]},
                        "evidence": {"thermal": [["700_F1FB", .89, 0, 40, 30, 41, 12, "แบต"]]}})
    (tmp_path/roadlab.REPORT).write_text(json.dumps(report))
    (tmp_path/"survey.json").write_text(json.dumps({"tasks":[{"start":0,"end":99,"next":25}],
                                                    "found":5, "paused":True}))
    board = codes.snapshot(tmp_path)
    rows = keyed(board)
    assert rows["7A1_F228"]["state"] == "verified"
    assert rows["700_F1FB"]["state"] == rows["700_F202"]["state"] == "lead"
    assert rows["700_F211"]["last"] is None
    assert board["scan"] == {"planned":100, "completed":25, "answered":5} and board["paused"]
    page = codes_page.render(board)
    assert not any(token in page for token in ("F190", "706_", "F213", "secret"))
    assert private not in codes_page.render({"test":private})
