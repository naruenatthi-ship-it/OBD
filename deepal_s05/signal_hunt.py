"""Screen recorded signals for SOH and thermal hypotheses. No car I/O."""

from bisect import bisect_right
from collections import defaultdict
from statistics import median

from . import analysis, soh

FOCUS = (("700", "F1FB"), ("7A1", "F238"), ("7A1", "F23B"))
RATED = soh.nominal_ah(56.1)


def summarize(rows):
    times = [r["_t"].timestamp() for r in rows]
    raw = defaultdict(list)
    for t, r in zip(times, rows):
        for key, data in r["raw"].items():
            raw["_".join(key)].append((t, r, data))
        if r["f264"] is not None:
            raw["7A1_F264"].append((t, r, r["f264"].to_bytes(2, "big")))
    samples = {}
    for key, points in raw.items():
        # Sample evenly across a session; preserve the first and last.
        keep = min(32, len(points))
        out = []
        for i in range(keep):
            t, r, data = points[round(i * (len(points)-1) / max(1, keep-1))]
            j = bisect_right(times, t - 60) - 1
            lag = rows[j]["motor_temp"] if j >= 0 and t-times[j] <= 80 else None
            out.append([round(t-times[0]), r["soc"], r["motor_temp"], lag,
                        r["batt_temp_max"], list(data[:4])])
        samples[key] = out
    return samples


def health(groups, estimates):
    rated, evidence = [], []
    for key, points in groups.items():
        if not key.startswith("7A1_"):
            continue
        spans = set()
        for trip, p in points:
            data = p[5]
            for offset in range(len(data)):
                for width in range(1, min(3, len(data) - offset)+1):
                    spans.add((offset, width))
        for offset, width in spans:
            values = [(trip, p[1], int.from_bytes(bytes(p[5][offset:offset+width]), "big"))
                      for trip, p in points if len(p[5]) >= offset+width]
            if len(values) < 5:
                continue
            nums = [x[2] for x in values]
            soc = [x[1] for x in values]
            label = key.replace("_", " ") + " " + "ABCD"[offset:offset+width]
            if min(nums) == max(nums):
                if (key in ("7A1_F238", "7A1_F23B") and offset == 0 and width == 1):
                    rated.append("%s คงที่ %d จาก %d จุด ยังแยกค่าพิกัดกับสุขภาพไม่ได้" %
                                 (label, nums[0], len(nums)))
                continue
            if max(soc) - min(soc) < 15:
                continue
            fit = analysis.linear_fit(soc, nums)
            if fit and fit[2] > .5:
                continue
            for scale in (1, 10, 100, 1000, 10000):
                for unit, factor in (("%", 1), ("Ah", 100 / RATED)):
                    if not 55 <= min(nums)*factor/scale <= max(nums)*factor/scale <= 105:
                        continue
                    if (max(nums)-min(nums))*factor/scale > 6:
                        continue
                    by_trip = defaultdict(list)
                    for i, _, x in values:
                        by_trip[i].append(x*factor/scale)
                    if len(by_trip) < 3 or any(max(g)-min(g) > 1 for g in by_trip.values()):
                        continue
                    errors = [abs(median(g) - estimates[i]) for i, g in by_trip.items()
                              if i in estimates]
                    if len(errors) >= 2 and median(errors) <= 6 and errors[-1] <= 6:
                        evidence.append((round(median(errors), 2), key, "%s ÷ %d (%s) "
                                         "ต่างจากค่าประเมิน %.1f จุดเปอร์เซ็นต์ ใน %d ช่วง" %
                                         (label, scale, unit, median(errors), len(errors)),
                                         offset, width, scale, unit, len(errors)))
    return sorted(evidence)[:4], sorted(rated)


def cooling(groups, cold):
    results, fans = [], []
    for key, points in groups.items():
        if len(points) < 6:
            continue
        for offset in range(4):
            samples = [(i, p, p[5][offset]) for i, p in points if len(p[5]) > offset]
            if len(samples) < 6 or len({i for i, _, _ in samples}) < 2:
                continue
            label = key.replace("_", " ") + " " + "ABCD"[offset]
            values = [v for _, _, v in samples]
            if len(set(values)) == 2 and min(values) == 0:
                for index, source in ((2, "มอเตอร์"), (4, "แบต")):
                    on = [p[index] for _, p, v in samples if v and p[index] is not None]
                    off = [p[index] for _, p, v in samples if not v and p[index] is not None]
                    switches = sum(a[0] == b[0] and a[2] != b[2]
                                   for a, b in zip(samples, samples[1:]))
                    if min(len(on), len(off)) >= 5 and switches >= 3 and median(on)-median(off) >= 5:
                        fans.append((key, "%s สลับ %d ครั้ง สถานะเปิดสัมพันธ์กับ%sที่ร้อนขึ้น" %
                                     (label, switches, source)))
                        break
                continue
            if max(values) - min(values) < 4 or len(set(values)) < 4:
                continue
            fits = []
            for index, source in ((2, "มอเตอร์"), (3, "มอเตอร์ก่อนหน้า 60 วินาที"), (4, "แบต")):
                pairs = [(p[index], v) for _, p, v in samples if p[index] is not None]
                if len(pairs) < 6:
                    continue
                fit = analysis.linear_fit(*zip(*pairs))
                if fit and fit[1] > 0 and fit[2] >= .55:
                    fits.append((fit[2], source))
            if not fits:
                continue
            r2, source = max(fits)
            starts = [v - p[4] for i, p, v in samples if i in cold and p[0] <= 90 and p[4] is not None]
            shift = min((40, 50, 0), key=lambda s: abs(median(starts)-s)) if starts else 40
            if min(values)-shift < -10 or max(values)-shift > 105:
                continue
            if starts and abs(median(starts) - shift) > 10:
                continue
            results.append((r2, key, "%s − %d ได้ %d–%d °C · เทียบ%s R² %.2f · %d จุด" %
                            (label, shift, min(values)-shift, max(values)-shift,
                             source, r2, len(values)),
                            {(i, p[0] // 60): v-shift for i, p, v in samples}, offset, shift, min(values)-shift,
                            max(values)-shift, len(values), source))
    results.sort(key=lambda x: -x[0])
    pairs = []
    for i, a in enumerate(results[:8]):
        for b in results[:i]:
            common = sorted(a[3].keys() & b[3].keys())
            if len(common) < 6 or len({k[0] for k in common}) < 2:
                continue
            x, y = [[r[3][k] for k in common] for r in (a, b)]
            fit = analysis.linear_fit(x, y)
            diff = median(abs(u-v) for u, v in zip(x, y))
            if fit and fit[1] > 0 and fit[2] >= .7 and 1 <= diff <= 12:
                pairs.append("%s กับ %s ต่างกันราว %g °C ยังระบุทางเข้าออกไม่ได้" %
                             (a[2].split(" −")[0], b[2].split(" −")[0], diff))
    return results[:5], fans[:3], pairs[:3]


def report(trips):
    groups, cold, estimates = defaultdict(list), set(), {}
    for i, t in enumerate(trips):
        if i and t["start_s"]-trips[i-1]["end_s"] >= 14400:
            cold.add(i)
        for key, points in t["hunt"].items():
            groups[key].extend((i, p) for p in points)
        ah = [p["capacity"]["ah"] for p in t["parts"] if "capacity" in p and p["type"] == "drive"]
        if ah:
            estimates[i] = median(ah) * 100 / RATED
    candidates, constant = health(groups, estimates)
    energy = groups.get("7A1_F264", [])
    if len(energy) >= 6:
        fit = analysis.linear_fit([p[1] for _, p in energy],
                                  [100 - p[5][0] / 68 for _, p in energy])
        if fit and fit[2] >= .6:
            constant.append("7A1 F264 สูตร 100 − A/68 เปลี่ยนตาม SOC (R² %.2f) "
                            "จึงตัดออกจากตัวเลือก SOH" % fit[2])
    thermal, fan, pairs = cooling(groups, cold)
    # Structured evidence for the optional private progress report. Counts
    # refer to sampled points (up to 32 per recording), not all ECU reads.
    targets = {}
    for header, did in FOCUS + (("7A1", "F264"),):
        name = header + "_" + did
        pts = groups.get(name, [])
        if not pts:
            continue
        values = [p[5][0] for _, p in pts]
        targets[name] = {"points": len(pts), "sessions": len({i for i, _ in pts}),
                         "soc_span": max(p[1] for _, p in pts) - min(p[1] for _, p in pts),
                         "first_byte_changes": len(set(values)) > 1}
        if name == "700_F1FB":
            targets[name].update(min_c=min(values)-40, max_c=max(values)-40)
    # Counts only. Do not put individual readings or session identifiers in the report.
    sampled = {name: [len(pts), len({i for i, _ in pts}), trips[pts[-1][0]].get("time", "")[:10]]
               for name, pts in groups.items() if pts}
    return {"samples": sampled,
            "evidence": {"targets": targets,
                         "soh": [[e[1], e[0], *e[3:]] for e in candidates],
                         "thermal": [[e[1], round(e[0], 3), *e[4:]] for e in thermal],
                         "fan": [e[0] for e in fan]},
            "soh": [e[2] for e in candidates], "fixed": constant,
            "estimate": round(median(list(estimates.values())[-8:]), 1) if estimates else None,
            "cooling": [r[2] for r in thermal], "pairs": pairs, "fan": [r[1] for r in fan],
            "focus": ["_".join(k) for k in FOCUS] + [e[1] for e in candidates + thermal]
                     + [e[0] for e in fan]}
