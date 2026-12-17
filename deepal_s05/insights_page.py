"""Compact static cards shared by the VPS and the Pi."""

from html import escape

from .blackbox import TRACES

CSS = """
.lab-jump { display:flex; gap:6px; flex-wrap:wrap; margin-top:12px; }
.lab-jump a { color:var(--accent); border:1px solid currentColor; border-radius:20px;
  padding:9px 12px; font-size:.87rem; line-height:1.4; text-decoration:none; }
.lab-section, .lab-section details { scroll-margin-top:86px; }
.lab-section summary { min-height:40px; padding:8px 0; line-height:1.6; }
.lab-section .curve { width:100%; max-width:540px; display:block; color:var(--accent);
  background:var(--accent-soft); border-radius:12px; margin:5px auto; }
.lab-section .lab-line { flex-wrap:wrap; gap:4px; }
.lab-section .lab-line b { white-space:normal; }
.lab-section .lab-line small { width:100%; }
.lab-section .axis { display:flex; justify-content:space-between; font-size:.8rem;
  color:var(--muted); max-width:540px; margin:auto; }
.lab-section .foot { font-size:.88rem; color:var(--muted); }
"""


def num(n):
    return "–" if n is None else "%g" % round(n, 1)


def line(label, value, sub=""):
    return ('<div class="lab-line"><span>%s</span><b>%s</b><small>%s</small></div>'
            % (escape(label), escape(value), escape(sub)))


def details(title, body):
    return "<details><summary>%s</summary>%s</details>" % (escape(title), body)


def note(text):
    return '<p class="foot">%s</p>' % escape(text)


def paragraphs(lines):
    return "".join("<p>%s</p>" % escape(s) for s in lines)


def graph(points, name, dc=False):
    pts = [(x, y) for x, y in points if y is not None]
    if len(pts) < 2:
        return ""
    lo, hi = min(y for x, y in pts), max(y for x, y in pts)
    out = ['<svg class="curve" viewBox="0 0 320 80" role="img" aria-label="%s">' % escape(name)]
    if not dc:
        out.append('<path d="M160 2 V78" stroke="currentColor" stroke-dasharray="3 4"/>')
    previous = None
    for x, y in points:
        if y is None:
            previous = None
            continue
        px = 5 + 310 * ((x+2.5)/100 if dc else (x+60)/120)
        py = 40 if lo == hi else 72 - (y-lo)*64/(hi-lo)
        if previous and x-previous[0] <= (5 if dc else 20):
            out.append('<path d="M%.1f %.1f L%.1f %.1f" stroke="currentColor" stroke-width="2"/>'
                       % (previous[1], previous[2], px, py))
        out.append('<circle cx="%.1f" cy="%.1f" r="2.5" fill="currentColor"><title>%g · %g</title></circle>'
                   % (px, py, x, y))
        previous = (x, px, py)
    ticks = ("0%", "SOC", "100%") if dc else ("−60 วิ", "เหตุการณ์", "+60 วิ")
    return (line(name, num(lo) + " ถึง " + num(hi)) + "".join(out) +
            '</svg><div class="axis"><span>%s</span><span>%s</span><span>%s</span></div>' % ticks)


def clips_panel(events):
    if not events:
        return note("ยังไม่มีเหตุการณ์เข้าเกณฑ์ในช่วงที่บันทึกได้")
    body = note("เส้นประคือเวลาที่ตรวจพบ เหตุการณ์อาจเกิดจากการผ่อนคันเร่งหรือหยุดชาร์จเอง"
                " เวลา DTC คือเวลาที่สแกนพบ")
    groups = {}
    for e in events:
        groups.setdefault(e["time"], []).append(e)
    for group in groups.values():
        e = max(group, key=lambda item: len(item["series"]))
        reasons = " · ".join(x["reason"] for x in group)
        traces = "".join(graph([(r[0], r[i]) for r in e["series"]], key)
                         for i, key in enumerate(TRACES.values(), 1))
        if traces:
            traces = note("มีข้อมูลตั้งแต่ %g ถึง %+g วินาที" %
                          (e["series"][0][0], e["series"][-1][0])) + traces
        body += details(e["time"][:19].replace("T", " ") + " · " + reasons,
                        traces or note("ไม่มีข้อมูลต่อเนื่องพอวาดกราฟช่วงนี้"))
    return body


def charging(data):
    pts = data["curve"]
    body = note("กำลังเข้าแพ็กเมื่ออุณหภูมิแบตใกล้ค่าล่าสุด (±5 °C) · บันทึกชาร์จเร็ว %d ช่วง" % data["n"])
    if data["drops"]:
        body += paragraphs(["ชาร์จเร็วครั้งล่าสุด กำลังต่ำกว่าค่ากลางเกิน 30% ที่ SOC " +
                            ", ".join("%d–%d%%" % (x, x+5) for x in data["drops"]) +
                            " · กำลังของตู้อาจต่างกัน"])
    if not pts:
        return body + note("รอข้อมูลชาร์จขณะรถหยุดนิ่ง")
    fast = max(pts, key=lambda x: x["kw"])
    body += line("ช่วงเร็วสุดที่พบ", "%d–%d%% · %g kW" % (fast["soc"], fast["soc"]+5, fast["kw"]))
    body += graph([(p["soc"], p["kw"]) for p in pts], "กำลังชาร์จ (kW)", True)
    body += details("ดูตามช่วง SOC", "".join(
        line("%d–%d%%" % (p["soc"], p["soc"]+5), "%g kW" % p["kw"],
             "%g °C · %d ครั้ง" % (p["temp"], p["n"])) for p in pts))
    for target in ("80", "90", "100"):
        eta = data["eta"].get(target)
        body += line("ถึง " + target + "%", "ประมาณ %g นาที" % eta if eta else "–")
    return body + note("คำนวณจาก SOC ล่าสุดเมื่อมีข้อมูลครบถึงเป้าหมายที่สูงกว่าเท่านั้น")


def shortcuts(report):
    data = report.get("insights")
    if not data:
        return ""
    out = ""
    if data["drives"]:
        d = data["drives"][-1]
        out += line("ทริปล่าสุดที่บันทึก", "%.1f กม." % d["km"],
                    "%s · สุทธิ %.2f kWh · ชาร์จกลับ %.2f kWh" %
                    (d["start"][:16].replace("T", " "), d["kwh"], d["regen_kwh"]))
    labels = {2: "เหตุการณ์", 3: "ระยะทาง", 4: "ชาร์จ DC", 5: "จอด", 6: "มอเตอร์",
              7: "บาลานซ์", 8: "สูตร", 10: "เซลล์", 12: "ลมยาง", 14: "รหัส BMS"}
    return out + '<div class="lab-jump">' + "".join(
        '<a href="#lab-%d">%s</a>' % (i, name) for i, name in labels.items()) + '</div>'


def sections(report):
    data = report.get("insights")
    if not data:
        return []
    hunt, research = report["hunt"], report["research"]
    health = line("SOH จาก BMS โดยตรง", "ยังไม่ยืนยัน")
    if hunt["estimate"] is not None:
        health += line("ประเมินจากการขับ", "%g%%" % hunt["estimate"],
                       "เทียบพิกัดประมาณ 146 Ah · ตัวเทียบยังไม่ยืนยัน")
    health += paragraphs(hunt["fixed"] + hunt["soh"])
    health += note("คัดรหัสที่เปลี่ยนช้าและเทียบกับความจุจากกระแสสะสม แยกออกจาก SOC")
    thermal = paragraphs(hunt["cooling"] + hunt["pairs"] + hunt["fan"])
    thermal += note("กำลังตรวจ 700 F1FB และรหัสอื่นกับอุณหภูมิแบตและมอเตอร์"
                    " ยังไม่ยืนยันน้ำเข้า–ออก ปั๊ม หรือพัดลม")
    now = data["now"]
    ranges = note("SOC %g%% · แบต %s °C · ใช้ความจุ %g kWh %s · เผื่อแบตไว้ 5%%" %
                  (now["soc"], num(now["batt_temp_max"]), data["capacity"],
                   "จากการขับ จำกัดไว้ที่ค่าพิกัด" if data["samples"] else "ตามพิกัด"))
    for r in data["ranges"]:
        ranges += line("%d กม./ชม." % r["speed"],
                       "≈ %d กม." % r["km"] if "km" in r else "รอข้อมูล",
                       ("%g kWh/100 กม. · " % r["use"] if "use" in r else "") +
                       "%d ช่วง · %d วินาที" % (r["n"], r["seconds"]))
    ranges += note("ใช้ความเร็วคงที่ใกล้เคียง อุณหภูมิแบต ±5 °C อย่างน้อย 2 ช่วง รวม 120 วินาที")
    park = ""
    for p in reversed(data["park"]):
        park += line(p["end"][:16].replace("T", " "), "%g ชม. · SOC %+g%%" % (p["hours"], -p["loss"]),
                     ("ควรติดตาม · " if p["watch"] else "") +
                     ("≈ %g kWh" % p["kwh"] if p["kwh"] is not None else "SOC เพิ่ม") +
                     (" · 12V %g → %g V" % tuple(p["v"]) if "v" in p else " · ไม่มีค่าไฟพัก"))
    park += note("เทียบก่อนและหลังช่องว่างอย่างน้อย 1 ชั่วโมงเมื่อรถหยุดและเลขไมล์เท่ากัน"
                 " อาจมีไฟตัด การชาร์จ หรือการปรับ SOC ระหว่างนั้น")
    motor = ""
    for m in reversed(data["motor"]):
        motor += line(m["month"] + (" · ควรติดตาม" if m["watch"] else ""),
                      "%g%% · ส่วนต่าง %g kW" % (m["ratio"], m["loss"]),
                      "ที่ราว %d กม./ชม. · %d kW · สูงสุด มอเตอร์ %s / อินเวอร์เตอร์ %s °C · %d จุด" %
                      (m["v"], m["kw"], num(m["motor"]), num(m["inv"]), m["n"]))
    motor += note("เทียบกำลังกลจากรอบและแรงบิดกับไฟออกจากแพ็ก รวมโหลดอื่น"
                  " แรงบิดและอุณหภูมิอินเวอร์เตอร์ยังไม่ยืนยัน จึงสรุปการลดกำลังเพราะร้อนไม่ได้")
    balance = ""
    for b in reversed(data["balance"]):
        balance += line(b["time"][:16].replace("T", " "), "%g → %g mV" % (b["before"], b["after"]),
                        "%g นาที · เซลล์ที่เข้าใกล้กลุ่ม " % b["minutes"] + ", ".join(map(str, b["cells"])))
    balance += note("ดูแนวโน้มเมื่อ SOC ≥90% และกระแสต่ำอย่างน้อย 5 นาที"
                    " แรงดันอาจคลายตัวตามธรรมชาติ ยังไม่ยืนยันว่า BMS เปิดบาลานซ์")
    research_body = (paragraphs(research["notes"]) +
                     note("เทียบสูตรกับค่าที่บันทึกได้อย่างน้อย 2 ช่วง ความสอดคล้องกับตัวถอดรหัสเดิม"
                          " ยังไม่ใช่การยืนยันจากเครื่องมืออิสระ") +
                     details("ผลเทียบสูตรกับรถ", paragraphs(research["rank"]) or note("รอข้อมูล")))
    return [("สุขภาพแบตเตอรี่ · ทดลอง", health), ("ค้นหาน้ำหล่อเย็น", thermal),
            ("เหตุการณ์ย้อนหลัง", clips_panel(report["clips"])), ("ระยะทางที่เหลือ", ranges),
            ("เรียนรู้การชาร์จ DC", charging(data["charging"])), ("ช่วงจอดและแบต 12V", park),
            ("มอเตอร์และอินเวอร์เตอร์ · ทดลอง", motor), ("แนวโน้มบาลานซ์ 120 เซลล์", balance),
            ("ค้นหาสูตรสาธารณะ", research_body)]
