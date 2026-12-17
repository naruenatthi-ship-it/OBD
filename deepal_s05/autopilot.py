"""Unattended mode for a Raspberry Pi that stays in the car.

The 12 V voltage measured by the adapter itself (ATRV, no CAN traffic)
decides what to do: above `wake_v` the DC-DC converter is running, so the
car is awake and the BMS is polled, logged and checked against the alert
rules; below it nothing is sent to the car and only the 12 V voltage is
logged now and then, so the Pi never keeps the car awake.

The one exception is charging: with the car off the DC-DC converter does
not run, the 12 V battery rests near 12.6 V and the car looks asleep while
the BMS is busy charging. For CHARGE_PROBE_WINDOW after the car was last
awake (or the Pi started), the pack current is asked once every
CHARGE_PROBE_EVERY; if it shows charging the round is logged like an awake
one until the charge ends. The first time the BMS does not answer, the
probing stops until the car is next awake.
"""

import datetime
import json
import os
import threading
import time
import traceback

from . import (alerts, analysis, cost, dashboard, identity, pids, snapshot,
               survey, tyres)
from .elm327 import ElmError, NegativeResponse, NoData

WATCH_FILE = "watch_live.csv"  # DIDs still being worked out (header,did)
CHARGE_PROBE_EVERY = 300.0     # seconds between "are you charging?" asks
CHARGE_PROBE_WINDOW = 3 * 3600  # only this long after the car was awake
# The car's own clock: 754 F1F4 = years since 2013, month, day, hour,
# minute, second (found 18 Nov 2026: it set itself right an hour before the
# Pi got network time). The Pi has no clock battery, so it is moved
# forward to the car's time when it is behind by more than CLOCK_SLACK_S.
CAR_CLOCK = ("754", 0xF1F4)
CAR_CLOCK_EVERY = 600.0
CLOCK_SLACK_S = 120.0
CLOCK_SCRIPT = "/opt/deepal-obd/pi/deepal-clock.sh"
WATCH_PER_ROUND = 8
BATCH_DIDS = 8                 # DIDs in one multi-DID request
BATCH_BYTES = 120              # data bytes in one multi-DID reply
WATCH_SAVE_EVERY = 10          # rounds between saves of the list position            # 32 DIDs: each one about every 4 rounds


def car_time(raw):
    """Seconds since the epoch from a 754 F1F4 reply, or None."""
    if len(raw) < 6:
        return None
    try:
        t = datetime.datetime(2013 + raw[0], raw[1], raw[2], raw[3], raw[4],
                              raw[5])
    except ValueError:
        return None
    if not 2024 <= t.year <= 2099:
        return None
    return t.timestamp()


def set_clock_forward(seconds):
    """Move the Pi's clock forward (root only: through the clock script)."""
    import subprocess
    try:
        subprocess.run(["sudo", "-n", CLOCK_SCRIPT, "forward",
                        str(int(seconds))], timeout=10, check=False,
                       capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


def survey_lengths(data_dir):
    """{(header, did): data length} from survey_results.csv."""
    from . import reverse
    try:
        return {k: len(v) for k, v in reverse.read_scan(
            os.path.join(data_dir, "survey_results.csv")).items()}
    except (OSError, ValueError, KeyError, AttributeError):
        return {}


def load_watch(data_dir, private=()):
    """(header, did) pairs to log raw in every drive file: a
    watch_live.csv in the data folder, else the one in examples/."""
    import csv
    path = os.path.join(data_dir, WATCH_FILE)
    if not os.path.exists(path):
        path = os.path.join(os.path.dirname(__file__), "..", "examples",
                            WATCH_FILE)
    keys = []
    try:
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(snapshot.no_nul(f)):
                header = (row.get("header") or "").strip().upper()
                did = (row.get("did") or "").strip().upper()
                try:
                    num = int(did, 16)
                except ValueError:
                    continue
                if header and num not in private and \
                        (header, did) not in keys:
                    keys.append((header, did))
    except OSError:
        return []
    return keys


class WatchReader:
    """Reads a few of the watch DIDs each round, in turn, so the BMS values
    keep their pace and every watch DID still comes round every ~30 s.
    Raw hex goes into columns did_<header>_<did> (the `obd rec` names);
    a DID the ECU refuses is skipped until the car wakes up again.

    The place in the list is kept in `pos_path`: the Pi restarts at every
    stop, and starting from the top each time a long list never got past
    its first ECUs."""

    def __init__(self, keys, per_round=WATCH_PER_ROUND, pos_path=None,
                 lengths=None, clock=time.time):
        self.keys, self.per_round = list(keys), per_round
        self.pos_path = pos_path
        self.pos = 0
        if pos_path:
            try:
                with open(pos_path, encoding="utf-8") as f:
                    self.pos = int(f.read().strip() or 0)
            except (OSError, ValueError):
                pass
        self.refused = set()
        self.rounds = 0
        # data lengths from the survey: with them several DIDs of one ECU
        # go in one request (22 DID DID ...), ~8 times faster over BLE;
        # an ECU that refuses a list is asked one DID at a time
        self.lengths = lengths or {}
        self.single = set()
        self.clock = clock
        self.lap_start = None
        self.lap_s = None      # how long the whole list took last time

    def wake(self):
        self.refused.clear()

    def _read_batch(self, elm, keys, out):
        """True when the ECU answered the list; False to read one by one."""
        header = keys[0][0]
        if len(keys) < 2 or header in self.single or \
                not hasattr(elm, "read_dids"):
            return False
        dids = [int(k[1], 16) for k in keys]
        try:
            got = elm.read_dids(header, dids,
                                [self.lengths[k] for k in keys])
        except (NegativeResponse, NoData, ValueError):
            self.single.add(header)
            return False
        for k, did in zip(keys, dids):
            out["did_%s_%s" % k] = got[did].hex().upper()
        return True

    def read_one(self, elm, key, out):
        try:
            out["did_%s_%s" % key] = elm.read_did(
                key[0], int(key[1], 16)).hex().upper()
        except NegativeResponse:
            self.refused.add(key)
        except NoData:
            pass

    def round(self, elm, per_round=None):
        per_round = per_round or self.per_round
        live = [k for k in self.keys if k not in self.refused]
        # every column from the first row: the day's file is rewritten
        # once for new columns, not once per DID
        out = {"did_%s_%s" % k: "" for k in live}
        if not live:
            return out
        todo = []
        for _ in range(min(per_round, len(live))):
            if self.pos % len(live) == 0:
                now = self.clock()
                if self.lap_start is not None:
                    self.lap_s = now - self.lap_start
                self.lap_start = now
            todo.append(live[self.pos % len(live)])
            self.pos += 1
        k = 0
        while k < len(todo):
            # a run of DIDs of one ECU with known lengths, <= 8 and short
            batch = [todo[k]]
            size = self.lengths.get(todo[k], 999)
            while k + len(batch) < len(todo) and len(batch) < BATCH_DIDS:
                nxt = todo[k + len(batch)]
                n = self.lengths.get(nxt)
                if nxt[0] != batch[0][0] or n is None or \
                        size + n > BATCH_BYTES:
                    break
                batch.append(nxt)
                size += n
            if not self._read_batch(elm, batch, out):
                for key in batch:
                    self.read_one(elm, key, out)
            k += len(batch)
        self.rounds += 1
        if self.pos_path and self.rounds % WATCH_SAVE_EVERY == 0:
            try:
                with open(self.pos_path, "w", encoding="utf-8") as f:
                    f.write(str(self.pos % max(len(self.keys), 1)))
            except OSError:
                pass
        return out


class State:
    """What the dashboard shows; json() is called from the HTTP thread."""

    def __init__(self, signals, arrays, info=None):
        labels = dict(dashboard.LABELS)
        labels.update({s.key: (s.label, s.unit) for s in signals
                       if s.status == pids.CUSTOM})
        labels.update({a.key: (a.label, a.unit) for a in arrays})
        self.lock = threading.Lock()
        self.data = {"time": None, "values": {}, "arrays": {}, "errors": {},
                     "alerts": [], "error": None, "status": "กำลังเริ่ม...",
                     "labels": labels, "files": True,
                     "custom": [s.key for s in signals
                                if s.status == pids.CUSTOM],
                     "info": info or {}}

    def update(self, **kw):
        with self.lock:
            self.data.update(kw)

    def json(self):
        with self.lock:
            return json.dumps(self.data, ensure_ascii=False)


def boot_time():
    """When the Pi started (seconds since the epoch), 0 if unknown."""
    try:
        with open("/proc/uptime") as f:
            return time.time() - float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def last_checkup_time(path):
    """Time of the newest row in checkup_history.csv, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            rows = f.read().splitlines()
    except OSError:
        return None
    for line in reversed(rows[1:]):
        try:
            return datetime.datetime.fromisoformat(line.split(",", 1)[0])
        except ValueError:
            continue
    return None


SURVEY_STILL_S = 120.0


class Autopilot:
    def __init__(self, open_elm, signals, arrays, data_dir,
                 capacity=pids.DEFAULT_CAPACITY_KWH, rules=None,
                 notifier=None, interval=5.0, wake_v=13.0,
                 asleep_poll=60.0, rest_log_every=300.0, retry=30.0,
                 checkup_days=7.0, run_checkup=None, shutdown_below=None,
                 shutdown_after=600.0, shutdown=None, clock=time.time,
                 info=None, vehicle=None, baselines=None, private=(),
                 watch=None, set_clock=set_clock_forward):
        self.open_elm = open_elm
        self.signals, self.arrays = signals, arrays
        self.data_dir = data_dir
        self.capacity = capacity
        self.rules = alerts.DEFAULT_RULES if rules is None else rules
        self.notifier = notifier
        self.interval, self.wake_v = interval, wake_v
        self.asleep_poll, self.rest_log_every = asleep_poll, rest_log_every
        self.retry = retry
        self.checkup_days = checkup_days
        self.run_checkup = run_checkup
        self.shutdown_below, self.shutdown_after = shutdown_below, \
            shutdown_after
        self.shutdown = shutdown
        self.clock = clock
        self.state = State(signals, arrays, info)
        self.dc = analysis.DcSession(
            capacity, cost.load_tariff(data_dir)["dc_price"])
        self.slow = snapshot.GroupCache()  # per-cell values every 30 s
        # watch=None: the default list; [] turns it off
        self.private = private
        self.watch_from_file = watch is None
        self.watch_mtime = self.watch_file_mtime()
        keys = load_watch(data_dir, private) if watch is None else watch
        self.watch = self.make_watch(keys)
        os.makedirs(data_dir, exist_ok=True)
        self.position_cursor = 0
        self.discovery = None
        if self.watch_from_file and getattr(vehicle, "key", None) == "deepal-s05":
            try:
                from .discovery import Discovery
                self.discovery = Discovery(data_dir, vehicle, private)
            except Exception:
                self.discovery_error()
        self.tyres = tyres.Monitor(data_dir, clock) if any(
            s.key == "motor_rpm" for s in signals) else None
        self.baselines = baselines or {}  # usual values, from checkups
        self.vehicle = vehicle  # BMS identification is read once when awake
        self.bms_read = vehicle is None
        self.elm = None
        self.awake_since = None
        self.low_since = None
        self.last_rest_log = None
        self.drive_log = None
        self.drive_log_day = None
        self.survey = survey.Survey(data_dir, private, clock)
        self.still_since = None
        self.charging = False       # charging with the car off
        self.awake_seen = clock()   # last awake round, or the Pi's start
        self.last_probe = None
        self.probe_off = False      # the BMS did not answer: wait for a wake
        self.last_values = {}
        self.set_clock = set_clock
        self.last_clock_check = None

    # -- helpers ---------------------------------------------------------
    def path(self, name):
        return os.path.join(self.data_dir, name)

    def disconnect(self):
        if self.elm is not None:
            try:
                self.elm.close()
            except OSError:
                pass
        self.elm = None

    def close_drive_log(self):
        if self.drive_log:
            self.drive_log.__exit__()
        self.drive_log = None
        self.drive_log_day = None

    def log_drive(self, snap):
        day = datetime.datetime.fromtimestamp(snap.time).strftime("%Y%m%d")
        if day != self.drive_log_day:
            self.close_drive_log()
            self.drive_log = snapshot.CsvLog(self.path("drive_%s.csv" % day),
                                             "drive")
            self.drive_log_day = day
        self.drive_log.write(snap)

    def checkup_due(self, now):
        if not self.run_checkup or not self.checkup_days:
            return False
        last = last_checkup_time(self.path("checkup_history.csv"))
        if last is None:
            return True
        age = datetime.datetime.fromtimestamp(now) - last
        return age.total_seconds() >= self.checkup_days * 86400

    # -- one round ---------------------------------------------------------
    def step(self):
        """Do one round of work; returns the seconds to wait before the
        next one."""
        now = self.clock()
        if self.elm is None:
            try:
                self.elm = self.open_elm()
                self.elm.initialize()
            except (ElmError, OSError, ValueError) as e:
                self.disconnect()
                self.state.update(status="เชื่อมต่อกล่อง OBD ไม่ได้ (%s)"
                                  " จะลองใหม่" % e)
                return self.retry
        try:
            v12 = self.elm.battery_voltage()
        except (ElmError, OSError) as e:
            self.disconnect()
            self.state.update(status="กล่อง OBD ไม่ตอบ (%s)" % e)
            return self.retry

        if v12 >= self.wake_v:
            self.probe_off = False
            return self.awake_round(now, v12)
        if not self.charging and self.charge_probe(now):
            self.charging = True
        if self.charging:
            wait = self.awake_round(now, v12)
            current = self.last_values.get("pack_current")
            if current is None or current > -1:
                self.charging = False   # done: the next round sleeps
            else:
                self.state.update(status="กำลังชาร์จ (รถไม่ได้เปิด) กำลังบันทึก")
            return wait
        return self.asleep_round(now, v12)

    def charge_probe(self, now):
        """With the car looking asleep: one pack current request, at most
        every CHARGE_PROBE_EVERY and only within CHARGE_PROBE_WINDOW of the
        car being awake. True when the pack is taking charge."""
        if self.probe_off or now - self.awake_seen > CHARGE_PROBE_WINDOW:
            return False
        if self.last_probe is not None and \
                now - self.last_probe < CHARGE_PROBE_EVERY:
            return False
        sig = next((s for s in self.signals if s.key == "pack_current"),
                   None)
        if sig is None:
            return False
        self.last_probe = now
        try:
            current = sig.value(self.elm.read_did(sig.header, sig.did),
                                self.capacity)
        except (ElmError, OSError):
            current = None
        if current is None:
            self.probe_off = True
            return False
        return current < -2  # charging is negative on the S05

    def watch_file_mtime(self):
        try:
            return os.path.getmtime(self.path(WATCH_FILE))
        except OSError:
            return None

    def reload_watch(self):
        """The switch test page swaps watch_live.csv while autopilot runs:
        pick up the new list without a restart."""
        if not self.watch_from_file:
            return
        mtime = self.watch_file_mtime()
        if mtime == self.watch_mtime:
            return
        self.watch_mtime = mtime
        self.watch = self.make_watch(load_watch(self.data_dir, self.private))

    def make_watch(self, keys):
        if not keys:
            return None
        return WatchReader(keys, pos_path=self.path(".watch_pos"),
                           lengths=survey_lengths(self.data_dir),
                           clock=self.clock)

    def discovery_error(self):
        # Neither a full card nor a damaged cache may stop the drive log.
        traceback.print_exc()
        self.discovery = None
        self.state.update(discovery={"error": "พักการวิเคราะห์อัตโนมัติ"
                                     "ชั่วคราว ยังบันทึกการขับตามปกติ"})

    def discovery_keys(self, pace, fresh=False):
        if not self.discovery or pace:
            return []
        # Preserve explicitly selected watch lists. Broad BMS lists from
        # 'watch all' exclude F264 because it has experimental decoders.
        custom = self.watch_mtime is not None
        if custom and (len(self.watch.keys) < WATCH_PER_ROUND or
                       not any(k[0] == "7A1" for k in self.watch.keys)):
            return []
        if self.survey.load() and (self.survey.state["paused"] or
                                   self.survey.state["pause_until_wake"]):
            return []
        try:
            # Pick up newly answered DIDs without waiting for a Pi restart.
            if self.watch.rounds and self.watch.rounds % 60 == 0:
                self.watch.lengths = survey_lengths(self.data_dir)
            excluded = set(self.watch.keys) | self.watch.refused
            # Use one existing slot after a fresh sweep for an index check.
            # Only use single-byte replies observed in this car's survey.
            position = None
            if fresh:
                from .bms_hunt import PROBES
                # With a broad custom list only revisit a key already in it.
                choices = [k for k in PROBES if (k in self.watch.keys) == custom
                           and k not in self.watch.refused and self.discovery.eligible(k)
                           and self.watch.lengths.get(k) == 1]
                if choices:
                    position = choices[self.position_cursor % len(choices)]
                    self.position_cursor += 1
            # Track the two-byte F264 value as raw evidence only. Both
            # existing decoders are experimental and disagree on its units.
            energy_key = ("7A1", "F264")
            if self.watch.rounds % 3 == 0 and energy_key not in excluded and \
                    0xF264 not in self.private:
                if position:
                    return [energy_key, position]
                if custom:
                    return [energy_key]
                return [energy_key] + self.discovery.select(
                    self.watch.lengths, excluded, focus=False)
            if custom:
                return [position] if position else []
            if position:
                return [position] + self.discovery.select(
                    self.watch.lengths, excluded | {position}, focus=False)
            # Share the second slot with thermal and capacity leads. Never
            # expand the local survey or displace the full rotation.
            if self.watch.rounds % 6 == 1:
                from .signal_hunt import FOCUS
                focus = [k for k in FOCUS if k not in excluded and
                         self.discovery.eligible(k) and 0 < self.watch.lengths.get(k, 0) <= 32]
                if focus:
                    chosen = focus[(self.watch.rounds // 6) % len(focus)]
                    return [chosen] + self.discovery.select(
                        self.watch.lengths, excluded | {chosen}, focus=False)
            return self.discovery.select(self.watch.lengths, excluded)
        except Exception:
            self.discovery_error()
            return []

    def learn(self, extra=None):
        """Flush pending samples on sleep or service shutdown."""
        if not self.discovery:
            return
        try:
            if extra is None:
                self.discovery.save()
            else:
                self.discovery.observe(self.last_values, extra)
                self.state.update(discovery=self.discovery.report())
        except Exception:
            self.discovery_error()

    def watch_pace(self, now):
        """Watch DIDs per round: many more while a switch test runs (a mark
        was made on the /mark page in the last FOCUS_S seconds)."""
        from . import marks
        if marks.finish_if_due(self.data_dir, now):
            return marks.FOCUS_PER_ROUND        # a timed test is running
        try:
            age = now - os.path.getmtime(self.path(marks.MARKS_FILE))
        except OSError:
            return None
        return marks.FOCUS_PER_ROUND if 0 <= age <= marks.FOCUS_S else None

    def check_clock(self, now):
        """Every CAR_CLOCK_EVERY: read the car's clock and move the Pi's
        forward to it when the Pi is behind (after a power cut with no
        network). Never moves it back."""
        if self.set_clock is None or (
                self.last_clock_check is not None and
                now - self.last_clock_check < CAR_CLOCK_EVERY):
            return
        self.last_clock_check = now
        try:
            t = car_time(self.elm.read_did(*CAR_CLOCK))
        except (ElmError, OSError):
            return
        if t is not None and t - now > CLOCK_SLACK_S:
            print("autopilot: นาฬิกา Pi ช้ากว่ารถ %.0f วินาที ตั้งตามรถ"
                  % (t - now), flush=True)
            self.set_clock(t)

    def awake_round(self, now, v12):
        self.low_since = None
        self.awake_seen = now
        self.check_clock(now)
        if self.awake_since is None:
            self.awake_since = now
            # `obd stop` paused the survey until the car is started again;
            # a Pi that lost power with the car has rebooted since then
            paused = self.survey.load() and \
                self.survey.state["pause_until_wake"]
            if paused and boot_time() > paused:
                self.survey.set(pause_until_wake=False)
            if self.watch is not None:
                self.watch.wake()
            if self.discovery:
                self.discovery.wake()
        last_sweep = self.slow.last
        try:
            snap = snapshot.take(self.elm, self.signals, self.arrays,
                                 self.capacity, slow=self.slow)
        except (ElmError, OSError) as e:
            self.disconnect()
            self.state.update(status="อ่านค่าไม่ได้ (%s)" % e)
            return self.retry
        values = snap.values
        previous = self.last_values
        self.last_values = values
        if values.get("soc") is None:
            self.state.update(time=snap.time, values=values, arrays={},
                              alerts=[], status="รถตื่นแต่ BMS ยังไม่ตอบ")
            return self.interval
        tyre = None
        if self.tyres is not None:
            try:
                tyre = self.tyres.round(self.elm, values)
            except (ElmError, OSError):
                pass  # the next round reads the wheels again
        logged = snap
        self.reload_watch()
        evidence = {}
        if self.discovery:
            from .road_events import event
            prior_time = getattr(self, "last_observation", snap.time)
            tag = event(previous, values, snap.time - prior_time)
            self.last_observation = snap.time
            evidence = {"lab_car": "deepal-s05", "lab_event": tag or "",
                        "cells_fresh": int(self.slow.last != last_sweep or
                                           self.slow.last is None),
                        "probe_id_1": "", "probe_raw_1": "",
                        "probe_id_2": "", "probe_raw_2": ""}
            # Retain only these battery measurements already returned in
            # the snapshot for offline comparison with published formulas.
            from .formula_research import REFERENCE
            for did, field in REFERENCE.items():
                raw = snap.raw.get(field)
                evidence["ref_" + did] = raw.hex() if raw and len(raw) <= 2 else ""
        if self.watch is not None:
            extra = {}
            lap = self.watch.lap_s
            try:
                pace = self.watch_pace(now)
                selected = self.discovery_keys(pace, fresh=bool(
                    evidence.get("cells_fresh") and snap.arrays.get("cells")))
                extra = self.watch.round(self.elm, pace or
                                         WATCH_PER_ROUND - len(selected))
                # Fixed slots avoid rewriting the day's CSV for every new DID.
                if self.discovery and not pace:
                    learned = dict(extra)
                    for slot, key in enumerate(selected, 1):
                        column = "did_%s_%s" % key
                        if not learned.get(column) and key not in self.watch.refused:
                            self.watch.read_one(self.elm, key, learned)
                        raw = learned.get(column)
                        if raw:
                            evidence["probe_id_%d" % slot] = "_".join(key)
                            evidence["probe_raw_%d" % slot] = raw
                    self.learn(learned)
            except (ElmError, OSError):
                pass  # the next round reconnects if it is gone
            if self.watch.lap_s != lap:
                # the switch test page times its steps on this
                try:
                    with open(self.path(".watch_lap"), "w") as f:
                        # seconds per DID: the test page scales it to the
                        # list it has just swapped in
                        f.write("%.3f" % (self.watch.lap_s /
                                          max(len(self.watch.keys), 1)))
                except OSError:
                    pass
            extra.update(evidence)
            if extra:
                # raw hex is for the file only, not the dashboard
                logged = snapshot.Snapshot(snap.time,
                                           dict(snap.values, **extra),
                                           snap.arrays, snap.errors)
        self.log_drive(logged)
        if not self.bms_read:
            self.bms_read = True
            try:
                _, bms = identity.bms_identity(self.elm, self.vehicle)
                with self.state.lock:
                    self.state.data["info"]["bms"] = bms
            except (ElmError, OSError):
                pass
        checked = dict(values)
        checked["delta_mv"] = values.get("cells_delta_mv",
                                         values.get("cell_delta_mv"))
        found = alerts.evaluate(alerts.add_baselines(checked, self.baselines),
                                self.rules)
        if self.notifier and found:
            self.notifier.notify(found)
        self.state.update(time=snap.time, values=values, arrays=snap.arrays,
                          errors=snap.errors, error=None,
                          dc=self.dc.update(snap.time, values), tyres=tyre,
                          status="รถตื่น กำลังบันทึก",
                          alerts=[{"level": a.level, "text": a.text()}
                                  for a in found])
        parked = abs(values.get("pack_current") or 0) < 5
        if parked and now - self.awake_since >= 60 and self.checkup_due(now):
            self.state.update(status="กำลังตรวจรถประจำสัปดาห์ (checkup)")
            self.disconnect()  # checkup opens its own connection
            try:
                self.run_checkup()
            finally:
                self.state.update(status="ตรวจรถเสร็จแล้ว")
                self.baselines = alerts.load_baselines(
                    self.path("checkup_history.csv"))
            return 1.0
        # the DID survey uses the time between rounds, only while parked:
        # the motor must be read and stopped (an unread motor is not "0")
        # for SURVEY_STILL_S, so a stop at a red light does not count;
        # charging counts at once
        rpm = values.get("motor_rpm")
        if rpm is None or abs(rpm) >= 50:
            self.still_since = None
        elif self.still_since is None:
            self.still_since = now
        charging = (values.get("pack_current") or 0) < -2
        parked = self.still_since is not None and (
            charging or now - self.still_since >= SURVEY_STILL_S)
        if parked and self.survey.active():
            try:
                self.survey.run(self.elm, self.interval - 1)
            except (ElmError, OSError) as e:  # the adapter, not one DID
                self.survey.flush()
                self.disconnect()
                self.state.update(status="สำรวจ DID สะดุด (%s)" % e)
                return self.retry
            self.state.update(status="รถตื่น กำลังบันทึก · " +
                              self.survey.status())
            return 0.5
        if self.survey.load():
            # say why the survey is waiting, so the page still shows it
            if self.survey.active():
                why = "รอ: อ่านรอบมอเตอร์ไม่ได้" if rpm is None else \
                    "รอ: กำลังขับ" if self.still_since is None else \
                    "รอจอดนิ่งครบ %d นาที" % (SURVEY_STILL_S // 60)
            else:
                why = ""
            self.state.update(status="รถตื่น กำลังบันทึก · " +
                              self.survey.status() +
                              (" · " + why if why else ""))
        return self.interval

    def run_predict(self):
        """After each drive or charge: early warnings that are new or got
        worse go out through the notifier (once, remembered on disk)."""
        from . import predict
        try:
            findings = predict.assess(self.data_dir)
            if self.notifier:
                predict.notify_changes(findings,
                                       self.path("predict_state.json"),
                                       self.notifier.send)
        except Exception:  # a broken file must not stop the logging
            traceback.print_exc()

    def asleep_round(self, now, v12):
        self.still_since = None
        if self.awake_since is not None:
            self.awake_since = None
            self.last_values = {}
            self.close_drive_log()
            self.survey.flush()
            self.learn()
            self.run_predict()
        # the car slept: a survey paused by `obd stop` goes on next start
        if self.survey.load() and self.survey.state["pause_until_wake"]:
            self.survey.set(pause_until_wake=False)
        if self.last_rest_log is None or \
                now - self.last_rest_log >= self.rest_log_every:
            month = datetime.datetime.fromtimestamp(now).strftime("%Y%m")
            with snapshot.CsvLog(self.path("aux12v_%s.csv" % month),
                                 "rest") as log:
                log.write(snapshot.Snapshot(now, {"aux_12v": v12}))
            self.last_rest_log = now
        status = "รถหลับ ไม่ส่งข้อความเข้ารถ · แบต 12V %.2f V" % v12
        if self.survey.load():
            status += " · " + self.survey.status()
        if self.shutdown_below is not None and v12 < self.shutdown_below:
            if self.low_since is None:
                self.low_since = now
            left = self.shutdown_after - (now - self.low_since)
            status += " (ต่ำกว่า %.1f V จะปิด Pi ใน %d วินาที)" % (
                self.shutdown_below, max(left, 0))
            if left <= 0 and self.shutdown:
                if self.notifier:
                    self.notifier.notify([alerts.Alert(
                        alerts.CRIT, "pi_shutdown", "แบต 12V", v12, "V",
                        "แบต 12V %.2f V ต่ำ ปิด Raspberry Pi เพื่อถนอมแบต"
                        % v12)])
                self.state.update(status="ปิดเครื่องเพราะแบต 12V ต่ำ")
                self.shutdown()
        else:
            self.low_since = None
        self.state.update(time=now, values={"aux_12v": v12}, arrays={},
                          alerts=[], errors={}, status=status)
        return self.asleep_poll

    def run(self, stop):
        while not stop.is_set():
            try:
                wait = self.step()
            except Exception:  # keep running unattended; show the problem
                self.disconnect()
                self.state.update(status="ผิดพลาด: %s" %
                                  traceback.format_exc(limit=1))
                traceback.print_exc()
                wait = self.retry
            stop.wait(wait)
        self.close_drive_log()
        self.learn()
        self.disconnect()
