"""Real Git checkouts and a simulated Pi. No host system changes or network."""

import os
import pwd
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

PI = Path(__file__).resolve().parents[1] / "pi"


def git(folder, *args):
    return subprocess.check_output(["git", "-C", str(folder), *args], text=True).strip()


def executable(path, body):
    path.write_text("#!/bin/bash\nset -eu\n" + body)
    path.chmod(0o755)


def commit(repo, message):
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def machine(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("The installed launcher is intentionally restricted to non-root accounts")
    root = tmp_path / "opt"
    repo, src = tmp_path / "remote", tmp_path / "working copy"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "test")
    shutil.copytree(PI, repo / "pi")
    (repo / "examples").mkdir()
    (repo / "examples/watch_live.csv").write_text("header,did\n")
    (repo / "README.md").write_text("initial")
    app = repo / "deepal_s05"
    app.mkdir()
    (app / "__init__.py").touch()
    (app / "__main__.py").write_text("print('ok')")
    commit(repo, "initial")
    git(tmp_path, "clone", "-q", str(repo), str(src))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    conf = tmp_path / "conf"
    conf.write_text("OBD_OPTIONS=''\n")
    calls = tmp_path / "calls"
    calls.touch()
    env = dict(os.environ, OBD_CONF=str(conf), CALLS=str(calls), ROOT=str(root),
               OBD_SYSTEMCTL=str(bin_dir / "systemctl"), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file",
               PATH=str(bin_dir) + ":" + os.environ["PATH"])
    env.pop("PYTHONPATH", None)
    # Exercise the same bootstrap section as the installer, confined to tmp_path.
    launcher = bin_dir / "obd"
    script = (src / "pi/install.sh").read_text()
    bootstrap = script[script.index("sudo install -d -m 700"):script.index('echo "==> สร้างโฟลเดอร์')]
    bootstrap = bootstrap.replace("/usr/local/bin/obd", '"$LAUNCHER"')
    root.mkdir()
    (root / "pi").mkdir()
    (root / "pi/deepal-clock.sh").write_text("protected")
    executable(bin_dir / "sudo", 'exec "$@"')
    subprocess.run(["bash", "-euc", bootstrap], check=True, cwd=src,
                   env=dict(env, APP=str(root), SRC=str(src), LAUNCHER=str(launcher),
                            USER_NAME=pwd.getpwuid(os.getuid()).pw_name))
    launcher.write_text(launcher.read_text().replace("/opt/deepal-obd", str(root)))

    executable(bin_dir / "sudo", """
echo "$*" >> "$CALLS"
[ "$*" = "-n $OBD_SYSTEMCTL restart deepal-obd" ] || exit 71
shift
exec "$@"
""")
    executable(bin_dir / "sleep", "exit 0")
    executable(bin_dir / "systemctl", """
case "$*" in
    "restart deepal-obd") [ ! -f "$ROOT/releases/current/fail" ] ;;
    "is-active --quiet deepal-obd") [ ! -f "$ROOT/releases/current/pi/fail" ] ;;
    *) exit 72 ;;
esac
""")

    def run():
        return subprocess.run([str(launcher), "update"], cwd=tmp_path, env=env, timeout=15,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    return repo, src, root, calls, run


def test_install_then_update_and_no_restart_on_repeat(machine):
    repo, src, root, calls, run = machine
    assert run().returncode == 0 and not calls.read_text()
    (repo / "README.md").write_text("new version")
    (repo / "pi/deepal-clock.sh").write_text("changed in repository")
    (repo / "pi/install.sh").write_text("exit 88")
    rev = commit(repo, "update")
    result = run()
    assert result.returncode == 0, result.stderr
    current = root / "releases/current"
    assert (current / "README.md").read_text() == "new version"
    assert (current / ".revision").read_text().strip() == git(src, "rev-parse", "HEAD") == rev
    assert (root / "pi/deepal-clock.sh").read_text() == "protected"
    assert "ล่าสุด" in run().stdout
    assert len(calls.read_text().splitlines()) == 1
    assert calls.read_text().startswith("-n ")


def test_ssh_clone_uses_public_https_without_prompt_or_remote_edit(machine):
    repo, src, root, calls, run = machine
    ssh = "git@github.com:naruenatthi-ship-it/OBD.git"
    git(src, "remote", "set-url", "origin", ssh)
    git(src, "config", "url.%s.insteadOf" % repo.as_uri(),
        "https://github.com/naruenatthi-ship-it/OBD.git")
    (repo / "README.md").write_text("updated")
    commit(repo, "update")
    result = run()
    assert result.returncode == 0, result.stderr
    assert git(src, "remote", "get-url", "origin") == ssh
    assert (root / "releases/current/README.md").read_text() == "updated"


def test_rollback_then_successful_retry(machine):
    repo, src, root, calls, run = machine
    (repo / "pi/fail").touch()
    commit(repo, "bad service")
    result = run()
    assert result.returncode and "กลับมาใช้เวอร์ชันเดิม" in result.stderr
    assert os.readlink(root / "releases/current") == "initial"
    assert len(calls.read_text().splitlines()) == 2
    (repo / "pi/fail").unlink()
    commit(repo, "repaired")
    assert run().returncode == 0
    assert os.readlink(root / "releases/current") != "initial"


@pytest.mark.parametrize("problem", ["no-network", "syntax", "local-commits"])
def test_error_before_switch_keeps_service_running(machine, problem):
    repo, src, root, calls, run = machine
    if problem == "no-network":
        repo.rename(repo.with_name("offline"))
    elif problem == "syntax":
        (repo / "deepal_s05/__main__.py").write_text("if")
        commit(repo, "syntax error")
    else:
        (src / "README.md").write_text("local change")
        commit(src, "local")
    result = run()
    assert result.returncode != 0
    assert not calls.read_text() and os.readlink(root / "releases/current") == "initial"
    assert not list((root / "releases").glob("app.*"))


def test_root_services_outside_writable_releases():
    assert "WorkingDirectory=/opt/deepal-obd/releases/current" in (PI / "deepal-obd.service").read_text()
    assert "User=@USER@" in (PI / "deepal-obd.service").read_text()
    for unit in ("deepal-clock", "deepal-clock-save", "deepal-hotspot"):
        assert "/releases/" not in (PI / (unit + ".service")).read_text()
    assert "NOPASSWD: ALL" not in (PI / "install.sh").read_text()
