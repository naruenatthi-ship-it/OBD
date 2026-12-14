"""One round of readings: built-in signals, user signals, arrays and the
12 V battery voltage."""

import csv
import datetime
import os
import time
from dataclasses import dataclass, field

from . import pids
from .elm327 import ElmError, NegativeResponse, NoData


def no_nul(lines):
    """Lines of a CSV file without NUL bytes. When the car cuts the Pi's
    power mid-write, the file system can leave a run of zero bytes in a
    recording, and the csv module then refuses the whole file."""
    for line in lines:
        yield line.replace("\0", "") if "\0" in line else line


def recorded_rows(lines):
    """Only complete rows: a power cut can truncate or join two records."""
    for row in csv.DictReader(no_nul(lines)):
        if None not in row and None not in row.values():
            yield row


def read_signals(elm, signals, capacity):
    """Read each DID once and decode every signal that uses it.
    Returns {key: (raw_bytes_or_None, value_or_None, error_or_None)}."""
    cache = {}
    results = {}
    for sig in signals:
        ident = (sig.header, sig.did)
        if ident not in cache:
            try:
                cache[ident] = (elm.read_did(sig.header, sig.did), None)
            except NegativeResponse as e:
                cache[ident] = (None, str(e))
            except NoData as e:
                cache[ident] = (None, "ไม่ตอบ (%s)" % e)
        raw, err = cache[ident]
        value = None
        if raw is not None:
            try:
                value = sig.value(raw, capacity)
            except (ArithmeticError, IndexError) as e:
                err = "คำนวณสูตรไม่ได้ (%s)" % e
            if value is None and err is None and sig.decode is not None:
                err = "ข้อมูลสั้นเกินไป (%d ไบต์)" % len(raw)
        results[sig.key] = (raw, value, err)
    return results


class GroupCache:
    """Grouped signals (one DID per cell: 120+ requests) are read at most
    every `period` seconds in continuous modes; rounds in between reuse the
    last values so pack-level values keep updating quickly."""

    def __init__(self, period=30.0, clock=time.monotonic):
        self.period, self.clock = period, clock
        self.last = None
        self.results = {}

    def read(self, elm, signals, capacity):
        if self.last is None or self.clock() - self.last >= self.period:
            self.results = read_signals(elm, signals, capacity)
            self.last = self.clock()
        return self.results


def array_summary(key, values):
    """min/max/delta of an array, with 1-based positions."""
    if not values:
        return {}
    lo = min(range(len(values)), key=values.__getitem__)
    hi = max(range(len(values)), key=values.__getitem__)
    out = {
        key + "_min": values[lo], key + "_min_no": lo + 1,
        key + "_max": values[hi], key + "_max_no": hi + 1,
    }
    if key == "cells":
        out["cells_delta_mv"] = (values[hi] - values[lo]) * 1000
    else:
        out[key + "_delta"] = values[hi] - values[lo]
    return out


@dataclass
class Snapshot:
    time: float
    values: dict
    arrays: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


def apply_groups(values, errors, raw, groups):
    """Turn grouped signals (cells, temperature sensors) into arrays: the
    members leave `values`, the array and its min/max/delta take their
    place, and pack-level max/min are filled in when no direct signal
    gave them."""
    arrays = {}
    for g in groups:
        arr = g.collect(values)
        if not arr and g.members:
            errors[g.key] = "อ่านข้อมูลไม่ครบชุด"
        for k in g.members:
            values.pop(k, None)
            errors.pop(k, None)
            raw.pop(k, None)
        if not arr:
            continue
        arrays[g.key] = arr
        values.update(array_summary(g.key, arr))
        prefix = {"cells": "cell_v", "temps": "batt_temp"}.get(g.key)
        if prefix:
            for bound in ("min", "max"):
                key = prefix + "_" + bound
                if values.get(key) is None:
                    values[key] = values[g.key + "_" + bound]
    return arrays


def take(elm, signals, arrays=(), capacity=pids.DEFAULT_CAPACITY_KWH,
         read_12v=True, slow=None):
    """`arrays` holds ArraySignal (one DID, many values) and GroupArray
    (many signals gathered into one array) objects. With `slow` (a
    GroupCache) the group members are read only when it is due."""
    groups = [a for a in arrays if hasattr(a, "members")]
    did_arrays = [a for a in arrays if not hasattr(a, "members")]
    if slow is not None and groups:
        members = {k for g in groups for k in g.members}
        results = read_signals(elm, [s for s in signals
                                     if s.key not in members], capacity)
        results.update(slow.read(elm, [s for s in signals
                                       if s.key in members], capacity))
    else:
        results = read_signals(elm, signals, capacity)
    values = {k: v for k, (_, v, _) in results.items()}
    errors = {k: e for k, (_, _, e) in results.items() if e}
    raw = {k: r for k, (r, _, _) in results.items() if r is not None}
    arr_values = apply_groups(values, errors, raw, groups)
    values.update(pids.derived(values))
    if read_12v:
        try:
            values["aux_12v"] = elm.battery_voltage()
        except ElmError as e:
            errors["aux_12v"] = str(e)
    for arr in did_arrays:
        try:
            data = elm.read_did(arr.header, arr.did)
        except (NoData, NegativeResponse) as e:
            errors[arr.key] = str(e)
            continue
        arr_values[arr.key] = arr.decode(data)
        values.update(array_summary(arr.key, arr_values[arr.key]))
    return Snapshot(time.time(), values, arr_values, errors, raw)


class CsvLog:
    """Append snapshots to a CSV file. A value that the file has no column
    for yet (a newer program version, or cells read for the first time)
    adds the column by rewriting the file once."""

    def __init__(self, path, label=""):
        self.path = os.fspath(path)
        self.label = label
        self.file = None
        self.writer = None
        self.start = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.file:
            self.file.close()
        return False

    def write(self, snap):
        if self.start is None:
            self.start = snap.time
        row = {"time": datetime.datetime.fromtimestamp(snap.time)
               .isoformat(timespec="seconds"),
               "elapsed_s": round(snap.time - self.start, 1),
               "label": self.label}
        row.update({k: v for k, v in snap.values.items() if v is not None})
        for key, values in snap.arrays.items():
            for i, value in enumerate(values, 1):
                row["%s_%d" % (key, i)] = round(value, 4)
        if self.writer is None:
            self._open(list(row))
        missing = [k for k in row if k not in self.writer.fieldnames]
        if missing:
            self._add_columns(missing)
        self.writer.writerow(row)
        self.file.flush()

    def _add_columns(self, missing):
        """Rewrite the file with the new columns, into a temporary file
        that then replaces it: a power cut mid-rewrite keeps the old file.
        A row longer than the header (the end of a row cut by a power cut,
        joined to the next one) loses its extra fields, not the rest of
        the file: on 13 Nov that one row stopped the rewrite and four
        hours of a 4 MB recording were gone."""
        fields = list(self.writer.fieldnames) + missing
        self.file.close()
        self.writer = None  # allow a retry after a failed rewrite
        tmp = self.path + ".tmp"
        with open(self.path, newline="", encoding="utf-8",
                  errors="replace") as source, \
                open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fields, restval="", extrasaction="ignore")
            w.writeheader()
            for row in csv.DictReader(no_nul(source)):
                extra = row.pop(None, None)
                if None in row.values():
                    continue
                if extra and not extra[0].startswith(row.get("time", "")[:10] + "T"):
                    # Recover a complete first record only if the next
                    # timestamp begins exactly at the first extra column.
                    continue
                w.writerow(row)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.file = open(self.path, "a", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(self.file, fields, restval="",
                                     extrasaction="ignore")

    def _open(self, fields):
        header = None
        try:
            with open(self.path, newline="", encoding="utf-8",
                      errors="replace") as f:
                header = next(csv.reader(no_nul(f)), None)
        except OSError:
            pass
        # Never concatenate this boot's first row onto an unfinished row.
        if header:
            with open(self.path, "rb") as source:
                source.seek(-1, os.SEEK_END)
                needs_newline = source.read(1) not in (b"\n", b"\r")
        self.file = open(self.path, "a", newline="", encoding="utf-8")
        if header and needs_newline:
            self.file.write("\n")
        self.writer = csv.DictWriter(self.file, header or fields,
                                     restval="", extrasaction="ignore")
        if not header:
            self.writer.writeheader()
