"""Exercise the Pi private link with synthetic drives and an in-memory GitHub."""

import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
from urllib.error import HTTPError

import pytest

from deepal_s05 import dashboard, progress, report_link as link, roadlab
from test_roadlab import drive


@pytest.fixture
def linked(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    data = tmp_path / "recordings"
    data.mkdir()
    for day in range(1, 4):
        drive(data, day)
    roadlab.publish(data, roadlab.analyze(data))
    (data / "survey.json").write_text(json.dumps({
        "tasks": [{"start": 5, "next": 7, "end": 10}], "found": 1, "checked": 2}))
    remote = {"private": True, "visibility": "private", "id": 321, "archived": False,
              "fork": False, "full_name": "driver/OBD-Reports"}
    saved, calls = {}, []
    secret = "github_" + "pat_" + secrets.token_hex(25)
    monkeypatch.setattr(link.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(link.getpass, "getpass", lambda _: secret)

    def api(token, path, body=None):
        assert token == secret
        calls.append((path, body))
        if path == "/user":
            return {"login": "driver"}
        if path == "/repos/driver/OBD-Reports":
            return remote
        assert path == "/repos/driver/OBD-Reports/contents/latest.json"
        if body is not None:
            assert body.get("sha") == saved.get("sha")
            saved.update(content=body["content"], type="file", encoding="base64", sha="ab")
        return saved or None

    monkeypatch.setattr(link, "request", api)
    return data, remote, saved, calls, secret


def test_opt_in_publish_deduplicate_update_and_stop(linked, capsys):
    data, remote, saved, calls, secret = linked
    link.run("auto", data)
    link.run("preview", data)
    assert not calls
    link.run("menu", data)
    report = json.loads(base64.b64decode(saved["content"]))
    assert report["survey"]["completed"] == 2 and report["survey"]["planned"] == 6
    assert report["sessions"] == 3 and report["last_recording_day"] == "2026-01-03"
    assert report["unverified"]["targets"]["7A1_F264"]["sessions"] == 3
    assert "700_F210" in report["candidate_dids"]
    assert "7A1_F264" in json.dumps(report)
    assert not set(report).intersection({"insights", "clips", "raw", "research", "drives"})
    assert "T08:" not in json.dumps(report)
    connection = link.location() / "connection"
    assert connection.stat().st_mode & 0o777 == 0o600
    assert data not in connection.parents
    link.run("auto", data)
    assert sum(body is not None for _, body in calls) == 1
    drive(data, 4)
    roadlab.publish(data, roadlab.analyze(data))
    link.run("auto", data)
    assert sum(body is not None for _, body in calls) == 2
    assert json.loads(base64.b64decode(saved["content"]))["sessions"] == 4
    assert "ตรวจรายงานล่าสุด" in dashboard.tools_page(local=True, lab=True)
    assert "ตรวจรายงานล่าสุด" not in dashboard.tools_page(lab=True)
    link.run("off", data)
    calls.clear()
    link.run("auto", data)
    assert not calls and not connection.exists()
    assert secret not in str(capsys.readouterr()) and secret not in json.dumps(report)


@pytest.mark.parametrize("changes", [
    {"visibility": "public"}, {"private": False}, {"fork": True}, {"archived": True},
    {"full_name": "driver/OBD"}, {"full_name": "other/OBD-Reports"}, {"id": 444},
    {"private": None}])
def test_changed_permissions_identity_or_visibility_block_access(linked, changes):
    data, remote, _, calls, _ = linked
    link.run("setup", data)
    calls.clear()
    remote.update(changes)
    with pytest.raises(link.LinkError):
        link.run("auto", data)
    assert all(body is None for _, body in calls)
    assert "ส่งไม่สำเร็จ" in link.status()


def test_refuse_public_on_setup_and_on_last_check(linked, monkeypatch):
    data, remote, saved, calls, _ = linked
    remote.update(private=False)
    with pytest.raises(link.LinkError):
        link.run("setup", data)
    assert not (link.location() / "connection").exists()
    remote.update(private=True)
    request = link.request
    def change(token, path, body=None):
        if path.endswith("/latest.json"):
            remote.update(private=False)
        return request(token, path, body)
    monkeypatch.setattr(link, "request", change)
    with pytest.raises(link.LinkError):
        link.run("setup", data)
    assert not saved and not any(body for _, body in calls)


def test_report_omits_untrusted_free_text_and_identifiers(linked):
    data, _, _, _, secret = linked
    report = roadlab.read_json(data / roadlab.REPORT)
    report.update(clips=[{"reason": secret}], research={"rank": [secret]},
                  leads={"706_F222": secret, "700_F190": secret, "700_F213": secret},
                  pressure=[{"keys": [secret, "7DF_F100"]}], hypotheses=[secret])
    report["hunt"]["evidence"] = {
        "targets": {"700_F1FB": {"points": 12, "min_c": 34, "max_c": 44, "raw": secret}},
        "soh": [["7A1_F202", 1.6, 0, 2, 100, "%", 4]],
        "thermal": [["700_F1FB", .92, 0, 40, 34, 44, 12, "มอเตอร์"],
                    ["700_F190", .98, 0, 40, 33, 44, 18, secret]],
        "fan": ["706_F230", "700_F1FB"]}
    (data / roadlab.REPORT).write_text(json.dumps(report))
    projected = progress.summary(data)
    text = json.dumps(projected)
    assert not any(x in text for x in (secret, "706_", "F190", "F213", "7DF_", "raw"))
    assert projected["unverified"]["thermal_candidates"][0]["r2"] == .92
    assert projected["unverified"]["soh_candidates"][0]["divide"] == 100


def test_never_replace_another_file(linked):
    data, _, saved, calls, _ = linked
    saved.update(type="file", encoding="base64", content=base64.b64encode(b"{}").decode())
    with pytest.raises(link.LinkError):
        link.run("setup", data)
    assert not any(body for _, body in calls)


def test_deferred_first_report(linked):
    data, _, saved, _, _ = linked
    (data / roadlab.REPORT).unlink()
    link.run("setup", data)
    assert not saved and "รอผล" in link.status()
    roadlab.publish(data, roadlab.analyze(data))
    link.run("auto", data)
    assert saved


def test_no_redirect_or_auth_error_echo(monkeypatch):
    assert link.NoRedirect().redirect_request(None) is None
    class Deny:
        def open(self, req, timeout):
            assert req.full_url.startswith("https://api.github.com/")
            raise HTTPError(req.full_url, 401, "private details", {}, None)
    monkeypatch.setattr(link, "build_opener", lambda _: Deny())
    with pytest.raises(link.LinkError) as exc:
        link.request(secrets.token_hex(), "/user")
    assert "private details" not in str(exc.value)


def test_cli_link_preview_is_local_only(linked):
    data, _, _, _, _ = linked
    conf = data / "conf"
    conf.touch()
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ, OBD_CONF=str(conf), OBD_DATA=str(data), OBD_APP=str(repo))
    result = subprocess.run(["bash", str(repo / "pi/obd"), "link", "preview"],
                            capture_output=True, text=True, env=env, check=True)
    assert json.loads(result.stdout)["sessions"] == 3
    assert not link.location().exists()
