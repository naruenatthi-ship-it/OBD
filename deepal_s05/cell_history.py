"""Experimental cell comparisons from fresh S05 voltage sweeps.

A sweep takes time. Use repeated, matched changes in load, not individual
voltage/current pairs. These are apparent resistances at the sampling rate
of the logger, not lab measurements or a per-cell capacity estimate.
"""

import datetime
from collections import Counter, defaultdict
from statistics import median

from . import analysis, pids, predict

COUNT = len(pids.CELL_DIDS)
METRICS = ("ir", "sag", "recovery")
MIN_STEP = 25  # A
REFERENCE_LOAD = 50  # A


def _valid(row):
    cells = row.get("cells")
    return (isinstance(row.get("_t"), datetime.datetime)
            and cells and len(cells) == COUNT
            and all(v is not None and 2 < v < 4 for v in cells)
            and row.get("soc") is not None and 15 <= row["soc"] <= 85
            and row.get("batt_temp_max") is not None
            and 5 <= row["batt_temp_max"] <= 55
            and row.get("pack_current") is not None
            and -3 <= row["pack_current"] <= 500)


def _matched(a, b, max_seconds):
    return (15 <= (b["_t"] - a["_t"]).total_seconds() <= max_seconds
            and abs(a["soc"] - b["soc"]) <= 2
            and abs(a["batt_temp_max"] - b["batt_temp_max"]) <= 2)


def _drop(a, b):
    return [(x - y) * 1000 for x, y in zip(a["cells"], b["cells"])]


def _resistance(steps, drops):
    # S05 discharge is positive, so a larger draw must reduce voltage.
    fit = analysis.linear_fit(steps, drops)
    if fit and fit[2] >= 0.8 and 0 < fit[1] < 5:
        return round(fit[1], 3)
    return None


def _medians(samples):
    if len(samples) < 3:
        return []
    return [round(median(column), 2) for column in zip(*samples)]


def summarize(rows):
    """One trip, in cell DID order. Ignore intervening non-sweep rows."""
    previous = rest = None
    steps, drops, sag, recovery = [], [], [], []
    deviations = []
    for row in rows:
        if row.get("cells") is None:
            continue
        if not _valid(row):
            previous = rest = None
            continue
        centre = median(row["cells"])
        deviations.append({i: v - centre for i, v in enumerate(row["cells"], 1)})
        if previous is None or not _matched(previous, row, 120):
            previous, rest = row, None
            continue
        current = row["pack_current"]
        delta = current - previous["pack_current"]
        if abs(delta) >= MIN_STEP:
            drop = _drop(previous, row)
            steps.append(delta)
            drops.append(drop)
            if delta > 0:
                sag.append([v * REFERENCE_LOAD / delta for v in drop])
                if previous["pack_current"] <= 10:
                    rest = previous
        if rest is not None and current <= 10:
            # Compare similar low currents either side of the same load.
            if (_matched(rest, row, 240)
                    and abs(current - rest["pack_current"]) <= 3):
                recovery.append(_drop(rest, row))
            rest = None
        previous = row

    rises = len(sag)
    if rises < 3:
        return {}
    ir = []
    if len(steps) - rises >= 3:
        ir = [_resistance(steps, column) for column in zip(*drops)]
    return {"n": len(steps), "ir": ir, "sag": _medians(sag),
            "recovery": _medians(recovery),
            "groups": predict.module_groups(deviations) or []}


def _aggregate(trips):
    """Equal weight per trip, so long journeys do not dominate."""
    count = sum(t["n"] for t in trips)
    result = [{"n": count} for _ in range(COUNT)]
    for metric in METRICS:
        arrays = [t[metric] for t in trips if t[metric]]
        for i, cell in enumerate(result):
            values = [a[i] for a in arrays if a[i] is not None]
            cell[metric] = round(median(values), 3) if values else None
    return result


def _watch(days):
    # Experimental thresholds relative to the same pack on each day.
    # Require the same pattern on three of the last five observed days.
    votes = defaultdict(Counter)
    for trips in days[-5:]:
        cells = _aggregate(trips)
        for metric in METRICS:
            values = [c[metric] for c in cells if c[metric] is not None]
            if len(values) < COUNT // 2:
                continue
            mid = median(values)
            margin = {"ir": max(0.05, mid * 0.45),
                      "sag": max(5, mid * 0.45), "recovery": 7}[metric]
            for i, cell in enumerate(cells, 1):
                if cell[metric] is not None and cell[metric] > mid + margin:
                    votes[i][metric] += 1
    return sorted(i for i, counts in votes.items() if max(counts.values()) >= 3)


def _rising(months):
    """Compare against peers to reduce changes common to the whole pack."""
    if len(months) < 3:
        return []
    relative = []
    for month in months[-3:]:
        cells = month["cells"]
        values = [c["ir"] for c in cells if c["ir"] is not None]
        if len(values) < COUNT // 2:
            return []
        mid = median(values)
        if mid <= 0:
            return []
        relative.append([c["ir"] / mid if c["ir"] is not None else None
                         for c in cells])
    return [i for i, (a, b, c) in enumerate(zip(*relative), 1)
            if None not in (a, b, c) and a < b < c and c >= 1.2 and c - a >= 0.25]


def _names(indices):
    return ", ".join("#%d" % i for i in indices[:8]) + (
        " และอีก %d เซลล์" % (len(indices) - 8) if len(indices) > 8 else "")


def report(summaries):
    """Chronological month history and repeatable outliers, 1-based IDs."""
    by_day, by_month = defaultdict(list), defaultdict(list)
    for date, trip in summaries:
        if trip:
            by_day[date].append(trip)
            by_month[date[:7]].append(trip)
    months = [{"month": key, "cells": _aggregate(by_month[key])}
              for key in sorted(by_month)]
    if not months:
        return {"months": [], "watch": [], "notes": [
            "รอข้อมูลครบ 120 เซลล์ ช่วงแบต 15–85% และมีการเพิ่มโหลดหลายครั้ง"]}
    days = [by_day[day] for day in sorted(by_day)]
    watch = _watch(days)
    notes = []
    if watch:
        notes.append("ควรติดตาม %s พบค่าต่างจากกลุ่มซ้ำอย่างน้อย 3 วัน"
                     " จาก %d วันล่าสุดที่มีข้อมูล" %
                     (_names(watch), min(5, len(days))))
    elif len(days) < 3:
        notes.append("มีข้อมูล %d วัน รออย่างน้อย 3 วันเพื่อดูความต่างที่เกิดซ้ำ"
                     % len(days))
    else:
        notes.append("ยังไม่พบเซลล์ที่ต่างจากกลุ่มซ้ำถึง 3 วัน")
    rising = _rising(months)
    if rising:
        notes.append("ค่าความต้านทานของ %s เมื่อเทียบกับกลุ่มสูงขึ้นต่อเนื่อง"
                     " ใน 3 เดือนที่มีข้อมูลล่าสุด" % _names(rising))
    groups = Counter()
    for trips in days[-5:]:
        groups.update({tuple(g) for t in trips for g in t["groups"]})
    for (first, last), n in groups.most_common():
        if n >= 3 and sum(first <= i <= last for i in watch) >= 2:
            notes.append("เซลล์ #%d–%d เปลี่ยนไปด้วยกัน %d วันและมีหลายเซลล์"
                         " ที่ควรติดตาม ตำแหน่งโมดูลจริงยังไม่ยืนยัน" %
                         (first, last, n))
    return {"months": months, "watch": watch, "notes": notes}
