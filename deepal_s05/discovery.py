"""Learn from normal S05 watch rounds. No adapter access in this module.

Keep a small rolling sample per DID across power cuts. Compare a formula
or a bit picked on earlier data against later, unseen samples. A match is
a lead for investigation, never a new PID, alert or control input.
"""

import collections
import csv
import datetime
import glob
import itertools
import json
import math
import os
import re
import sqlite3

from . import pids, reverse, snapshot

# Minimum useful range in the training set, and absolute validation error.
REFERENCES = {
    "soc": ("SOC", "%", 5, 0.6),
    "pack_voltage": ("แรงดันแพ็ก", "V", 8, 1.0),
    "pack_current": ("กระแสแพ็ก", "A", 30, 4.0),
    "batt_temp_max": ("อุณหภูมิแบต", "°C", 4, 1.0),
    "motor_temp": ("อุณหภูมิมอเตอร์", "°C", 8, 1.5),
    "speed_kmh": ("ความเร็ว", "กม./ชม.", 30, 4.0),
    "aux_12v": ("แรงดันแบตเล็ก", "V", 0.5, 0.15),
}
MAX_SAMPLES = 64
SAVE_ROUNDS = 10
MAX_BYTES = 32


def reference_values(values):
    refs = {}
    for key in REFERENCES:
        try:
            value = float(values.get(key))
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and abs(value) < 10000:
            refs[key] = value
    return refs


def recent_rows(path):
    """Read only a bounded tail of a completed daily file on first use."""
    with open(path, "rb") as f:
        header = f.readline(65536)
        if not header.endswith(b"\n"):
            return
        start = max(len(header), os.fstat(f.fileno()).st_size - 256 * 1024)
        if start > len(header):
            f.seek(start)
            f.readline(256 * 1024)  # discard the partial first row
        lines = (header + f.read(256 * 1024)).decode("utf-8", "replace")
        for row in csv.DictReader(snapshot.no_nul(lines.splitlines())):
            if None not in row and row.get("time"):
                yield row


def numeric_match(train, test):
    """Fit on one block only. Never refit the offset on the test block."""
    best = None
    for key, (label, unit, span, tolerance) in REFERENCES.items():
        earlier = [r for r in train if key in r]
        later = [r for r in test if key in r]
        if len(earlier) < 12 or len(later) < 8:
            continue
        x = [r[key] for r in earlier]
        y = [r[key] for r in later]
        if len(set(x)) < 5 or max(x) - min(x) < span or \
                max(y) - min(y) < span / 2:
            continue
        fits = reverse.correlate(earlier, key, ["raw"], min_r=0.97, top=1)
        if not fits:
            continue
        fit = fits[0]
        if not fit["nice"] or fit["rmse"] > tolerance or "?" in fit["formula"]:
            continue
        decoder = next(d for name, _, d in reverse.INTERPRETATIONS
                       if name == fit["name"])
        predicted = [decoder(r["raw"], fit["pos"]) * fit["scale"] +
                     fit["offset"] for r in later]
        error = math.sqrt(sum((a - b) ** 2 for a, b in zip(predicted, y))
                          / len(y))
        if error > tolerance or reverse.pearson(predicted, y) < 0.95:
            continue
        score = error / tolerance
        if best is None or score < best[0]:
            best = (score, "สัมพันธ์กับ%s · สูตร %s · คลาดเคลื่อน %.2f %s"
                    " ใน %d จุดทดสอบ" % (label, fit["formula"], error,
                                         unit, len(y)))
    return best


def bit_match(train, test):
    """Find a motion flag even when other bits in the byte keep changing.
    Ignore creeping speeds and require both states in both blocks."""
    def labelled(rows):
        return [(r["raw"], r["speed_kmh"] >= 10) for r in rows
                if "speed_kmh" in r and
                (r["speed_kmh"] <= 0.5 or r["speed_kmh"] >= 10)]

    first, second = labelled(train), labelled(test)
    for block in (first, second):
        moving = sum(flag for _, flag in block)
        if min(moving, len(block) - moving) < 4:
            return None
    # Require several actual transitions, not just one long parked block.
    states = [moving for _, moving in first + second]
    if sum(a != b for a, b in zip(states, states[1:])) < 3:
        return None
    for pos in range(len(first[0][0])):
        active = inactive = 255
        for raw, moving in first:
            aligned = raw[pos] if moving else raw[pos] ^ 255
            active &= aligned
            inactive &= aligned ^ 255
        mask = active | inactive
        for raw, moving in second:
            aligned = raw[pos] if moving else raw[pos] ^ 255
            mask &= ~(aligned ^ active)
        if mask:
            bit = (mask & -mask).bit_length() - 1
            value = (active >> bit) & 1
            return (0, "ไบต์ %d บิต %d เป็น %d ตอนรถเคลื่อนที่"
                    " และกลับค่าตอนหยุด · ตรง %d จุดทดสอบ" %
                    (pos + 1, bit, value, len(second)))
    return None


def switch_pattern(train, test):
    """Unlabelled switches: both states recur and hold for several reads.
    Never count the gap between drives as a switch transition."""
    def repeats(rows, pos, bit):
        for _, group in itertools.groupby(rows, key=lambda r: r["session"]):
            states = [(r["raw"][pos] >> bit) & 1 for r in group]
            runs = [len(list(run)) for _, run in itertools.groupby(states)]
            if len(runs) >= 3 and min(runs[1:-1]) >= 3 and \
                    min(states.count(0), states.count(1)) >= 4:
                return True
        return False

    for pos in range(len(train[0]["raw"])):
        # Higher bits of a counter also alternate slowly. Require a small
        # recurring set of byte values before calling a pattern switch-like.
        values = {row["raw"][pos] for row in train + test}
        if not 2 <= len(values) <= 8:
            continue
        changed = 0
        for value in values:
            changed |= value ^ train[0]["raw"][pos]
        for bit in range(8):
            if changed & (1 << bit) and repeats(train, pos, bit) and \
                    repeats(test, pos, bit):
                return (2, "ไบต์ %d บิต %d สลับแล้วค้างซ้ำในข้อมูลทั้งสองชุด"
                        " · ยังไม่ทราบหน้าที่" % (pos + 1, bit))
    return None


def analyse(samples):
    """Prefer a separate wake cycle, else report a within-session match."""
    if len(samples) < 20:
        return None
    split = len(samples) * 3 // 5
    boundaries = [i for i in range(12, len(samples) - 7)
                  if samples[i][0] != samples[i - 1][0]]
    if boundaries:
        split = min(boundaries, key=lambda i: abs(i - split))
    rows = [dict(refs, raw=bytes.fromhex(raw), session=session)
            for session, raw, refs in samples]
    train, test = rows[:split], rows[split:]
    match = (numeric_match(train, test) or bit_match(train, test) or
             switch_pattern(train, test))
    if match:
        return (not bool(boundaries), *match)
    return None


def known_keys(vehicle):
    return {(s.header, "%04X" % s.did)
            for s in vehicle.signals + pids.WHEEL_SIGNALS}


def eligible_key(key, known, private):
    if len(key) != 2 or key in known:
        return False
    header, did = key
    # Skip telematics, functional addressing and identification DIDs.
    return (re.fullmatch("7[0-9A-F]{2}", header) is not None and
            header not in ("706", "7DF") and
            re.fullmatch("[0-9A-F]{4}", did) is not None and
            not 0xF180 <= int(did, 16) <= 0xF19F and
            int(did, 16) not in private)


class Discovery:
    def __init__(self, folder, vehicle, private):
        self.private = set(private)
        self.known = known_keys(vehicle)
        self.report_path = os.path.join(folder, ".vps_lab")
        self.report_stamp = None
        self.priority = set()
        self.db = sqlite3.connect(os.path.join(folder, ".discovery.db"),
                                  timeout=0.1)
        self.db.execute("CREATE TABLE IF NOT EXISTS history "
                        "(name TEXT PRIMARY KEY, data TEXT)")
        self.samples = {}
        self.findings = {}
        self.changed = set()
        self.pending = collections.OrderedDict()
        self.dirty = set()
        self.rounds = self.cursor = self.focus = 0
        for name, data in self.db.execute("SELECT name, data FROM history"):
            if name == "position":
                self.cursor, self.focus = json.loads(data)
                continue
            key = tuple(name.split("_"))
            if self.eligible(key):
                self.samples[key] = json.loads(data)
                self.schedule(key)
        if not self.samples:
            self.seed(folder)
        self.wake()

    def seed(self, folder):
        # Exclude today: the logger may still be appending or changing its
        # columns. Use each earlier day as a separate validation block.
        today = datetime.date.today().strftime("drive_%Y%m%d.csv")
        paths = sorted(path for path in glob.glob(os.path.join(
            folder, "drive_????????.csv")) if os.path.basename(path) < today)
        for path in paths[-3:]:
            self.session = os.path.basename(path)
            try:
                for row in recent_rows(path):
                    self.record(row, row)
            except (OSError, csv.Error):
                continue
        if self.samples:
            self.save()

    def eligible(self, key):
        return eligible_key(key, self.known, self.private)

    def refresh_priority(self):
        # This is only a ranking. The local survey and privacy filters
        # decide which keys, if any, may be read.
        try:
            stamp = os.stat(self.report_path).st_mtime_ns
            if self.report_stamp == stamp:
                return
            with open(self.report_path, encoding="utf-8") as f:
                keys = json.load(f)["priority"]
            self.priority = {tuple(k.split("_")) for k in keys if isinstance(k, str)}
            self.report_stamp = stamp
        except (KeyError, OSError, TypeError, ValueError):
            self.priority = set()

    def wake(self):
        self.session = os.urandom(6).hex()
        self.group = []
        self.group_reads = 0

    def select(self, lengths, watched, focus=True):
        """Reserve at most two of the eight normal slots. Revisit changing
        DIDs more often, but always keep one slot for the full rotation."""
        pool = sorted(k for k, n in lengths.items() if k not in watched
                      and 0 < n <= MAX_BYTES and self.eligible(k))
        if not pool:
            return []
        first = pool[self.cursor % len(pool)]
        self.cursor += 1
        if not focus:
            return [first]
        self.refresh_priority()
        # One full-rotation slot, one small group for ~10 minutes: a long
        # scan alone samples each key too rarely to see slow tyre changes.
        if not self.group or self.group_reads >= 64:
            changed = [k for k in pool if k in self.changed]
            priority = [k for k in pool if k in self.priority]
            choices = priority if priority and self.focus % 2 == 0 else changed
            if not choices:
                choices = [k for k in pool if k[0] in ("700", "780")] or pool
            anchor = choices[(self.focus // 2 if priority else self.focus) % len(choices)]
            self.focus += 1
            header, did = anchor
            neighbors = [(header, "%04X" % (int(did, 16) + delta))
                         for delta in (0, 1, 2, 3, -1, -2, -3)]
            self.group = [k for k in neighbors if k in pool][:4]
            self.group_reads = 0
        group = [k for k in self.group if k in pool]
        if not group:
            self.group = []
            return [first]
        # First get three close readings of the anchor to establish its pace.
        second = group[0] if self.group_reads < 3 else group[self.group_reads % len(group)]
        self.group_reads += 1
        return [first] if first == second else [first, second]

    def schedule(self, key):
        samples = self.samples[key]
        if any(raw != samples[0][1] for _, raw, _ in samples):
            self.changed.add(key)
            if len(samples) >= 20:
                self.pending[key] = None
        else:
            self.changed.discard(key)
            self.findings.pop(key, None)
            self.pending.pop(key, None)

    def record(self, values, extra):
        refs = reference_values(values)
        for name, raw in extra.items():
            if not raw or not name.startswith("did_"):
                continue
            key = tuple(name[4:].split("_"))
            if not self.eligible(key) or len(raw) > 2 * MAX_BYTES or \
                    not re.fullmatch(r"(?:[0-9A-F]{2})+", raw):
                continue
            samples = self.samples.setdefault(key, [])
            if samples and len(samples[-1][1]) != len(raw):
                samples.clear()
                self.findings.pop(key, None)
            # Keep room for the previous session even on long journeys.
            if len(samples) >= 32 and samples[-32][0] == self.session:
                del samples[-32]
            samples.append((self.session, raw, refs))
            del samples[:-MAX_SAMPLES]
            self.dirty.add(key)
            self.schedule(key)

    def observe(self, values, extra):
        self.record(values, extra)
        # One fit per round keeps work bounded on a Pi Zero.
        if self.pending:
            key, _ = self.pending.popitem(last=False)
            result = analyse(self.samples[key])
            if result:
                self.findings[key] = result
            else:
                self.findings.pop(key, None)
        self.rounds += 1
        if self.rounds % SAVE_ROUNDS == 0:
            self.save()

    def save(self):
        entries = [("_".join(k), json.dumps(self.samples[k]))
                   for k in self.dirty]
        entries.append(("position", json.dumps([self.cursor, self.focus])))
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO history VALUES (?, ?)",
                                entries)
        self.dirty.clear()

    def report(self):
        lines = []
        for key in sorted(self.findings, key=self.findings.get):
            same, _, text = self.findings[key]
            evidence = "เทียบคนละช่วง" if same else "เทียบข้ามวันหรือรอบเปิดรถ"
            lines.append("%s %s · %s · %s" % (*key, text, evidence))
        return {"seen": len(self.samples), "changing": len(self.changed),
                "matches": lines}
