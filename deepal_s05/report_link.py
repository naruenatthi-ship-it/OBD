"""Opt-in private report delivery on the Pi. Never run on the VPS."""

import base64
from datetime import datetime, timezone
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler, Request
import warnings

from . import progress, roadlab

REPO = "OBD-Reports"
FILE = "latest.json"
SETUP = """เชื่อมรายงานส่วนตัวกับ GitHub ของคุณ
1. สร้าง OBD-Reports เลือก Private และเพิ่ม README
https://github.com/new?name=OBD-Reports&visibility=private
2. ถ้า ChatGPT เข้าถึงทุกคลังอยู่แล้ว ข้ามขั้นนี้ได้ มิฉะนั้นเพิ่ม OBD-Reports ที่
https://github.com/settings/installations
3. สร้าง Fine-grained token เลือก Only select repositories เฉพาะ OBD-Reports
   ให้สิทธิ์ Contents แบบ Read and write แล้ววางรหัสที่นี่ครั้งเดียว
https://github.com/settings/personal-access-tokens/new?name=OBD-Reports&contents=write
Pi จะส่งเฉพาะวันที่บันทึกล่าสุด สรุปสุขภาพแบต ผลสแกนรวม และเบาะแสรหัสที่ยังไม่ยืนยัน เมื่อซิงก์สำเร็จ
GitHub เก็บประวัติการแก้ไขไฟล์ โปรดเก็บคลังนี้เป็นส่วนตัวตลอด
รหัสเก็บที่ Pi เท่านั้น ห้ามส่งรหัสให้ใครหรือวางในแชต กด Ctrl+C เพื่อยกเลิก"""


class LinkError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(token, path, body=None):
    url = "https://api.github.com" + path
    req = Request(url, headers={"Authorization": "Bearer " + token,
                                "Accept": "application/vnd.github+json",
                                "User-Agent": "S05-private-report",
                                "Content-Type": "application/json"},
                  method="GET" if body is None else "PUT",
                  data=None if body is None else json.dumps(body).encode())
    try:
        with build_opener(NoRedirect).open(req, timeout=12) as f:
            result = json.loads(f.read(262144))
            if not isinstance(result, dict):
                raise ValueError()
            return result
    except HTTPError as exc:
        if body is None and exc.code == 404 and path.endswith("/contents/" + FILE):
            return None
        if exc.code in (401, 403, 404):
            raise LinkError("ตรวจสิทธิ์หรือวันหมดอายุของรหัส และชื่อคลังส่วนตัว OBD-Reports") from None
        raise LinkError("GitHub ยังไม่รับรายงาน กรุณาลองอีกครั้ง") from None


def destination(token, owner, pinned=None):
    if not isinstance(owner, str) or not re.fullmatch("[A-Za-z0-9-]{1,39}", owner):
        raise LinkError("ชื่อบัญชี GitHub ไม่ถูกต้อง")
    path = "/repos/%s/%s" % (owner, REPO)
    meta = request(token, path)
    rid = meta.get("id")
    if (meta.get("private") is not True or meta.get("visibility") != "private"
            or meta.get("fork") is not False or meta.get("archived") is not False
            or meta.get("full_name", "").lower() != (owner + "/" + REPO).lower()
            or type(rid) is not int or rid <= 0 or (pinned is not None and pinned != rid)):
        raise LinkError("หยุดส่งแล้ว ต้องใช้คลัง OBD-Reports เดิมที่เป็น Private เท่านั้น")
    return path + "/contents/" + FILE, rid


def upload(config, summary):
    token, owner, rid = config["token"], config["owner"], config["id"]
    if type(rid) is not int:
        raise LinkError("กรุณาเชื่อมบัญชีใหม่")
    path, _ = destination(token, owner, rid)
    raw = (json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2,
                      allow_nan=False) + "\n").encode()
    payload = {"message": "Update S05 summary", "content": base64.b64encode(raw).decode()}
    existing = request(token, path)
    if existing is not None:
        if existing.get("type") != "file" or existing.get("encoding") != "base64":
            raise LinkError("ชื่อไฟล์ latest.json ถูกใช้แล้ว")
        old = base64.b64decode(existing["content"])
        if old == raw:
            return False
        if json.loads(old).get("schema") != summary["schema"]:
            raise LinkError("ไฟล์ latest.json เป็นข้อมูลอื่น จึงไม่เขียนทับ")
        payload["sha"] = existing["sha"]
    # Revalidate after the file lookup, immediately before the conditional write.
    destination(token, owner, rid)
    request(token, path, payload)
    return True


def location():
    # Outside the data, app, and source trees. None of these files are synced.
    return Path.home() / ".config" / "deepal-obd" / "reports"


def status():
    folder = location()
    if not (folder / "connection").exists():
        return "ปิดอยู่"
    state = roadlab.read_json(folder / "state", {})
    last = state.get("last")
    if state.get("failed"):
        return "ส่งไม่สำเร็จ จะลองใหม่เมื่อซิงก์" + (" · สำเร็จล่าสุด " + last if last else "")
    return "ตรวจรายงานล่าสุด " + last if last else "รอผลวิเคราะห์รอบแรก"


def setup():
    print(SETUP)
    if not sys.stdin.isatty():
        raise LinkError("กรุณาเปิดจาก Termius เพื่อป้อนรหัสแบบซ่อน")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("วางรหัส GitHub ที่นี่ (ซ่อนข้อความ) ")
    if not re.fullmatch(r"github_pat_[a-zA-Z0-9_]{20,250}", token):
        raise LinkError("ต้องใช้ Fine-grained token สำหรับคลังรายงานเท่านั้น")
    owner = request(token, "/user").get("login")
    _, rid = destination(token, owner)
    return {"token": token, "owner": owner, "id": rid}


def run(action, data):
    folder = location()
    connection = folder / "connection"
    state = folder / "state"
    if action == "menu":
        if connection.exists():
            print(status())
            choice = input("1 ส่งตอนนี้ · 2 ดูข้อมูลที่จะส่ง · 3 เปลี่ยนรหัส · 4 ปิดการส่ง · Enter ย้อนกลับ ")
            action = {"1": "sync", "2": "preview", "3": "setup", "4": "off"}.get(choice)
            if not action:
                return
        else:
            action = "setup"
    if action == "status":
        print(status())
        return
    if action == "preview":
        print(json.dumps(progress.summary(data), ensure_ascii=False, indent=2))
        return
    if action == "auto" and not connection.exists():
        return
    if action not in ("setup", "sync", "auto", "off"):
        raise LinkError("เลือก setup, status, preview, sync หรือ off")
    config = setup() if action == "setup" else None
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "off":
            connection.unlink(missing_ok=True)
            state.unlink(missing_ok=True)
            print("ปิดการส่งและลบรหัสบน Pi แล้ว ประวัติเดิมยังอยู่บน GitHub คุณเพิกถอนรหัสที่ GitHub ได้")
            return
        if config:
            roadlab.atomic_write(connection, json.dumps(config))
            roadlab.atomic_write(state, "{}")
            print("เชื่อมคลังส่วนตัวแล้ว")
        elif not connection.exists():
            if action == "auto":
                return
            raise LinkError("ยังไม่ได้เปิดการส่งรายงาน")
        if not (data / roadlab.REPORT).is_file():
            print("รอผลวิเคราะห์จาก VPS รอบแรก")
            return
        previous = roadlab.read_json(state, {})
        try:
            changed = upload(roadlab.read_json(connection), progress.summary(data))
        except Exception:
            roadlab.atomic_write(state, json.dumps(dict(previous, failed=True)))
            raise
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        roadlab.atomic_write(state, json.dumps({"last": stamp}))
        if action != "auto":
            print("ส่งรายงานส่วนตัวแล้ว" if changed else "รายงานส่วนตัวเป็นปัจจุบันแล้ว")


def main():
    os.umask(0o077)
    try:
        run(sys.argv[1], Path(sys.argv[2]))
    except LinkError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("ยกเลิกการเชื่อมบัญชี", file=sys.stderr)
        return 1
    except Exception:
        # Never print API responses, headers, paths or input on failure.
        print("ส่งรายงานไม่ได้ กรุณาตรวจการเชื่อมต่อและข้อมูลสรุป", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
