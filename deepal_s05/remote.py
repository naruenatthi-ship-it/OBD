"""Viewing the car from anywhere: the Pi copies its data folder to a
server (pi/obd `vps sync`), and the server shows the same pages from
those files with `serve`, behind a password. Nothing on the server
talks to the car; the "live" page shows the newest recorded row.
"""

import csv
import datetime
import glob
import json
import math
import os
import re
from . import datafiles, snapshot

ARRAY_KEY = re.compile(r"^(cells|temps)_(\d+)$")


class LatestFile:
    """Stands in for the dashboard poller: /data is the last row of the
    newest drive_*.csv, marked with its age."""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self._cached = None

    def latest_row(self):
        # Syncing an old file again should not turn it into today's reading.
        files = []
        for path in glob.glob(os.path.join(self.data_dir, "drive_*.csv")):
            try:
                stat = os.stat(path)
            except OSError:
                continue
            date = datafiles.recorded_time(os.path.basename(path), stat.st_mtime)
            files.append((date, path, stat.st_ino, stat.st_mtime_ns, stat.st_size))
        for stamp in sorted(files, reverse=True):
            # /data is polled every two seconds. Reparse a multi-MB drive
            # only after a change, including an atomic rsync replacement.
            cached = self._cached
            if cached and cached[0] == stamp:
                return cached[1]
            last = None
            try:
                with open(stamp[1], newline="", encoding="utf-8",
                          errors="replace") as f:
                    for row in snapshot.recorded_rows(f):
                        try:
                            datetime.datetime.fromisoformat(row.get("time", ""))
                        except ValueError:
                            continue
                        last = row
            except (OSError, csv.Error):
                pass
            if last:
                self._cached = (stamp, last)
                return last
        return None

    def json(self):
        row = self.latest_row()
        data = {"time": None, "values": {}, "arrays": {}, "errors": {},
                "alerts": [], "error": None, "files": True, "info": {},
                "labels": {}, "custom": [],
                "status": "ยังไม่มีข้อมูลจาก Pi"}
        if row:
            arrays = {}
            for k, v in row.items():
                m = ARRAY_KEY.match(k or "")
                try:
                    num = float(v)
                except (TypeError, ValueError):
                    num = None
                if num is not None and not math.isfinite(num):
                    num = None
                if m:
                    arrays.setdefault(m.group(1), {})[int(m.group(2))] = num
                elif num is not None and k != "elapsed_s" and not k.startswith(
                        ("did_", "probe_")):
                    data["values"][k] = num
            for key, readings in arrays.items():
                # Preserve physical indexes on the remote dashboard too.
                if None not in readings.values() and min(readings) == 1 and \
                        max(readings) == len(readings):
                    data["arrays"][key] = [readings[i] for i in sorted(readings)]
                elif any(v is not None for v in readings.values()):
                    data["errors"][key] = "อ่านข้อมูลไม่ครบชุด"
            try:
                t = datetime.datetime.fromisoformat(row["time"])
                data["time"] = t.timestamp()
                data["status"] = "ข้อมูลล่าสุดที่ Pi ส่งมา (%s)" % \
                    t.strftime("%d/%m %H:%M")
            except (KeyError, ValueError):
                pass
        return json.dumps(data, ensure_ascii=False)
