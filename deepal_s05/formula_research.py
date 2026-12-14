"""VPS-only public profile lookup. Treat every profile as untrusted data."""

import ast
from datetime import datetime
import json
import math
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
import time
from urllib.parse import quote
from urllib.request import build_opener, HTTPRedirectHandler

from . import config, discovery

SOURCES = (("ABRP", "Iternio-Planning-AB/ev-obd-pids", "main"),
           ("ชุมชน", "jpires71/Deepal_S05_PIDs", "main"),
           ("OVMS", "openvehicles/Open-Vehicle-Monitoring-System-3", "master"))
MODELS = ("S05", "S07", "L07", "Mazda6e")
REFERENCE = {"F228": "pack_voltage", "F229": "pack_current", "F22F": "soc",
             "F252": "batt_temp_max", "F253": "batt_temp_min",
             "F250": "cell_v_max", "F251": "cell_v_min"}
FIELDS = {"voltage": ("pack_voltage", .3), "current": ("pack_current", .5),
          "soc": ("soc", 1), "battery_temp_max": ("batt_temp_max", 1),
          "battery_temp_min": ("batt_temp_min", 1), "odometer": ("odometer_km", 1),
          "cell_max_voltage": ("cell_v_max", .003), "cell_min_voltage": ("cell_v_min", .003),
          "soh": ("estimate", 5), "energy_available_candidate": ("remaining", 3)}
CACHE = ".vps_formulas"
REFERENCE_FIELDS = tuple(dict.fromkeys(field for field, _ in FIELDS.values()
                                      if field not in ("estimate", "remaining")))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url):
    with build_opener(NoRedirect).open(url, timeout=4) as f:
        data = f.read(5000001)
        if len(data) > 5000000:
            raise ValueError()
        return json.loads(data)


def compile_math(expr):
    # Permit byte shifts only as a literal byte multiplied by a fixed constant.
    expr = re.sub(r"\b([A-D])\s*<<\s*(8|16|24)\b",
                  lambda m: "(%s*%d)" % (m[1], 1 << int(m[2])), expr)
    if not re.fullmatch(r"[A-D0-9 +*/().-]{1,96}", expr) or "**" in expr or "//" in expr:
        raise ValueError()
    tree, used = config.compile_formula(expr)
    if not used or any(isinstance(node, ast.Constant) and abs(node.value) > 2**24
                       for node in ast.walk(tree)):
        raise ValueError()
    return tree, used


def parse(data, source):
    from .cli import PRIVATE_DIDS
    if not isinstance(data, dict):
        return []
    out = []
    for label in FIELDS:
        item = data.get(label)
        if not isinstance(item, dict):
            continue
        ecu, header = item.get("ecu"), item.get("header")
        if not header and re.fullmatch("7[A-F0-9]{2}", str(ecu)):
            header = "%03X" % (int(ecu, 16) - 8)
        cmd = item.get("command")
        expr = item.get("formula", item.get("equation"))
        if not (isinstance(expr, str) and isinstance(header, str) and
                isinstance(cmd, str) and re.fullmatch("22[0-9A-F]{4}", cmd) and
                discovery.eligible_key((header, cmd[2:]), set(), PRIVATE_DIDS)):
            continue
        try:
            compile_math(expr)
        except (config.ConfigError, ValueError, ArithmeticError):
            continue
        out.append([source, header + "_" + cmd[2:], label, expr])
    return out


def refresh(old):
    result = {}
    for source, repo, branch in SOURCES:
        entry = dict(old.get(source, {}))
        if time.time() - entry.get("checked", 0) < (86400 if entry.get("error") else 604800):
            result[source] = entry
            continue
        try:
            tree = fetch("https://api.github.com/repos/%s/git/trees/%s?recursive=1" % (repo, branch))
            formulas, models = [], set()
            files = {}
            if tree.get("truncated"):
                raise ValueError()
            for f in tree["tree"]:
                path = f["path"]
                if f["type"] != "blob" or not path.lower().endswith(".json"):
                    continue
                for model in MODELS:
                    if model.lower() in re.sub("[^a-z0-9]", "", path.lower()):
                        files[path] = model
            for path in sorted(files, key=lambda p: ("Clean" not in p, p))[:8]:
                url = "https://raw.githubusercontent.com/%s/%s/%s" % (repo, branch, quote(path))
                try:
                    found = parse(fetch(url), source + " " + files[path])
                except ValueError:
                    continue
                if found:
                    models.add(files[path])
                    formulas.extend(found)
            entry = {"formulas": formulas, "models": sorted(models),
                     "date": datetime.now().date().isoformat()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            entry["error"] = True
        entry["checked"] = time.time()
        result[source] = entry
    return result


def catalog(folder):
    from .roadlab import read_json, atomic_write
    path = Path(folder) / CACHE
    data = read_json(path, {})
    if all(time.time() - data.get(k, {}).get("checked", 0) <
           (86400 if data.get(k, {}).get("error") else 604800) for k, _, _ in SOURCES):
        return data
    # Bound the whole fetch, even on slow DNS or a stalled connection.
    try:
        run = subprocess.run([sys.executable, "-m", "deepal_s05.formula_research"],
                             input=json.dumps(data), text=True, capture_output=True,
                             timeout=24, check=True)
        data = json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        data = {k: dict(data.get(k, {}), checked=time.time(), error=True) for k, _, _ in SOURCES}
    atomic_write(path, json.dumps(data))
    return data


def samples(rows):
    result = {}
    for r in rows:
        for key, raw in r["research"].items():
            bucket = result.setdefault(key, [])
            if len(bucket) < 12:
                bucket.append([raw, [r.get(k) for k in REFERENCE_FIELDS]])
    return result


def rank(trips, sources):
    from . import signal_hunt
    notes, results, available = [], [], set()
    for name, entry in sources.items():
        available.update(entry.get("models", []))
        notes.append(name + " · " + entry.get("date", "ยังไม่มีข้อมูล") +
                     (" · เชื่อมต่อไม่ได้ จะลองใหม่" if entry.get("error") else
                      " · %d สูตร" % len(entry["formulas"])))
        for source, key, label, expr in entry.get("formulas", []):
            tree, used = compile_math(expr)
            field, tolerance = FIELDS[label]
            errors = []
            for trip in trips[-40:]:
                diffs = []
                caps = [p["capacity"]["ah"] for p in trip["parts"]
                        if "capacity" in p and p["type"] == "drive"]
                for raw, values in trip["research"].get(key, []):
                    ref = dict(zip(REFERENCE_FIELDS, values))
                    actual = ref.get(field)
                    if field == "estimate" and caps:
                        actual = median(caps) * 100 / signal_hunt.RATED
                    if field == "remaining":
                        actual = ref["soc"] * .561
                    try:
                        if actual is not None and len(raw) >= used*2:
                            value = config.evaluate(tree, bytes.fromhex(raw), 56.1)
                            if math.isfinite(value):
                                diffs.append(abs(value-actual))
                    except (ArithmeticError, ValueError):
                        continue
                if len(diffs) >= 3:
                    errors.append(median(diffs))
            if len(errors) >= 2:
                score = sum(x <= tolerance for x in errors) / len(errors)
                results.append((score, "%s · %s · %s ตรงเกณฑ์ %d/%d ช่วง" %
                                (source, key.replace("_", " "), expr,
                                 sum(x <= tolerance for x in errors), len(errors))))
    missing = [m for m in MODELS if m not in available]
    if missing:
        notes.append("ยังไม่มีสูตรที่รองรับสำหรับ " + ", ".join(missing))
    return {"notes": notes, "rank": [s for _, s in sorted(results, reverse=True)[:24]]}


if __name__ == "__main__":
    print(json.dumps(refresh(json.load(sys.stdin))))
