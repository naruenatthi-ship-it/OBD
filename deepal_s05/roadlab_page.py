"""Phone and VPS view of the latest completed analysis."""

from html import escape
import json
from pathlib import Path

from . import insights_page, progress, road_events, roadlab, ui

TITLE = "วิเคราะห์อัตโนมัติ"
CODE_LINK = '<a href="/codes" class="btn tonal">ความคืบหน้ารายรหัส</a> '
CSS = """
.lab-head { background:var(--accent-soft); color:var(--accent); }
.lab-head strong { font-size:1.65rem; letter-spacing:-.03em; }
.lab-head p, .lab-section p { margin:6px 0; line-height:1.55; }
.lab-section { overflow-wrap:anywhere; }
.lab-section details { margin-top:10px; }
.lab-section summary { cursor:pointer; color:var(--accent); font-weight:600; }
.lab-line { display:flex; align-items:baseline; justify-content:space-between;
  gap:10px; padding:10px 0; border-top:1px solid var(--line); }
.lab-line b { white-space:nowrap; font-variant-numeric:tabular-nums; }
.lab-line small { color:var(--muted); display:block; font-size:.8rem; }
.lab-watch { color:var(--warn); }
.pack-grid { display:grid; grid-template-columns:repeat(12,minmax(0,1fr));
  gap:5px; margin:12px 0; }
.pack-grid button { font:inherit; font-size:.85rem; border:1px solid transparent;
  color:var(--accent); background:var(--accent-soft); border-radius:8px;
  min-height:39px; padding:0; cursor:pointer; }
.pack-grid .follow { background:var(--warnbg); color:var(--warn); font-weight:800; }
.pack-grid button[aria-pressed=true] { background:var(--accent); color:var(--accent-ink); }
#cell-history { scroll-margin-top:calc(82px + env(safe-area-inset-top)); }
#cell-history table { text-align:right; }
#cell-history td, #cell-history th { padding:8px 3px; text-align:right; }
#cell-history td:first-child, #cell-history th:first-child { text-align:left; }
@media(max-width:630px) { .pack-grid { grid-template-columns:repeat(8,minmax(0,1fr)); } }
@media(max-width:420px) { .pack-grid { grid-template-columns:repeat(6,minmax(0,1fr)); } }
"""
SCRIPT = """
const months = JSON.parse(document.getElementById('months').textContent);
const grid = document.querySelector('.pack-grid');
function pick(button) {
  const current = grid.querySelector('[aria-pressed=true]');
  if (current) current.setAttribute('aria-pressed', 'false');
  button.setAttribute('aria-pressed', 'true');
  const position = Number(button.dataset.cell);
  document.getElementById('cell-no').textContent = position;
  const body = document.querySelector('#cell-history tbody');
  body.textContent = '';
  for (const month of months.slice().reverse()) {
    const sample = month.cells[position - 1];
    const row = body.insertRow();
    row.insertCell().textContent = month.month;
    for (const key of ['ir','sag','recovery','n']) {
      row.insertCell().textContent = sample[key] ?? '–';
    }
  }
}
grid.addEventListener('click', function(e) {
  const button = e.target.closest('button');
  if (!button) return;
  pick(button);
  const history = document.getElementById('cell-history');
  if (history.getBoundingClientRect().top < 80) history.scrollIntoView();
});
pick(grid.querySelector('.follow') || grid.querySelector('button'));
"""


def paragraphs(lines):
    return "".join("<p>%s</p>" % escape(line) for line in lines)


def cell_panel(data):
    notes = paragraphs(data["notes"])
    if not data["months"]:
        return notes
    buttons = "".join(
        '<button type="button" data-cell="%d" class="%s" aria-label="เซลล์ %d"'
        ' aria-pressed="false">%d</button>' %
        (i, "follow" if i in data["watch"] else "", i, i)
        for i in range(1, 121))
    months = json.dumps(data["months"], allow_nan=False).replace("<", r"\u003c")
    return notes + """
    <p class="muted">แตะหมายเลขเพื่อดูประวัติ สีส้มคือเซลล์ที่ต่างจากกลุ่มซ้ำ</p>
    <div id="cell-history"><b>เซลล์ <span id="cell-no"></span></b>
    <div class="table"><table>
    <thead><tr><th>เดือน</th><th>IR</th><th>ยุบที่ 50 A</th>
    <th>ยังต่ำหลังผ่อนโหลด</th><th>ครั้ง</th></tr></thead>
    <tbody></tbody></table></div></div>
    <p class="muted">IR โดยประมาณ (mΩ) · แรงดันต่าง (mV) · ขีดหมายถึงข้อมูลไม่พอ</p>
    <div class="pack-grid">%s</div>
    <script id="months" type="application/json">%s</script>
    <script>%s</script>""" % (buttons, months, SCRIPT)


def baseline(entries):
    labels = {"drive": "ขับ", "ac": "ชาร์จกระแสต่ำ", "dc": "ชาร์จกระแสสูง"}
    lines = []
    for data in entries:
        count = data["n"]
        detail = ("ค่ากลาง %g จาก %d ช่วง" % (data["normal"], count)
                  if "normal" in data else "ช่วงใกล้เคียง %d/5" % count)
        status = ""
        if data.get("watch"):
            status = ("สูง" if data["value"] > data["normal"] else "ต่ำ") + "กว่าช่วงปกติ · "
        lines.append('<div class="lab-line"><span>%s<small>%s · %s</small>'
                     '<small>%s%s</small></span><b class="%s">%g %s</b></div>'
                     % (escape(data["label"]), labels[data["type"]],
                        escape(data["time"][:10]), status, detail,
                        "lab-watch" if status else "", data["value"], escape(data["unit"])))
    if not lines:
        return "<p>รอช่วงขับหรือชาร์จที่มีข้อมูลต่อเนื่องเพียงพอ</p>"
    return "".join(lines)


def render(report):
    if not report["trips"]:
        return ui.shell(TITLE, ui.empty("รอบันทึกจากรถอย่างน้อย 5 จุดต่อเนื่องกัน", "trend") +
                        CODE_LINK + '<a href="/replay" class="btn">▶ ดูทริปย้อนหลัง</a>')
    updated = escape(report["last"][:16].replace("T", " "))
    header = ('<section class="card lab-head"><strong>%d ช่วงการใช้งาน</strong>'
              '<p>ข้อมูลถึง %s · ผลเบื้องต้น ยังไม่ยืนยัน</p>' %
              (report["trips"], updated))
    header += CODE_LINK + '<a href="/replay" class="btn">▶ ดูทริปย้อนหลัง</a>'
    header += paragraphs(progress.phone_lines(report))
    if report["skipped"]:
        header += "<p>ข้ามไฟล์ที่อ่านไม่สำเร็จ %d ไฟล์</p>" % report["skipped"]
    events = "".join('<div class="lab-line"><span>%s</span><b>%d ครั้ง</b></div>'
                     % (label, report["events"].get(key, 0))
                     for key, label in road_events.LABELS.items())
    leads = paragraphs(report["leads"].values()) or (
        "<p>รอรหัสที่เปลี่ยนซ้ำทิศทางเดิมอย่างน้อย 4 ครั้งในหลายช่วง</p>")
    pressure = paragraphs([item["text"] for item in report["pressure"]]) or (
        "<p>กำลังหา 4 ค่าที่ค่อย ๆ สูงขึ้นเมื่อขับซ้ำหลายทริป"
        " และลดลงหลังพักอย่างน้อย 4 ชั่วโมง</p>")
    tests = paragraphs(report["hypotheses"]) or (
        "<p>เก็บได้ %d ช่วง ช่วงละอย่างน้อย 0.5 kWh"
        " รอข้อมูลแยกชุดสร้างสูตรและทดสอบอย่างน้อยชุดละ 3 ช่วง</p>" %
        report["windows"])
    sections = insights_page.sections(report) + [
        ("เทียบกับรถคันนี้", "<p class='muted'>เทียบช่วงล่าสุดกับการใช้งานที่"
         "อุณหภูมิ ระดับแบต ระยะเวลา และความเร็วเฉลี่ยใกล้กัน</p>" +
         baseline(report["baseline"])),
        ("แบตเตอรี่ 120 เซลล์", cell_panel(report["cells"])),
        ("รหัสที่เปลี่ยนพร้อมเหตุการณ์", leads + "<details><summary>เหตุการณ์ที่บันทึกได้"
         "</summary>" + events + "</details>"),
        ("ค้นหารูปแบบลมยาง", pressure),
        ("ทดสอบความหมายของ 7A1 F264", "<p class='muted'>เทียบกับพลังงานจากแรงดัน"
         "และกระแสที่วัดได้จริง</p>" + tests),
        ("ทดสอบรหัส BMS", "<p class='muted'>เทียบ F254–F257 กับลำดับที่อ่านได้จาก"
         " 120 เซลล์และจุดวัด 16 + 4 จุด เฉพาะรอบที่อ่านใหม่ ข้ามค่าซ้ำเกินหนึ่งในสี่"
         " ลำดับจริงในแพ็กยังไม่ยืนยัน · เทียบ F264 กับไฟเข้าและออกแยกกัน"
         " เมื่อใช้หรือรับไฟสุทธิอย่างน้อย 5 kWh</p>" +
         (paragraphs(report.get("bms_tests", {}).get("notes", [])) or
          "<p>รอข้อมูลสำหรับเปรียบเทียบ</p>")),
    ]
    body = header + insights_page.shortcuts(report) + "</section>" + "".join(
        '<section id="lab-%d" class="card lab-section"><h2>%s</h2>%s</section>' % (i, *pair)
        for i, pair in enumerate(sections))
    return ui.shell(TITLE, body, sub="Deepal S05", css=CSS + insights_page.CSS)


def page(folder):
    report = roadlab.read_json(Path(folder) / roadlab.REPORT)
    if not report:
        return ui.shell(TITLE, ui.empty(
            "กำลังรอผลวิเคราะห์รอบแรกจาก VPS เมื่อ Pi เชื่อมต่ออินเทอร์เน็ต", "trend") +
            CODE_LINK + '<a href="/replay" class="btn">▶ ดูทริปย้อนหลัง</a>')
    return render(report)
