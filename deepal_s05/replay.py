"""Read a single day's existing S05 logs, without polling or changing the car."""

from collections import deque
from datetime import datetime
from functools import lru_cache
from pathlib import Path
import re
import threading

from . import predict, roadlab

MAX_STEP = 30
MAX_TRIPS = 16
MAX_POINTS = 540
MAX_SCANS = 80
LOCK = threading.Lock()
# Column zero is elapsed seconds. Do not include raw frames, odometer or identifiers.
FIELDS = ("speed_kmh", "power", "soc", "motor_temp", "batt_temp_max", "delta")


def days(folder):
    result = []
    for path in Path(folder).glob("drive_????????.csv"):
        if not re.fullmatch(r"drive_[0-9]{8}\.csv", path.name) or path.is_symlink():
            continue
        try:
            datetime.strptime(path.stem[6:], "%Y%m%d")
            if path.is_file():
                result.append(path.stem[6:])
        except (ValueError, OSError):
            pass
    return sorted(result, reverse=True)


def split_power(a, b, dt):
    """Integrate a linear ramp on each side of zero; both results in kWh."""
    if a * b < 0:
        positive = max(a, b) ** 2 / abs(a - b)
        negative = min(a, b) ** 2 / abs(a - b)
    else:
        positive, negative = max(a + b, 0), max(-a - b, 0)
    return positive * dt / 7200, negative * dt / 7200


def evenly_spaced(items, n):
    if len(items) <= n:
        return list(items)
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def summarize(rows):
    if len(rows) < 5:
        return None
    start = rows[0]["_t"]
    elapsed = [(r["_t"] - start).total_seconds() for r in rows]
    km = used = gained = speed_secs = power_secs = 0
    points, scans = [], []
    for i, r in enumerate(rows):
        if i:
            a, dt = rows[i-1], elapsed[i] - elapsed[i-1]
            if not 0 < dt <= MAX_STEP:
                raise ValueError("non-contiguous recording")
            if None not in (a["speed_kmh"], r["speed_kmh"]):
                speed_secs += dt
                km += (a["speed_kmh"] + r["speed_kmh"]) * dt / 7200
            if None not in (a["power"], r["power"]):
                power_secs += dt
                pos, neg = split_power(a["power"], r["power"], dt)
                used += pos
                gained += neg
        values = [round(r[k], 2) if r[k] is not None else None for k in FIELDS]
        points.append([elapsed[i]] + values)
        if r["cells"] is not None:
            scans.append((i, [round(v*1000) for v in r["cells"]]))
    if km < .3:
        return None
    # Keep real extrema, even when a long day needs to be downsampled.
    highlights = {}
    for name, col, sign in (("out", 2, 1), ("in", 2, -1), ("motor", 4, 1),
                            ("battery", 5, 1), ("spread", 6, 1), ("speed", 1, 1)):
        index = max((i for i, pt in enumerate(points) if pt[col] is not None),
                    key=lambda i: sign * points[i][col], default=None)
        if index is not None and (col != 2 or sign * points[index][col] > 0):
            highlights[name] = index
    # Ensure at least one scan near the peak spread survives thinning.
    if len(scans) > MAX_SCANS:
        widest = max(scans, key=lambda item: max(item[1]) - min(item[1]))
        scans = evenly_spaced(scans, MAX_SCANS - 1)
        if widest not in scans:
            scans.append(widest)
            scans.sort()
    # Every visible cell scan should be reachable using the playback controls.
    keep = set(highlights.values()) | {i for i, _ in scans}
    keep.update(evenly_spaced(range(len(points)), MAX_POINTS - len(keep)))
    indices = sorted(keep) if len(points) > MAX_POINTS else list(range(len(points)))
    # Do not draw a line across missing measurements hidden by thinning.
    breaks = {}
    if len(indices) < len(points):
        for j, (a, b) in enumerate(zip(indices, indices[1:]), 1):
            missing = {col for p in points[a+1:b] for col in (1, 2, 4, 5, 6)
                       if p[col] is None}
            for col in missing:
                breaks.setdefault(str(col), []).append(j)
    scans = [[elapsed[i], vs] for i, vs in scans]
    return {"start": start.strftime("%H:%M:%S"), "km": round(km, 2),
            "out": round(used, 3) if power_secs else None,
            "in": round(gained, 3) if power_secs else None,
            "partial": min(speed_secs, power_secs) < elapsed[-1],
            "count": len(points), "breaks": breaks,
            "points": [points[i] for i in indices], "scans": scans,
            "marks": {key: indices.index(i) for key, i in highlights.items()}}


@lru_cache(maxsize=2)
def _read(path, stamp):
    # Keep the last two requested days in memory. A write changes the cache key.
    results = deque(maxlen=MAX_TRIPS)
    for block in roadlab.read_blocks(path, measurements_only=True):
        begin = 0
        for end in range(1, len(block)+1):
            if end < len(block) and (
                    block[end]["_t"] - block[end-1]["_t"]).total_seconds() <= MAX_STEP:
                continue
            for kind, segment in predict.sessions(block[begin:end]):
                if kind == "drive":
                    item = summarize(segment)
                    if item:
                        results.append(item)
            begin = end
    return list(reversed(results))


def trips(folder, day):
    if day not in days(folder):
        raise ValueError("unknown recording day")
    path = Path(folder) / ("drive_" + day + ".csv")
    with LOCK:
        stat = path.stat()
        return _read(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
