"""Navigation from a home-screen install, including password-protected copies."""

import base64
import threading
import urllib.error
import urllib.request

import pytest

from deepal_s05 import autopilot, dashboard


@pytest.mark.parametrize("car_key,has_data", [
    ("deepal-s05", True), ("crv-hybrid", True), ("deepal-s05", False)])
def test_lab_links_follow_available_routes(tmp_path, car_key, has_data):
    server = dashboard.make_server(
        autopilot.State([], []), port=0, password="test",
        data_dir=str(tmp_path) if has_data else None, car_key=car_key)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_port

    def get(path):
        req = urllib.request.Request(base + path)
        req.add_header("Authorization", "Basic " +
                       base64.b64encode(b"u:test").decode())
        with urllib.request.urlopen(req) as response:
            return response.read().decode()

    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(base + "/lab")
        assert denied.value.code == 401
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(base + "/replay")
        assert denied.value.code == 401
        available = car_key == "deepal-s05" and has_data
        for route in ("/codes", "/codes.json"):
            with pytest.raises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(base + route)
            assert denied.value.code == 401
            if not available:
                with pytest.raises(urllib.error.HTTPError) as missing:
                    get(route)
                assert missing.value.code == 404
        home = get("/")
        assert ('href="/codes"' in home) == available
        assert ('href="/lab"' in home) == available
        assert ('id="tabbar" hidden' in home) == (not has_data)
        assert ('href="/replay"' in home) == available
        if has_data:
            assert ('href="/codes"' in get("/tools")) == available
            assert ('href="/replay"' in get("/tools")) == available
            assert ('href="/lab"' in get("/tools")) == available
        if available:
            assert 'href="/codes"' in get("/lab")
            assert "data-appbar" in get("/codes")
            assert "7A1_F254" in get("/codes.json")
            assert 'href="/replay"' in get("/lab")
            assert "data-appbar" in get("/replay")
            with pytest.raises(urllib.error.HTTPError) as missing:
                get("/replay?day=..%2F")
            assert missing.value.code == 404
        else:
            with pytest.raises(urllib.error.HTTPError) as missing:
                get("/replay")
            assert missing.value.code == 404
            with pytest.raises(urllib.error.HTTPError) as missing:
                get("/lab")
            assert missing.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
