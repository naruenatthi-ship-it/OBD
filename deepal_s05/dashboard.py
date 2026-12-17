"""Live dashboard in the browser: a small HTTP server on the laptop that
polls the adapter in a background thread and serves /data as JSON."""

import html
import json
import os
import threading
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import alerts, analysis, datafiles, identity, pids, snapshot, ui
from .elm327 import ElmError

LABELS = {
    "soc": ("SOC", "%"), "pack_voltage": ("แรงดันแพ็ก", "V"),
    "pack_current": ("กระแส", "A"), "pack_power_kw": ("กำลัง", "kW"),
    "cell_v_max": ("เซลล์สูงสุด", "V"), "cell_v_min": ("เซลล์ต่ำสุด", "V"),
    "cell_delta_mv": ("ส่วนต่างเซลล์", "mV"),
    "cells_delta_mv": ("ส่วนต่างเซลล์", "mV"),
    "batt_temp_max": ("แบตร้อนสุด", "°C"),
    "batt_temp_min": ("แบตเย็นสุด", "°C"), "soh": ("SOH", "%"),
    "aux_12v": ("แบต 12V", "V"),
    "insulation_ohm_per_v": ("ฉนวน", "Ω/V"),
    "speed_kmh": ("ความเร็ว", "km/h"),
    "odometer_km": ("เลขไมล์", "km"),
}


CELL_IR_FILE = "cell_ir.json"  # written by health --cell-ir
VPS_STATE_FILE = ".vps_state"  # written by pi/obd vps_state


class Poller(threading.Thread):
    def __init__(self, elm, signals, arrays, capacity, interval,
                 csv_log=None, rules=None, notifier=None, info=None,
                 vehicle=None, baselines=None, dc_price=7.5):
        super().__init__(daemon=True)
        self.dc = analysis.DcSession(capacity, dc_price)
        self.baselines = baselines or {}
        self.vehicle = vehicle  # to read the BMS identification once
        self.slow = snapshot.GroupCache()  # per-cell values every 30 s
        self.rules = alerts.DEFAULT_RULES if rules is None else rules
        self.notifier = notifier
        self.elm, self.signals, self.arrays = elm, signals, arrays
        self.capacity, self.interval, self.csv_log = capacity, interval, \
            csv_log
        self.stop = threading.Event()
        self.lock = threading.Lock()
        labels = dict(LABELS)
        labels.update({s.key: (s.label, s.unit) for s in signals
                       if s.status == pids.CUSTOM})
        labels.update({a.key: (a.label, a.unit) for a in arrays})
        self.data = {"time": None, "values": {}, "arrays": {}, "errors": {},
                     "alerts": [],
                     "error": "กำลังอ่านค่าครั้งแรก...", "labels": labels,
                     "custom": [s.key for s in signals
                                if s.status == pids.CUSTOM],
                     "info": info or {}}

    def run(self):
        if self.vehicle is not None and not self.data["info"].get("bms"):
            try:
                _, bms = identity.bms_identity(self.elm, self.vehicle)
                with self.lock:
                    self.data["info"]["bms"] = bms
            except (ElmError, OSError):
                pass
        while not self.stop.is_set():
            try:
                snap = snapshot.take(self.elm, self.signals, self.arrays,
                                     self.capacity, slow=self.slow)
                if self.csv_log:
                    self.csv_log.write(snap)
                values = dict(snap.values)
                values["delta_mv"] = values.get(
                    "cells_delta_mv", values.get("cell_delta_mv"))
                found = alerts.evaluate(
                    alerts.add_baselines(values, self.baselines), self.rules)
                if self.notifier and found:
                    self.notifier.notify(found)
                with self.lock:
                    self.data.update(time=snap.time, values=snap.values,
                                     arrays=snap.arrays, errors=snap.errors,
                                     error=None,
                                     dc=self.dc.update(snap.time,
                                                       snap.values),
                                     alerts=[
                                         {"level": a.level, "text": a.text()}
                                         for a in found])
            except (ElmError, OSError) as e:
                with self.lock:
                    self.data["error"] = "อ่านค่าไม่ได้: %s" % e
            except Exception:  # keep serving; show the problem on the page
                with self.lock:
                    self.data["error"] = traceback.format_exc(limit=1)
            self.stop.wait(self.interval)

    def json(self):
        with self.lock:
            return json.dumps(self.data, ensure_ascii=False)


KIND_NOTE = {"history": "ประวัติ ห้ามลบ", "page": "หน้ารายงาน",
             "log": "log", "snapshot": "", "data": ""}
BADGES = ("csv", "json", "log", "html", "txt")
PREVIEW_BYTES = 200000
PREVIEW_ROWS = 30

FILES_CSS = """
.fstats { display:grid; grid-template-columns:repeat(3,1fr); gap:8px;
  text-align:center; }
.fstats b { display:block; font-size:1.25rem; font-weight:800;
  font-variant-numeric:tabular-nums; }
.fstats small { color:var(--muted); font-size:.78rem; }
.fstats + p { margin:12px 0 0; text-align:center; }
.hint { display:flex; gap:12px; align-items:center; }
textarea { width:100%; max-height:62vh; padding:12px; border-radius:14px;
  border:1px solid var(--line); background:var(--surface2); color:var(--ink);
  font:12px/1.5 ui-monospace,"SF Mono",Menlo,Consolas,monospace;
  resize:vertical; }
#m { font-weight:600; color:var(--ok); } #m:empty { display:none; }
#m.err { color:var(--bad); }
.preview th { position:sticky; top:0; background:var(--surface); }
.preview td, .preview th { white-space:nowrap; font-family:ui-monospace,
  "SF Mono",Menlo,Consolas,monospace; font-size:.78rem; }
.preview .table { max-height:65vh; }
"""

TOOLS = (
    ("รายงาน", (
        ("/digest", "list", "สรุปผลสำรวจ", "รหัสที่พบจากกล่องควบคุมรถ",
         "#0a9488"),
        ("/health", "pulse", "เตือนล่วงหน้า", "สุขภาพรถจากแนวโน้ม", "#d92d20"),
        ("/cost", "coin", "ค่าไฟชาร์จ", "สรุปรายเดือน บ้าน AC / ตู้ DC",
         "#ca8a04"),
        ("/trends", "trend", "กราฟแนวโน้ม", "SOH ส่วนต่างเซลล์ แบต 12V",
         "#2f6fdb"))),
    ("เจาะลึก", (
        ("/charge", "bolt", "กราฟชาร์จ", "กำลัง อุณหภูมิ เซลล์ ตาม SOC",
         "#e8590c"),
        ("/dyno", "gauge", "ไดโน", "กำลังและแรงบิดตามความเร็ว", "#8b5cf6"),
        ("/topology", "ecu", "แผนผัง ECU", "กล่องที่ตอบ และโค้ดปัญหา",
         "#0e7490"),
        ("/freeze", "camera", "ภาพนิ่งโค้ด", "ค่าตอนเกิดโค้ดปัญหา", "#64748b"))),
    ("ข้อมูล", (
        ("/files", "folder", "ไฟล์ข้อมูล", "ดูและดาวน์โหลดไฟล์ที่บันทึกไว้",
         "#15803d"),)),
)


MARK_TOOL = ("แกะค่าใหม่", (
    ("/mark", "list", "ทดสอบสวิตช์", "กดปุ่มตอนเปิดแอร์ ไฟ ประตู ให้ Pi จดเวลา",
     "#c2410c"),))

MARK_CSS = """
.marks { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
.marks .btn { min-height:52px; }
.marks .btn.done { background:var(--accent); color:#fff; }
#last { margin-top:12px; }
#guide { text-align:center; padding:18px 8px; border-radius:16px;
  background:var(--surface); border:1px solid var(--line); margin-top:12px; }
#guide .what { font-size:26px; font-weight:700; margin:6px 0; }
#guide .count { font-size:56px; font-weight:800; line-height:1.1; }
#guide.go { background:var(--accent); color:#fff; }
#guide .plan { text-align:left; margin:10px 0 0; padding-left:22px; }
#guide .plan li { padding:3px 0; }
#guide .plan li.past { opacity:.45; text-decoration:line-through; }
"""

MARK_JS = r"""
var TESTS = %(tests)s, plan = null, ticker = null, shown = false;
function el(id){ return document.getElementById(id); }
function post(body){
  return fetch('/mark', {method:'POST', headers:{'Content-Type':'application/json',
    'X-Requested-With':'deepal'}, body:JSON.stringify(body)})
  .then(function(r){ return r.json(); });
}
function mark(e, b){
  post({event:e}).then(function(d){
    el('last').textContent = 'จดแล้ว: '+e+' เวลา '+d.time.slice(11);
    if (b){ b.classList.add('done'); setTimeout(function(){ b.classList.remove('done'); }, 800); }
  }).catch(function(){ el('last').textContent = 'ส่งไม่ได้ เช็กว่ามือถือต่อ Pi อยู่'; });
}
function hhmmss(t){
  var d = new Date(t * 1000);
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map(function(n){
    return (n < 10 ? '0' : '') + n; }).join(':');
}
function result(){
  var o = el('out'); o.textContent = 'กำลังคำนวณ...';
  fetch('/mark.txt', {cache:'no-store'}).then(function(r){ return r.text(); })
  .then(function(t){ o.textContent = t; o.scrollIntoView({behavior:'smooth'}); })
  .catch(function(){ o.textContent = 'โหลดไม่ได้ เช็กว่ามือถือต่อ Pi อยู่'; });
}
function render(){
  // times on the phone's clock: the Pi's clock may be off
  var g = el('guide');
  if (!plan){ g.hidden = true; el('stop').hidden = true; return; }
  var now = Date.now() / 1000, off = plan.offset || 0, next = null, rows = '';
  plan.steps.forEach(function(s){
    var t = s[0] - off, past = t <= now;
    if (!past && next === null) next = [t, s[1]];
    rows += '<li class="'+(past ? 'past' : '')+'"><b>'+hhmmss(t)+'</b> '+s[1]+'</li>';
  });
  var head;
  if (now >= plan.end - off){
    head = '<div class="what">เสร็จแล้ว</div>';
    if (!shown){ shown = true; result(); }
    el('stop').hidden = true;
  } else if (next){
    var left = Math.round(next[0] - now);
    var first = now < plan.steps[0][0] - off ?
      '<div class="muted">ตอนนี้ตั้งเป็น "'+plan.first+'" ไว้ก่อน</div>' : '';
    head = first+'<div class="muted">ถัดไป</div><div class="what">'+next[1]+'</div>'+
      '<div class="count">'+(left > 59 ? Math.floor(left/60)+':'+('0'+left %% 60).slice(-2) : left)+'</div>';
    g.className = left <= 3 ? 'go' : '';
    if (left === 3 && navigator.vibrate) navigator.vibrate(300);
    el('stop').hidden = false;
  } else {
    head = '<div class="muted">ค้างไว้ รอ Pi อ่านค่าครบ</div><div class="count">'+
      Math.round(plan.end - off - now)+'</div>';
    el('stop').hidden = false;
  }
  g.hidden = false;
  g.innerHTML = '<div class="muted">'+plan.name+' · อ่าน '+plan.n+' ค่า · ล็อกจอได้ ทำตามเวลานี้</div>'+
    head+'<ol class="plan">'+rows+'</ol>';
}
function load(){
  fetch('/mark.plan', {cache:'no-store'}).then(function(r){ return r.json(); })
  .then(function(p){ plan = p && p.steps ? p : null; render(); }).catch(function(){});
}
document.querySelectorAll('.tests .btn').forEach(function(b, i){
  b.onclick = function(){
    if (plan && Date.now()/1000 < plan.end - (plan.offset||0)) return;
    shown = false; el('guide').hidden = false;
    el('guide').innerHTML = '<div class="what">กำลังเตรียม…</div>';
    post({plan:i, phone:Date.now()/1000}).then(function(p){
      plan = p; render();
      el('guide').scrollIntoView({behavior:'smooth', block:'center'});
    }).catch(function(){ el('guide').innerHTML = '<div class="what">ต่อ Pi ไม่ได้</div>'; });
  };
});
el('stop').onclick = function(){ post({cancel:1}); plan = null; render(); };
document.querySelectorAll('.manual .btn').forEach(function(b){
  b.onclick = function(){ mark(b.dataset.e, b); };
});
el('send').onclick = function(){
  var v = el('other').value.trim();
  if (v){ mark(v); el('other').value = ''; }
};
el('res').onclick = result;
load();
ticker = setInterval(render, 1000);
document.addEventListener('visibilitychange', function(){ if (!document.hidden) load(); });
"""


def mark_page(data_dir):
    from . import marks
    tests = "".join(
        '<button class="btn tonal">%s</button>' % html.escape(name)
        for name, _, _ in marks.TESTS)
    buttons = "".join(
        '<button class="btn plain" data-e="%s">%s</button>'
        % (html.escape(e, quote=True), html.escape(e)) for e in marks.EVENTS)
    js = MARK_JS % {"tests": json.dumps(
        [[n, list(st)] for n, st, _ in marks.TESTS], ensure_ascii=False)}
    return (
        '<section class="card"><b>ทดสอบแบบตั้งเวลา</b><p class="muted">'
        'เลือกหัวข้อ Pi จะตั้งตารางเวลาให้ (เช่น 11:30:00 เปลี่ยนเป็น Sport)'
        ' แล้ว<b>ล็อกจอได้เลย</b> ทำตามเวลาบนนาฬิกามือถือหรือในรถ'
        ' Pi จดเวลาและคืนค่าเองตอนจบ ทำ %d รอบ เปิดหน้านี้อีกครั้งเพื่อดูผล'
        ' · <b>จอดรถเท่านั้น</b> READY เกียร์ P</p>'
        '<div class="marks tests">%s</div>'
        '<div id="guide" hidden></div>'
        '<button class="btn plain" id="stop" hidden style="width:100%%;'
        'margin-top:10px">ยกเลิก</button></section>'
        '<section class="card"><b>กดเอง</b><p class="muted">กดปุ่มตอนที่ทำ'
        'สิ่งนั้นกับรถ เว้นห่างกันแล้วกดซ้ำหลายรอบ · ระหว่างขับให้คนนั่งข้างกด'
        '</p><div class="marks manual">%s</div>'
        '<p style="margin-top:12px"><input id="other" placeholder="อย่างอื่น'
        ' พิมพ์เอง" style="width:100%%;padding:12px;border-radius:12px;'
        'border:1px solid var(--line);background:var(--surface);color:'
        'var(--ink)"></p><button class="btn tonal" id="send" style="width:'
        '100%%;margin-top:8px">จดอันที่พิมพ์</button>'
        '<p class="muted" id="last"></p></section>'
        '<section class="card"><b>ผล</b><p class="muted">ค่าไหนเปลี่ยนตามปุ่มที่กด'
        '</p><button class="btn tonal" id="res" style="width:100%%">ดูผล'
        '</button><pre id="out" style="white-space:pre-wrap;font-size:13px;'
        'margin-top:10px"></pre></section>'
        '<script>%s</script>' % (marks.ROUNDS, tests, buttons, js))


WIFI_TOOL = ("ตั้งค่า", (
    ("/wifi", "wifi", "WiFi ของ Pi", "ต่อวงไหนอยู่ เพิ่ม ลบ เรียงลำดับ",
     "#2f6fdb"),))


LAB_LINK = ('<a class="item lab-link" href="/lab"><span class="badge k-csv">'
            + ui.icon("pulse") + '</span><span class="tx">'
            '<b>วิเคราะห์อัตโนมัติ</b><small>พฤติกรรมรถและสุขภาพรายเซลล์</small>'
            '</span><span class="go">' + ui.icon("next") + '</span></a>')


CODES_LINK = ('<a class="item lab-link" href="/codes"><span class="badge k-csv">'
              + ui.icon("list") + '</span><span class="tx">'
              '<b>ความคืบหน้ารายรหัส</b><small>ค้นหารหัส · ดูหลักฐาน · สิ่งที่ยังขาด</small>'
              '</span><span class="go">' + ui.icon("next") + '</span></a>')


REPLAY_LINK = ('<a class="item lab-link" href="/replay"><span class="badge k-csv">'
               + ui.icon("gauge") + '</span><span class="tx">'
               '<b>ดูทริปย้อนหลัง</b><small>เล่นซ้ำ · พลังงาน · ความร้อน · 120 เซลล์</small>'
               '</span><span class="go">' + ui.icon("next") + '</span></a>')


def tools_page(local=False, lab=False):
    parts = ['<div class="list">' + CODES_LINK + REPLAY_LINK + LAB_LINK + '</div>'] if lab else []
    if local and lab:
        from . import report_link
        parts.append('<section class="card"><b>รายงานส่วนตัว · GitHub</b><p>%s</p>'
                     '<small>เปิดหรือปิดการส่งใน Termius ด้วยเมนูเชื่อมรายงาน</small></section>'
                     % html.escape(report_link.status()))
    for section, tiles in TOOLS + ((MARK_TOOL, WIFI_TOOL) if local else ()):
        parts.append('<div class="label">%s</div><div class="tiles">' % section)
        for href, ic, title, sub, color in tiles:
            parts.append(
                '<a class="tile" href="%s"><span class="badge" style="--c:%s;'
                '--cb:color-mix(in srgb,%s 15%%,transparent)">%s</span>'
                '<span><b>%s</b><small>%s</small></span></a>'
                % (href, color, color, ui.icon(ic), title, sub))
        parts.append("</div>")
    return ui.shell("เมนู", "".join(parts), back=None, active="tools",
                    sub="รายงานและเครื่องมือทั้งหมด")


def _badge(name):
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return '<span class="badge k-%s">%s</span>' % (
        ext if ext in BADGES else "log", html.escape(ext.upper()[:4] or "?"))


def _file_href(name):
    """.txt and .html open inside the app; everything else goes to a
    preview page first (a raw download would leave the phone app with no
    way back)."""
    q = urllib.parse.quote(name)
    return ("/files/" if name.endswith((".txt", ".html")) else "/view/") + q


def _day_label(d):
    import datetime
    today = datetime.date.today()
    prefix = {today: "วันนี้ · ", today - datetime.timedelta(days=1):
              "เมื่อวาน · "}.get(d, "")
    return prefix + d.strftime("%d/%m/%Y")


def files_page(data_dir):
    import shutil
    items = datafiles.entries(data_dir)
    total = sum(e["size"] for e in items)
    try:
        free = datafiles.human_size(shutil.disk_usage(data_dir).free)
    except OSError:
        free = "-"
    parts, day = [], None
    for e in items:
        d = e["time"].date()
        if d != day:
            if day is not None:
                parts.append("</div>")
            parts.append('<div class="label">%s</div><div class="list">'
                         % _day_label(d))
            day = d
        note = KIND_NOTE[e["kind"]]
        parts.append(
            '<a class="item" href="%s">%s<span class="tx"><b>%s</b>'
            '<small>%s · %s%s</small></span><span class="go">%s</span></a>' % (
                _file_href(e["name"]), _badge(e["name"]),
                html.escape(e["name"]), e["time"].strftime("%H:%M"),
                datafiles.human_size(e["size"]), " · " + note if note else "",
                ui.icon("next")))
    if parts:
        parts.append("</div>")
    body = (
        '<section class="card"><div class="fstats"><div><b>%d</b><small>ไฟล์'
        '</small></div><div><b>%s</b><small>รวม</small></div><div><b>%s</b>'
        '<small>การ์ดเหลือ</small></div></div><p class="muted">ใหม่สุดอยู่บน · '
        'กดไฟล์เพื่อดูก่อนดาวน์โหลด · ลบไฟล์ที่ไม่จำเป็นด้วย <code>obd clean'
        '</code></p></section>'
        '<div class="list"><a class="item" href="/digest"><span class="badge" '
        'style="--c:var(--accent);--cb:var(--accent-soft)">%s</span><span '
        'class="tx"><b>สรุปผลสำรวจ (ส่งให้ Claude)</b><small>ข้อความสั้น '
        'กดคัดลอกแล้ววางในแชตได้เลย</small></span><span class="go">%s</span>'
        '</a></div>%s' % (
            len(items), datafiles.human_size(total), free, ui.icon("list"),
            ui.icon("next"), "".join(parts) or ui.empty("ยังไม่มีไฟล์",
                                                        "folder")))
    return ui.shell("ไฟล์ข้อมูล", body, back=None, active="files",
                    sub="%d ไฟล์ · %s" % (len(items),
                                          datafiles.human_size(total)),
                    css=FILES_CSS)


def _count_lines(path):
    n = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            n += chunk.count(b"\n")
    return n


def view_page(data_dir, entry):
    """/view/<name>: a look at a data file inside the app, with the
    download opening in a new view so the app stays where it was."""
    import csv
    name = entry["name"]
    path = os.path.join(data_dir, name)
    size = entry["size"]
    tail = name.endswith(".log")
    with open(path, "rb") as f:
        if tail and size > PREVIEW_BYTES:
            f.seek(size - PREVIEW_BYTES)
        raw = f.read(PREVIEW_BYTES)
    text = raw.decode("utf-8", "replace").replace("\x00", "")
    lines = text.splitlines()
    if name.endswith(".csv") and lines:
        rows = list(csv.reader(lines[:PREVIEW_ROWS + 1]))
        total = max(0, _count_lines(path) - 1)
        head = "".join("<th>%s</th>" % html.escape(c) for c in rows[0])
        body_rows = "".join("<tr>%s</tr>" % "".join(
            "<td>%s</td>" % html.escape(c) for c in r) for r in rows[1:])
        note = "แสดง %d แถวแรกจาก %d แถว · %d คอลัมน์" % (
            len(rows) - 1, total, len(rows[0]))
        inner = ('<div class="table"><table><tr>%s</tr>%s</table></div>'
                 % (head, body_rows))
    else:
        if name.endswith(".json") and size <= PREVIEW_BYTES:
            try:
                text = json.dumps(json.loads(text), ensure_ascii=False,
                                  indent=1)
            except ValueError:
                pass
            lines = text.splitlines()
        shown = lines[-200:] if tail else lines[:200]
        note = ("แสดง %d บรรทัด%s" % (len(shown), "ล่าสุด" if tail else "แรก")
                if len(shown) < len(lines) or size > PREVIEW_BYTES else
                "ทั้งไฟล์ %d บรรทัด" % len(lines))
        inner = '<pre class="text">%s</pre>' % html.escape("\n".join(shown))
    q = urllib.parse.quote(name)
    body = (
        '<section class="card"><div class="item" style="padding:0 0 14px">%s'
        '<span class="tx"><b>%s</b><small>%s · %s%s</small></span></div>'
        '<div class="btnrow"><a class="btn" href="/files/%s" target="_blank" '
        'rel="noopener" download>%sดาวน์โหลดไฟล์</a><a class="btn plain" '
        'href="/files">%sไฟล์ทั้งหมด</a></div></section>'
        '<section class="card preview"><h2>ตัวอย่าง <small class="muted">%s'
        '</small></h2>%s</section>' % (
            _badge(name), html.escape(name),
            entry["time"].strftime("%d/%m/%Y %H:%M"),
            datafiles.human_size(size),
            " · " + KIND_NOTE[entry["kind"]] if KIND_NOTE[entry["kind"]]
            else "", q, ui.icon("download"), ui.icon("folder"), note, inner))
    return ui.shell(name, body, back="/files", active="files",
                    sub="ดูตัวอย่างไฟล์", css=FILES_CSS)


def vps_state(data_dir):
    """The Pi's last attempt to copy its data to the VPS, shown in the
    status line: {"state": "ok"|"fail"|"syncing"|"skip"|"partial", "time": "date
    time"}, or None when no VPS is set up (or on the VPS itself, which
    never receives this file)."""
    try:
        with open(os.path.join(data_dir, VPS_STATE_FILE),
                  encoding="utf-8") as f:
            parts = f.read().split(None, 1)
    except OSError:
        return None
    if len(parts) != 2 or parts[0] not in ("ok", "fail", "syncing", "skip", "partial"):
        return None
    return {"state": parts[0], "time": parts[1].strip()}


class WifiInfo:
    """The WiFi the Pi is on, for the status line; asked of NetworkManager
    at most every `ttl` seconds (the page polls every 2 s)."""

    def __init__(self, ttl=30.0, clock=None):
        import time
        self.ttl, self.clock = ttl, clock or time.monotonic
        self.when, self.value = None, None

    def get(self):
        now = self.clock()
        if self.when is None or now - self.when >= self.ttl:
            from . import wifi
            try:
                cur = wifi.current()
            except Exception:  # no NetworkManager: show nothing
                cur = None
            self.value = None if cur is None else {
                "name": cur[1], "signal": cur[2]}
            self.when = now
        return self.value


WIFI_CSS = """
.wtop { display:flex; gap:10px; align-items:center; }
.wtop .tx { flex:1; min-width:0; }
.wtop b { display:block; font-size:1.05rem; overflow-wrap:anywhere; }
.wnum { flex:none; width:28px; height:28px; border-radius:50%; display:grid;
  place-items:center; font-weight:700; font-size:.85rem;
  background:var(--accent-soft); color:var(--accent); }
.wnet { flex-wrap:wrap; }
.wnet .tx small.on { color:var(--ok); font-weight:700; }
.wacts { display:flex; gap:6px; flex-wrap:wrap; width:100%; padding-left:40px; }
.wb { min-height:38px; padding:6px 12px; border-radius:10px; font-size:.84rem; }
.wb.bad { color:var(--bad); }
.wform { display:grid; gap:10px; }
.wform input, .wform select { width:100%; min-height:46px; padding:10px 12px;
  border-radius:12px; border:1px solid var(--line); background:var(--bg);
  color:var(--ink); font:inherit; font-size:16px; box-sizing:border-box; }
.wmsg { padding:12px 14px; border-radius:12px; background:var(--warnbg);
  color:var(--ink); font-size:.88rem; }
.wmsg.ok { background:var(--okbg); }
.wmsg.bad { background:var(--badbg); }
.wmsg:empty { display:none; }
"""

WIFI_BODY = r"""
<div class="card wtop"><span class="tx"><small class="muted">ตอนนี้ต่ออยู่</small>
<b id="cur">กำลังอ่าน...</b><small class="muted" id="ip"></small></span>
<button class="btn plain wb" id="reload" type="button">รีเฟรช</button></div>
<div class="wmsg" id="msg" role="status"></div>
<div class="label">WiFi ที่จำไว้ · Pi เลือกจากบนลงล่าง</div>
<div class="list" id="nets"></div>
<p class="muted">Pi ย้ายไปวงที่อยู่สูงกว่าเองเมื่ออยู่ในระยะ (ภายใน 1–2 นาที)
ควรให้ Hotspot มือถืออยู่อันดับ 1 ไว้ เป็นทางกู้เวลาหา Pi ไม่เจอ</p>
<div class="label">เพิ่ม WiFi</div>
<form class="card wform" id="add" autocomplete="off">
<input id="ssid" aria-label="ชื่อ WiFi" list="nearby" placeholder="ชื่อ WiFi" autocapitalize="off" required>
<datalist id="nearby"></datalist>
<input id="pw" aria-label="รหัส WiFi" type="password" minlength="8" placeholder="รหัส WiFi (8 ตัวขึ้นไป)" required>
<select id="pos" aria-label="ลำดับ WiFi"></select>
<button class="btn" type="submit">เพิ่ม WiFi</button>
<small class="muted">WiFi ที่ทำงาน/ร้านค้ามักกันไม่ให้มือถือมองเห็น Pi ถ้าหา Pi ไม่เจอ
ให้เปิด Hotspot มือถือ Pi จะย้ายกลับมาเอง</small>
</form>
<script>
var st = null, busy = false;
function esc(s) { return String(s).replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
function say(text, kind) { var m = document.getElementById('msg'); m.textContent = text || ''; m.className = 'wmsg' + (kind ? ' ' + kind : ''); }
function load() {
  fetch('/wifi.json', {cache:'no-store'}).then(function(r){ return r.json(); }).then(render)
    .catch(function(){ say('ติดต่อ Pi ไม่ได้', 'bad'); });
}
function render(d) {
  st = d;
  var cur = d.networks.filter(function(n){ return n.active; })[0];
  document.getElementById('cur').textContent = cur ? cur.ssid + (cur.signal ? ' · สัญญาณ ' + cur.signal + '%' : '') : 'ไม่ได้ต่อ WiFi';
  document.getElementById('ip').textContent = d.ip ? 'IP ' + d.ip : '';
  if (!d.editable) say(d.reason, '');
  var n = d.networks.length, dis = d.editable ? '' : ' disabled';
  document.getElementById('nets').innerHTML = d.networks.map(function(w, i){
    var state = w.active ? '<small class="on">★ ต่ออยู่' + (w.signal ? ' · สัญญาณ ' + w.signal + '%' : '') + '</small>'
      : '<small>' + (w.signal != null ? 'อยู่ในระยะ · สัญญาณ ' + w.signal + '%' : 'ไม่อยู่ในระยะ') + '</small>';
    var name = esc(w.ssid) + (w.name !== w.ssid ? ' <span class="muted">(' + esc(w.name) + ')</span>' : '');
    return '<div class="item wnet"><span class="wnum">' + (i+1) + '</span><span class="tx"><b>' + name + '</b>' + state + '</span>' +
      '<div class="wacts">' +
      (i > 0 ? '<button class="btn plain wb" data-up="' + i + '"' + dis + '>▲ ขึ้น</button>' : '') +
      (i < n-1 ? '<button class="btn plain wb" data-down="' + i + '"' + dis + '>▼ ลง</button>' : '') +
      (!w.active && w.signal != null ? '<button class="btn tonal wb" data-use="' + i + '"' + dis + '>ย้ายไปวงนี้</button>' : '') +
      (w.name !== 'hotspot' ? '<button class="btn plain wb bad" data-del="' + i + '"' + dis + '>ลบ</button>' : '') +
      '</div></div>';
  }).join('') || '<div class="item"><span class="tx">ยังไม่มี WiFi ที่จำไว้</span></div>';
  document.getElementById('nearby').innerHTML = d.nearby.map(function(x){ return '<option value="' + esc(x.ssid) + '">สัญญาณ ' + x.signal + '%</option>'; }).join('');
  var pos = '';
  for (var k = 1; k <= n + 1; k++) pos += '<option value="' + k + '"' + (k === n+1 ? ' selected' : '') + '>ลำดับที่ ' + k + (k === n+1 ? ' (ท้ายสุด)' : '') + '</option>';
  document.getElementById('pos').innerHTML = pos;
  document.querySelectorAll('#add input, #add select, #add button').forEach(function(e){ e.disabled = !d.editable; });
}
function act(body, note) {
  if (busy) return; busy = true; say(note || 'กำลังทำ...', '');
  fetch('/wifi', {method:'POST', headers:{'Content-Type':'application/json', 'X-Requested-With':'deepal'}, body:JSON.stringify(body)})
    .then(function(r){ return r.json(); })
    .then(function(d){ busy = false; if (d.error) { say(d.error, 'bad'); return; } say(d.message || 'เรียบร้อย', 'ok'); if (d.status) render(d.status); })
    .catch(function(){ busy = false; say('ติดต่อ Pi ไม่ได้ (ถ้าเพิ่งสั่งย้ายวง ให้มือถือไปอยู่วงใหม่แล้วเปิดหน้านี้ใหม่)', 'bad'); });
}
function names() { return st.networks.map(function(w){ return w.name; }); }
document.getElementById('nets').addEventListener('click', function(e){
  var b = e.target.closest('button'); if (!b || !st) return;
  var l = names(), i;
  if (b.dataset.up) { i = +b.dataset.up; l.splice(i-1, 0, l.splice(i, 1)[0]); act({action:'order', names:l}); }
  else if (b.dataset.down) { i = +b.dataset.down; l.splice(i+1, 0, l.splice(i, 1)[0]); act({action:'order', names:l}); }
  else if (b.dataset.use) { var w = st.networks[+b.dataset.use];
    if (confirm('ย้าย Pi ไป "' + w.ssid + '" ?\nมือถือต้องไปอยู่วงเดียวกันถึงจะเปิดหน้านี้ได้อีก')) act({action:'use', name:w.name}, 'กำลังย้าย...'); }
  else if (b.dataset.del) { var x = st.networks[+b.dataset.del];
    if (confirm('ลบ "' + x.ssid + '" ?')) act({action:'remove', name:x.name}); }
});
document.getElementById('add').addEventListener('submit', function(e){
  e.preventDefault();
  act({action:'add', ssid:document.getElementById('ssid').value, password:document.getElementById('pw').value, position:+document.getElementById('pos').value});
  document.getElementById('pw').value = '';
});
document.getElementById('reload').addEventListener('click', function(){ say('', ''); load(); });
load();
</script>
"""


def wifi_status():
    """/wifi.json: the networks, and whether this page may change them."""
    from . import wifi
    try:
        d = wifi.status()
        d["editable"] = any(n["active"] and n["name"] == wifi.HOTSPOT
                            for n in d["networks"])
    except wifi.WifiError as e:
        return {"networks": [], "nearby": [], "ip": None, "editable": False,
                "reason": "อ่าน WiFi ไม่ได้: %s" % e}
    d["reason"] = "" if d["editable"] else (
        "แก้ได้เฉพาะตอน Pi ต่อ Hotspot มือถือ (หน้านี้ไม่มีรหัสผ่าน: กันคนอื่นใน"
        " WiFi วงเดียวกันมาแก้) · ดูได้อย่างเดียว")
    return d


def wifi_change(req, run_later=None):
    """POST /wifi -> (reply dict). `run_later(fn)` runs a move to another
    network after the reply is sent: the phone loses the Pi right then."""
    from . import wifi
    action = req.get("action")
    try:
        if not wifi.on_hotspot():
            return {"error": "แก้ได้เฉพาะตอน Pi ต่อ Hotspot มือถือ"}
        if action == "add":
            pos = wifi.add_network(str(req.get("ssid", "")),
                                   str(req.get("password", "")),
                                   int(req.get("position") or 0) or None)
            msg = 'เพิ่ม "%s" แล้ว อยู่ลำดับที่ %d' % (req.get("ssid"), pos)
        elif action == "remove":
            n = wifi.remove_network(str(req.get("name", "")))
            msg = 'ลบ "%s" แล้ว' % n["ssid"]
        elif action == "order":
            new = wifi.reorder([str(x) for x in req.get("names") or []])
            msg = "เรียงลำดับใหม่แล้ว" + (
                "" if new[0]["name"] == wifi.HOTSPOT
                else " · " + wifi.HOTSPOT_NOT_FIRST)
        elif action == "use":
            n = wifi.find(wifi.known(), str(req.get("name", "")))
            (run_later or (lambda fn: fn()))(
                lambda: wifi.use_network(n["name"]))
            return {"message": 'กำลังย้าย Pi ไป "%s" · ให้มือถือไปอยู่วงเดียวกัน'
                    ' แล้วเปิดหน้านี้ใหม่ (ถ้าวงอื่นอยู่สูงกว่าและอยู่ในระยะ Pi'
                    ' จะย้ายกลับเอง: ใช้ ▲ แทนถ้าจะให้อยู่ถาวร)' % n["ssid"]}
        else:
            return {"error": "ไม่รู้จักคำสั่ง"}
    except (wifi.WifiError, ValueError, TypeError) as e:
        return {"error": str(e)}
    return {"message": msg, "status": wifi_status()}


def read_cell_ir(path):
    """The last per-cell IR measurement saved by `health --cell-ir`."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _health_page(data_dir):
    from . import predict
    return predict.predict_html(predict.assess(data_dir))


def _cost_page(data_dir):
    from . import cost
    return cost.cost_html(data_dir)


# scanner-style pages built on request from the files in data_dir
VISUAL_PAGES = {
    "/topology": lambda v, d, car: v.topology_html(v.load_topology(d), car),
    "/dyno": lambda v, d, car: v.dyno_html(v.drive_files(d)),
    "/charge": lambda v, d, car: v.charge_curve_html(v.charge_files(d)),
    "/health": lambda v, d, car: _health_page(d),
    "/cost": lambda v, d, car: _cost_page(d),
    "/freeze": lambda v, d, car: v.freeze_html(
        (v.freeze_files(d) or [None])[-1]),
}


def text_page(name, body, download, sent=None, more="", back="/files"):
    """A text with a copy-all button and a download link. The page is
    plain http, where the clipboard API is off, so the copy selects a
    textarea and uses execCommand. With `sent`, copying or downloading
    tells the server (GET `sent`) so the next digest starts after it."""
    page = (
        '<section class="card" style="display:grid;gap:12px">'
        '<div class="btnrow"><button class="btn" id="c" type="button">%s'
        '<span>คัดลอกทั้งหมด</span></button><a class="btn tonal" id="d" '
        'href="%s" target="_blank" rel="noopener">%sดาวน์โหลด</a>%s</div>'
        '<div id="m" role="status"></div>'
        '<textarea id="t" rows="%d" readonly>%s</textarea></section>'
        """<script>
var sent = %s;
function done() { if (sent) { fetch(sent); sent = null; } }
document.getElementById('d').onclick = done;
document.getElementById('c').onclick = function () {
  var t = document.getElementById('t'), m = document.getElementById('m');
  t.removeAttribute('readonly'); t.focus(); t.select();
  t.setSelectionRange(0, t.value.length);
  var ok = false;
  try { ok = document.execCommand('copy'); } catch (e) {}
  t.setAttribute('readonly', ''); t.blur();
  if (ok) done();
  m.className = ok ? '' : 'err';
  m.textContent = ok ? '✓ คัดลอกแล้ว ไปวางในแชตได้เลย' :
    'คัดลอกเองไม่ได้: แตะค้างในกล่อง เลือกทั้งหมด แล้วคัดลอก';
};
</script>""" % (ui.icon("copy"), html.escape(download), ui.icon("download"),
                more, max(4, min(40, body.count("\n") + 2)), html.escape(body),
                json.dumps(sent)))
    return ui.shell(name, page, back=back, active="files" if back ==
                    "/files" else None, css=FILES_CSS)


def not_found_page():
    return ui.shell("ไม่พบหน้านี้", ui.empty(
        'ไม่พบหน้าหรือไฟล์นี้ (ไฟล์อาจถูกลบไปแล้ว)<div class="btnrow" '
        'style="justify-content:center;margin-top:14px"><a class="btn" '
        'href="/">%sกลับหน้าหลัก</a></div>' % ui.icon("home"), "file"),
        back="/")


def digest_page(data_dir, query):
    """/digest: the survey digest made when the page opens (nothing to
    type on the Pi); copying it marks it sent."""
    from . import survey
    q = urllib.parse.parse_qs(query)
    all_rows = "all" in q
    since = q["since"][0] if "since" in q else None
    text, newest = survey.digest_text(data_dir, all_rows, since=since)
    if text is None:
        text = ("ยังไม่มีผล survey" if not newest else
                "ไม่มีผลใหม่ตั้งแต่ส่งครั้งก่อน (%s)" % newest)
        newest = None
    sent = None if all_rows or not newest else \
        "/digest?sent=" + urllib.parse.quote(newest)
    return text, sent


ICON_PATHS = ("/icon.png", "/apple-touch-icon.png",
              "/apple-touch-icon-precomposed.png", "/favicon.ico")
# the phone fetches these without the password when saving to home screen
PUBLIC = ICON_PATHS + ("/manifest.webmanifest",)


def make_server(poller, host="127.0.0.1", port=8000, data_dir=None,
                car_name="Deepal S05", ir_path=None, car_key="deepal-s05",
                password=None, local=False):
    """`poller` only needs a json() method. With `data_dir`, /files lists
    and serves the data files and /trends draws the trend charts. /ir
    serves the per-cell IR file at `ir_path` (default: in data_dir).
    With `password`, every page asks for it (HTTP basic auth, any user
    name) - for a copy on a server reachable from the internet. `local`
    (the Pi's own dashboard) adds the WiFi it is on to /data."""
    import base64
    import hmac
    lab = bool(data_dir) and car_key == "deepal-s05"
    page = PAGE.replace("Deepal S05", html.escape(car_name))
    page = page.replace("<!--lab-->", CODES_LINK + REPLAY_LINK + LAB_LINK if lab else "")
    if data_dir:
        page = page.replace('id="tabbar" hidden', 'id="tabbar"')
    icon = []  # drawn on the first request, then kept
    wifi_info = WifiInfo() if local else None
    if ir_path is None and data_dir:
        ir_path = os.path.join(data_dir, CELL_IR_FILE)

    class Handler(BaseHTTPRequestHandler):
        def send_body(self, body, ctype, extra=(), status=200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            if not password:
                return True
            got = self.headers.get("Authorization", "")
            if got.startswith("Basic "):
                try:
                    user_pw = base64.b64decode(got[6:]).decode("utf-8")
                except ValueError:
                    user_pw = ""
                if hmac.compare_digest(user_pw.partition(":")[2].encode(),
                                       password.encode()):
                    return True
            self.send_response(401)
            self.send_header("WWW-Authenticate",
                             'Basic realm="deepal-obd", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if not self.authorized():
                return
            # a custom header makes a browser ask first (CORS preflight),
            # so another web page cannot post here behind the owner's back
            if not local or path not in ("/wifi", "/mark") or \
                    self.headers.get("X-Requested-With") != "deepal" or \
                    (path == "/mark" and not data_dir):
                self.send_error(404)
                return
            try:
                size = min(int(self.headers.get("Content-Length") or 0), 4096)
                req = json.loads(self.rfile.read(size) or b"{}")
            except ValueError:
                req = {}
            if not isinstance(req, dict):
                req = {}
            if path == "/mark" and ("plan" in req or "cancel" in req):
                import time as _time
                from . import marks
                now = _time.time()
                try:
                    if "plan" in req:
                        phone = float(req.get("phone") or now)
                        reply = marks.start_plan(data_dir, int(req["plan"]),
                                                 now - phone, now)
                    else:
                        marks.cancel_plan(data_dir, now)
                        reply = {}
                except (IndexError, TypeError, ValueError, OSError):
                    reply = {"error": 1}
                self.send_body(json.dumps(reply, ensure_ascii=False)
                               .encode("utf-8"),
                               "application/json; charset=utf-8")
                return
            if path == "/mark" and ("prepare" in req or "restore" in req):
                from . import marks
                reply = {}
                try:
                    if "prepare" in req:
                        _, _, headers = marks.TESTS[int(req["prepare"])]
                        reply["n"] = marks.prepare(data_dir, headers)
                        reply["wait"] = marks.step_wait(data_dir)
                    else:
                        marks.restore(data_dir)
                except (IndexError, TypeError, ValueError, OSError):
                    reply["error"] = 1
                self.send_body(json.dumps(reply).encode("utf-8"),
                               "application/json; charset=utf-8")
                return
            if path == "/mark":
                from . import marks
                event = str(req.get("event") or "").strip()
                if not event:
                    self.send_error(400)
                    return
                stamp = marks.add(data_dir, event)
                self.send_body(json.dumps({"time": stamp}).encode("utf-8"),
                               "application/json; charset=utf-8")
                return

            def later(fn):
                def go():
                    import time
                    time.sleep(1.5)
                    try:
                        fn()
                    except Exception:
                        traceback.print_exc()
                threading.Thread(target=go, daemon=True).start()
            reply = wifi_change(req, later)
            self.send_body(json.dumps(reply, ensure_ascii=False)
                           .encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path not in PUBLIC and not self.authorized():
                return
            if path.startswith("/data"):
                body = poller.json()
                extra = {}
                sync = vps_state(data_dir) if data_dir else None
                if sync:
                    extra["vps"] = sync
                net = wifi_info.get() if wifi_info else None
                if net:
                    extra["wifi"] = net
                if extra:
                    d = json.loads(body)
                    d.update(extra)
                    body = json.dumps(d, ensure_ascii=False)
                self.send_body(body.encode("utf-8"),
                               "application/json; charset=utf-8")
            elif path == "/ir":
                self.send_body(json.dumps(read_cell_ir(ir_path),
                                          ensure_ascii=False).encode("utf-8"),
                               "application/json; charset=utf-8")
            elif path in ("/", "/index.html"):
                self.send_body(page.encode("utf-8"),
                               "text/html; charset=utf-8")
            elif path == "/manifest.webmanifest":
                self.send_body(ui.manifest(car_name).encode("utf-8"),
                               "application/manifest+json")
            elif path in ICON_PATHS:
                if not icon:
                    icon.append(ui.icon_png())
                self.send_body(icon[0], "image/png")
            elif data_dir and path == "/tools":
                self.html(tools_page(local, lab))
            elif lab and path in ("/codes", "/codes.json"):
                from . import codes, codes_page
                data = codes.snapshot(data_dir)
                if path == "/codes.json":
                    self.send_body(json.dumps(data, ensure_ascii=False, allow_nan=False).encode(),
                                   "application/json; charset=utf-8")
                else:
                    self.html(codes_page.render(data))
            elif lab and path == "/replay":
                from . import replay_page
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                body, status = replay_page.page(data_dir, query.get("day", [None])[0])
                self.html(body, status)
            elif lab and path == "/lab":
                from . import roadlab_page
                self.html(roadlab_page.page(data_dir))
            elif local and path == "/wifi":
                self.html(ui.shell("WiFi ของ Pi", WIFI_BODY, back="/tools",
                                   active="tools", css=WIFI_CSS,
                                   sub="ดู เพิ่ม ลบ และเรียงลำดับ"))
            elif local and data_dir and path == "/mark.plan":
                from . import marks
                self.send_body(json.dumps(marks.current_plan(data_dir) or {},
                                          ensure_ascii=False).encode("utf-8"),
                               "application/json; charset=utf-8")
            elif local and data_dir and path == "/mark.wait":
                from . import marks
                self.send_body(str(marks.step_wait(data_dir)).encode(),
                               "text/plain; charset=utf-8")
            elif local and data_dir and path == "/mark.txt":
                from . import marks
                self.send_body(marks.report(data_dir).encode("utf-8"),
                               "text/plain; charset=utf-8")
            elif local and data_dir and path == "/mark":
                self.html(ui.shell("ทดสอบสวิตช์", mark_page(data_dir), back="/tools",
                                   active="tools", css=MARK_CSS,
                                   sub="กดตอนทำสิ่งนั้นกับรถ"))
            elif local and path == "/wifi.json":
                self.send_body(json.dumps(wifi_status(), ensure_ascii=False)
                               .encode("utf-8"),
                               "application/json; charset=utf-8")
            elif data_dir and path == "/digest":
                from . import survey
                query = urllib.parse.urlparse(self.path).query
                q = urllib.parse.parse_qs(query)
                if "sent" in q:
                    survey.mark_sent(data_dir, q["sent"][0])
                    self.send_body(b"ok", "text/plain; charset=utf-8")
                    return
                text, sent = digest_page(data_dir, query)
                if "dl" in q:
                    self.send_body(text.encode("utf-8"),
                                   "application/octet-stream", [(
                                       "Content-Disposition",
                                       "attachment; filename=%s"
                                       % survey.DIGEST_FILE)])
                    return
                self.html(text_page(
                    "สรุปผลสำรวจ", text,
                    "/digest?dl=1" + ("&all=1" if "all" in q else ""), sent,
                    '<a class="btn plain" href="/digest?all=1">ดูทั้งหมด</a>',
                    back="/tools"))
            elif data_dir and path in ("/files", "/files/"):
                self.html(files_page(data_dir))
            elif data_dir and path.startswith("/view/"):
                entry = self.entry(path[len("/view/"):])
                if entry:
                    self.html(view_page(data_dir, entry))
            elif data_dir and path.startswith("/files/"):
                entry = self.entry(path[len("/files/"):])
                if not entry:
                    return
                name = entry["name"]
                with open(os.path.join(data_dir, name), "rb") as f:
                    body = f.read()
                if name.endswith(".html"):  # open saved pages in place
                    self.html(ui.inject(body.decode("utf-8", "replace"),
                                        name, back="/files",
                                        active="files"))
                    return
                query = urllib.parse.urlparse(self.path).query
                if name.endswith(".txt") and "dl" not in query:
                    # one tap to copy on a phone (plain text in Safari
                    # can only be selected line by line)
                    self.html(text_page(
                        name, body.decode("utf-8", "replace"),
                        "/files/%s?dl=1" % urllib.parse.quote(name)))
                    return
                self.send_body(body, "application/octet-stream", [
                    ("Content-Disposition",
                     "attachment; filename*=UTF-8''%s"
                     % urllib.parse.quote(name))])
            elif data_dir and path in VISUAL_PAGES:
                from . import visual
                try:
                    body = VISUAL_PAGES[path](visual, data_dir, car_key)
                except (OSError, ValueError) as e:
                    body = visual.page("อ่านไฟล์ไม่ได้", html.escape(str(e)))
                self.html(body)
            elif data_dir and path == "/trends":
                from . import report
                out = os.path.join(data_dir, "trends.html")
                try:
                    report.write_trends(
                        os.path.join(data_dir, "checkup_history.csv"),
                        os.path.join(data_dir, "health_history.csv"), out)
                except SystemExit as e:
                    self.html(ui.shell("แนวโน้มสุขภาพรถ", ui.empty(
                        html.escape(str(e)), "trend"), back=None,
                        active="trends"))
                    return
                with open(out, encoding="utf-8") as f:
                    self.html(ui.inject(f.read(), "แนวโน้มสุขภาพรถ",
                                        active="trends"))
            else:
                self.html(not_found_page(), 404)

        def html(self, text, status=200):
            self.send_body(text.encode("utf-8"), "text/html; charset=utf-8",
                           status=status)

        def entry(self, quoted):
            """The listed data file named in the path, or a 404 page."""
            name = urllib.parse.unquote(quoted)
            for e in datafiles.entries(data_dir):
                if e["name"] == name:
                    return e
            self.html(not_found_page(), 404)
            return None

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)


def serve(elm, signals, arrays, capacity, host="127.0.0.1", port=8000,
          interval=2.0, csv_path=None, rules=None, notifier=None,
          car_name="Deepal S05", info=None, vehicle=None,
          ir_path=CELL_IR_FILE, baselines=None, dc_price=7.5):
    csv_log = snapshot.CsvLog(csv_path) if csv_path else None
    poller = Poller(elm, signals, arrays, capacity, interval, csv_log,
                    rules, notifier, info, vehicle, baselines, dc_price)
    server = make_server(poller, host, port, car_name=car_name,
                         ir_path=ir_path)
    poller.start()
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    print("เปิดเบราว์เซอร์ไปที่ http://%s:%d  กด Ctrl+C เพื่อหยุด" % (
        shown, port))
    if host == "0.0.0.0":
        print("ดูจากมือถือในวง WiFi เดียวกันได้ที่ http://<IP ของโน้ตบุ๊ก>:%d"
              % port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nหยุดแล้ว")
    finally:
        poller.stop.set()
        poller.join(timeout=interval + 5)
        server.server_close()
        if csv_log:
            csv_log.__exit__()


HOME_CSS = """
:root { --mid:#e8edf2; --low:#2f6fdb; --high:#e8590c; --on-bad:#ffffff;
  --seg:#e4e9ef; }
@media (prefers-color-scheme: dark) { :root { --mid:#1e2833; --low:#60a5fa;
  --high:#fb923c; --on-bad:#ffffff; --seg:#18202a; } }
#status.err { color:var(--bad); font-weight:600; }
.alerts { display:grid; gap:8px; } .alerts:empty { display:none; }
.alert { display:flex; gap:10px; align-items:flex-start; border-radius:14px;
  padding:12px 14px; background:var(--warnbg); font-size:.92rem; }
.alert::before { content:"!"; flex:none; display:grid; place-items:center;
  width:22px; height:22px; border-radius:50%; background:var(--warn);
  color:#fff; font-weight:800; font-size:.8rem; }
.alert.crit { background:var(--badbg); font-weight:600; }
.alert.crit::before { background:var(--bad); }
.hero { --energy:#6bf1cc; --sub:#b9d9da; color:#fff; border:0;
  background:radial-gradient(ellipse at 0% 0%,#155958 0,transparent 70%),
    linear-gradient(110deg,#0a373c,#102536);
  padding:18px; border-radius:22px; display:grid;
  grid-template-columns:minmax(100px, .85fr) minmax(0, 1fr);
  align-items:center; gap:16px; }
.ring { position:relative; width:100%; max-width:150px; justify-self:center; }
.ring svg { width:100%; transform:rotate(-90deg); display:block; }
.ring circle { fill:none; stroke-width:8; }
.ring .ticks { stroke:var(--sub); opacity:.55; stroke-width:3; }
.ring .trk { stroke:rgba(255,255,255,.14); }
.ring .arc { stroke:var(--energy); stroke-linecap:round; }
.ring .rv { position:absolute; inset:0; display:grid; place-content:center;
  text-align:center; line-height:1.2; }
.ring .rv b { font-size:clamp(1.45rem,7vw,2rem); letter-spacing:-.03em;
  font-variant-numeric:tabular-nums; }
.ring .rv small { color:var(--sub); font-size:.78rem; font-weight:600; }
.flow { display:grid; gap:2px; min-width:0; }
.flow .power { font-size:clamp(1.6rem,7vw,2.3rem); letter-spacing:-.03em;
  line-height:1.3; font-weight:700; }
.flow small, .hm span, .hm small { color:var(--sub); }
.flow .power small { font-size:.88rem; font-weight:500; letter-spacing:0; }
#direction { color:var(--energy); font-size:.92rem; font-weight:600; }
#current { font-size:.87rem; }
.hm { display:grid; grid-column:1/-1; grid-template-columns:1fr 1.25fr 1fr;
  border-top:1px solid #ffffff30; padding-top:14px; text-align:center; }
.hm div + div { border-left:1px solid #ffffff30; }
.hm span { display:block; font-size:.8rem; }
.hm b { font-size:1.08rem; font-weight:600; white-space:nowrap; }
.hm b small { font-size:.77rem; font-weight:500; margin-left:3px; }
@media (min-width:780px) {
  .hero { grid-template-columns:160px minmax(160px,1fr) 2.5fr; padding:20px 24px; }
  .hm { grid-column:auto; padding-top:0; border-top:none; border-left:1px solid #ffffff30; }
  .hm b { font-size:1.4rem; }
}
@media (max-width:359px) {
  .hero { padding:14px 10px; gap:12px; }
  .hm b { font-size:.95rem; }
}
#sync { font-size:.8rem; color:var(--muted); overflow-wrap:anywhere; }
#sync:empty, .summary:empty, .s:empty { display:none; }
.summary { display:grid; gap:10px; grid-template-columns:repeat(2,minmax(0,1fr)); }
.stat { background:var(--surface); border:1px solid var(--line);
  border-radius:16px; padding:12px 14px; min-width:0; box-shadow:var(--shadow); }
.k { font-size:.82rem; color:var(--muted); }
.v { font-size:1.36rem; font-weight:700; font-variant-numeric:tabular-nums;
  line-height:1.4; letter-spacing:-.02em; }
.v small { font-size:.8rem; font-weight:500; color:var(--muted); }
.s { font-size:.79rem; color:var(--muted); overflow-wrap:anywhere; }
@media (min-width:780px) {
  .summary { grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); }
}
.lab-section { display:grid; overflow:hidden; border-radius:var(--radius);
  background:var(--surface); box-shadow:var(--shadow); }
.lab-section:empty, .lab-section:has(> [hidden]:only-child) { display:none; }
.lab-section .lab-link { background:var(--accent-soft); color:var(--accent); }
.lab-section .badge { background:var(--surface); color:var(--accent); }
#discovery { font-size:.86rem; padding:12px 16px; }
#discoveryMatches p { margin:8px 0; line-height:1.55; overflow-wrap:anywhere; }
#discovery summary { font-weight:600; color:var(--accent); padding:6px 0; }
.stat.bad { background:var(--badbg); border-color:transparent; }
.stat.bad .v { color:var(--bad); }
.tabs { display:grid; grid-template-columns:repeat(4,minmax(0,1fr));
  gap:3px; padding:4px; background:var(--seg); border-radius:14px; }
.tabs button { min-height:44px; font:inherit; font-size:.86rem; font-weight:600;
  padding:8px 0; border:0; border-radius:11px; background:none;
  color:var(--muted); cursor:pointer; white-space:nowrap; }
.tabs button.on { background:var(--surface); color:var(--ink);
  box-shadow:0 1px 3px rgba(16,24,40,.14); }
.tabs button:focus-visible { outline:2px solid var(--accent); outline-offset:-2px; }
.panel { display:grid; grid-template-columns:minmax(0,1fr); gap:12px; }
.panel h2 { margin:0; }
#cellsBody, #irBody { display:grid; gap:12px; min-width:0; }
.meta { font-size:.86rem; color:var(--muted); }
.meta b { color:var(--ink); font-weight:700; }
.meta .bad { color:var(--bad); font-weight:700; }
.cells { display:grid; grid-template-columns:repeat(12,minmax(0,1fr)); gap:4px; }
.cell { border-radius:7px; padding:5px 0 4px; text-align:center;
  background:var(--mid); font:600 .74rem/1.15 ui-monospace,"SF Mono",Menlo,
  Consolas,monospace; }
.cell b { display:block; font-size:.6rem; font-weight:500; opacity:.65; }
.cell.ext { box-shadow:inset 0 0 0 2px var(--ink); }
.cell.abn { background:var(--bad) !important; color:var(--on-bad); }
.cell.abn b { opacity:.9; }
.legend { display:flex; flex-wrap:wrap; gap:6px 16px; font-size:.78rem;
  color:var(--muted); }
.legend i { display:inline-block; width:12px; height:12px; border-radius:4px;
  vertical-align:-1px; margin-right:6px; }
.temps { display:grid; grid-template-columns:repeat(auto-fill,minmax(76px,1fr));
  gap:8px; }
.temp { border-radius:12px; padding:8px 10px; background:var(--mid);
  font-weight:700; font-size:1rem; font-variant-numeric:tabular-nums; }
.temp b { display:block; font-size:.68rem; font-weight:500; color:var(--muted); }
.chart { overflow-x:auto; }
.chart svg { width:100%; min-width:540px; height:auto; display:block; }
.chart text { fill:var(--muted); font:11px ui-monospace,Menlo,Consolas,monospace; }
.note { font-size:.86rem; color:var(--muted); max-width:70ch; margin:0; }
.note code { font-size:.8rem; }
.facts { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr));
  column-gap:20px; margin:0; }
.facts div { padding:10px 0; border-bottom:1px solid var(--line); }
.facts dt { font-size:.78rem; color:var(--muted); }
.facts dd { margin:0; font-weight:600; font-size:.95rem; overflow-wrap:anywhere; }
.dc { position:relative; overflow:hidden; background:var(--surface);
  border:1px solid var(--line); border-radius:var(--radius); padding:16px 16px 16px 21px;
  box-shadow:var(--shadow); }
.dc::before { content:""; position:absolute; left:0; top:0; bottom:0; width:5px;
  background:var(--accent); }
.dc.station::before, .dc.battery_hot::before, .dc.soft::before { background:var(--bad); }
.dc .big { display:flex; gap:24px; flex-wrap:wrap; margin-top:6px;
  font-size:1.6rem; font-weight:800; font-variant-numeric:tabular-nums; }
.dc .big small { display:block; font-size:.78rem; font-weight:500;
  color:var(--muted); }
.dc p { margin:8px 0 0; }
@media (max-width:660px) { .cells { grid-template-columns:repeat(6,minmax(0,1fr)); } }
@media (max-width:359px) { .cells { grid-template-columns:repeat(5,minmax(0,1fr)); } }
"""

HOME_BODY = """<main class="page">
<div class="alerts" id="alerts"></div>
<section id="dcCard" class="dc" hidden></section>
<section id="tyreCard" class="dc" hidden></section>
<section class="card hero">
<div class="ring">
<svg viewBox="0 0 120 120" aria-hidden="true">
<circle class="trk" cx="60" cy="60" r="52"/>
<circle class="arc" id="socArc" cx="60" cy="60" r="52" stroke-dasharray="0 400"/>
<circle class="ticks" cx="60" cy="60" r="43" stroke-dasharray="0.85 5.905"/>
</svg>
<div class="rv"><b><span id="socVal">–</span>%</b><small>SOC</small></div>
</div>
<div class="flow"><span id="direction">กำลังไฟแบตเตอรี่</span>
<div class="power"><span id="power">–</span> <small>kW</small></div>
<small id="current"></small></div>
<div class="hm" id="hero"></div>
</section>
<div id="sync"></div>
<div class="lab-section"><!--lab--><section id="discovery" hidden>
<div id="discoveryStatus"></div>
<details id="discoveryMore" hidden><summary id="matchCount"></summary>
<div id="discoveryMatches"></div></details>
</section></div>
<div class="summary" id="summary"></div>
<nav class="tabs" role="tablist" aria-label="รายละเอียด">
<button role="tab" data-tab="cells" class="on">เซลล์</button>
<button role="tab" data-tab="temps">อุณหภูมิ</button>
<button role="tab" data-tab="ir">IR เซลล์</button>
<button role="tab" data-tab="pack">แพ็ก</button>
</nav>
<section class="card panel" role="tabpanel" id="tab-cells">
<h2>แรงดันรายเซลล์</h2>
<div id="cellsBody" hidden>
<div class="meta" id="cellsMeta"></div>
<div class="cells" id="cells"></div>
<div class="legend" id="cellsLegend"></div>
<div class="chart"><svg id="bars" viewBox="0 0 1100 170" role="img" aria-label="ส่วนต่างของแต่ละเซลล์จากค่าเฉลี่ย"></svg></div>
</div>
<p class="note" id="cellsNote">รอข้อมูลแรงดันรายเซลล์</p>
</section>
<section class="card panel" role="tabpanel" id="tab-temps" hidden>
<h2>อุณหภูมิแบต</h2>
<div class="meta" id="tempsMeta"></div>
<div class="temps" id="temps"></div>
<p class="note" id="tempsNote">รอข้อมูลอุณหภูมิรายจุด</p>
</section>
<section class="card panel" role="tabpanel" id="tab-ir" hidden>
<h2>ความต้านทานภายใน (IR) รายเซลล์</h2>
<div id="irBody"></div>
<p class="note">เปรียบเทียบความต้านทานกับเซลล์อื่นที่ระดับแบตและอุณหภูมิใกล้กัน ควรดูแนวโน้มจากการวัดหลายครั้ง</p>
</section>
<section class="card panel" role="tabpanel" id="tab-pack" hidden>
<h2>ข้อมูลแพ็กและ BMS</h2>
<dl class="facts" id="facts"></dl>
<p class="note">แรงดัน/ความจุพิกัดเป็นค่าประมาณจากจำนวนเซลล์ × แรงดันระบุของเซลล์ ไม่ใช่ค่าที่ BMS รายงาน</p>
</section>
</main>
"""

PAGE = ui.document("Deepal S05 · แบตเตอรี่", ui.appbar(
    "Deepal S05", '<span id="status">กำลังเชื่อมต่อ...</span>',
    right='<span class="chip" id="live" role="status">รอข้อมูล</span>') + HOME_BODY +
    ui.tabbar("home", hidden=True, ident="tabbar") + r"""<script>
var css = getComputedStyle(document.documentElement);
function tok(n) { return css.getPropertyValue(n).trim(); }
function rgb(h) { h = h.replace('#',''); return [0,2,4].map(function(p){ return parseInt(h.substr(p,2),16); }); }
function mix(a,b,t) { var A=rgb(a),B=rgb(b); return 'rgb('+A.map(function(v,i){ return Math.round(v+(B[i]-v)*t); }).join(',')+')'; }
function f(v,d) { return Number.isFinite(v) ? v.toFixed(d) : '–'; }
function readings(a) { return Array.isArray(a) && a.length && a.every(Number.isFinite) ? a : null; }
function esc(t) { var e = document.createElement('div'); e.textContent = t; return e.innerHTML; }
function stat(k,v,u,s,bad) { return '<div class="stat'+(bad?' bad':'')+'"><div class="k">'+k+'</div><div class="v">'+v+' <small>'+u+'</small></div><div class="s">'+(s||'')+'</div></div>'; }
function hm(k,v,u) { return '<div><span>'+k+'</span><b>'+v+'<small>'+u+'</small></b></div>'; }
function chip(cls, text) { var c = document.getElementById('live'); c.className = 'chip' + (cls ? ' ' + cls : ''); c.textContent = text; }
var RING = 2 * Math.PI * 52;
function median(a) { var b = a.filter(function(x){ return typeof x==='number'; }).sort(function(x,y){ return x-y; }); var n=b.length; return n ? (n%2 ? b[(n-1)/2] : (b[n/2-1]+b[n/2])/2) : null; }

var last = {}, ir = null, tab = 'cells';
try { tab = localStorage.getItem('tab') || 'cells'; } catch (e) {}
function show(name) {
  tab = name;
  document.querySelectorAll('.tabs button').forEach(function(b){ var on = b.dataset.tab===name; b.className = on ? 'on' : ''; b.setAttribute('aria-selected', on); });
  ['cells','temps','ir','pack'].forEach(function(t){ document.getElementById('tab-'+t).hidden = t!==name; });
  try { localStorage.setItem('tab', name); } catch (e) {}
  if (name==='ir') loadIr();
}
document.querySelectorAll('.tabs button').forEach(function(b){ b.addEventListener('click', function(){ show(b.dataset.tab); }); });

function render(d) {
  last = d;
  var st = document.getElementById('status');
  var age = d.time ? (Date.now()/1000 - d.time) : null;
  if (d.error) { st.textContent = d.error; st.className = 'err'; chip('err', 'ผิดพลาด'); }
  else if (!d.time) { st.textContent = d.status || 'รอข้อมูล...'; st.className = ''; chip('', 'รอข้อมูล'); }
  else {
    var stale = age > 15 || age < -15;
    var stamp = new Date(d.time*1000);
    var shown = (stale ? stamp.toLocaleDateString('th-TH') + ' ' : '') + stamp.toLocaleTimeString('th-TH');
    st.textContent = (d.status ? d.status + ' · ' : 'อัปเดต ') + shown;
    st.className = '';
    if (age < -15) chip('err', 'ตรวจเวลา');
    else if (stale) chip('', 'ข้อมูลเก่า');
    else if (d.status && d.status.indexOf('รถหลับ') === 0) chip('', 'พัก');
    else chip('live', 'สด');
  }
  st.title = st.textContent;
  var sync = d.vps, net = d.wifi, links = [];
  if (net) links.push('WiFi ' + net.name + (net.signal != null ? ' ' + net.signal + '%' : ''));
  if (sync) {
    var messages = {partial:'ส่งข้อมูลแล้ว รอรายงานรอบใหม่', ok:'ส่งเข้า VPS แล้ว', syncing:'กำลังส่งเข้า VPS', skip:'พักการส่งผ่าน Hotspot', fail:'ส่งเข้า VPS ไม่สำเร็จ จะลองใหม่'};
    links.push((messages[sync.state] || sync.state) + ' ' + sync.time.slice(11, 16));
  }
  document.getElementById('sync').textContent = links.join(' · ');
  if (d.files) document.getElementById('tabbar').hidden = false;
  var discovery = d.discovery;
  document.getElementById('discovery').hidden = !discovery;
  if (discovery) {
    var matches = discovery.matches || [];
    document.getElementById('discoveryStatus').textContent = discovery.error ||
      'อ่านแล้ว ' + discovery.seen + ' รหัส · พบค่าที่เปลี่ยน ' + discovery.changing +
      ' รหัส · ' + (matches.length ? 'ผลเบื้องต้น ยังไม่ยืนยัน' : 'กำลังเก็บข้อมูลเทียบกัน');
    var results = matches.map(function(line){
      return '<p class="note">' + esc(line) + '</p>';
    });
    document.getElementById('discoveryMore').hidden = !results.length;
    document.getElementById('matchCount').textContent = 'ดูความสัมพันธ์ที่พบ ' + results.length + ' รายการ';
    document.getElementById('discoveryMatches').innerHTML = results.join('');
  }
  document.getElementById('alerts').innerHTML = (d.alerts||[]).map(function(a){
    return '<div class="alert'+(a.level>=3?' crit':'')+'">'+esc(a.text)+'</div>';
  }).join('');
  var v = d.values || {}, info = d.info || {};
  var cells = readings((d.arrays||{}).cells), temps = readings((d.arrays||{}).temps);
  var abnMv = info.abnormal_mv || 30;
  var hi = cells ? Math.max.apply(null, cells) : v.cell_v_max;
  var lo = cells ? Math.min.apply(null, cells) : v.cell_v_min;
  var delta = cells ? (hi - lo) * 1000 : v.cell_delta_mv;
  var highCell = cells ? cells.indexOf(hi) + 1 : null;
  var lowCell = cells ? cells.indexOf(lo) + 1 : null;
  var mean = cells ? cells.reduce(function(a,b){return a+b;},0)/cells.length : null;
  var abn = cells ? cells.map(function(c,i){ return Math.abs(c-mean)*1000 > abnMv ? i : -1; }).filter(function(i){ return i>=0; }) : [];
  var soc = Number.isFinite(v.soc) && v.soc >= 0 && v.soc <= 100 ? v.soc : null, arc = document.getElementById('socArc');
  document.getElementById('socVal').textContent = f(soc, Number.isInteger(soc) ? 0 : 1);
  arc.setAttribute('stroke-dasharray', ((soc || 0) / 100 * RING).toFixed(1) + ' 400');
  arc.style.opacity = soc ? 1 : 0;
  arc.style.stroke = soc !== null && soc < 15 ? '#ff9388' : soc !== null && soc < 30 ? '#ffd070' : '';
  var power = v.pack_power_kw;
  document.getElementById('direction').textContent =
    power < 0 ? 'กำลังรับเข้า' : power > 0 ? 'กำลังจ่ายออก' : 'กำลังไฟแบตเตอรี่';
  document.getElementById('power').textContent = f(Number.isFinite(power) ? Math.abs(power) : null, 2);
  document.getElementById('current').textContent = 'กระแส ' + f(v.pack_current, 1) + ' A';
  var tempRange = [v.batt_temp_min, v.batt_temp_max].filter(Number.isFinite)
    .map(function(t){ return f(t, 0); }).join('–') || '–';
  document.getElementById('hero').innerHTML = hm('แรงดันแพ็ก', f(v.pack_voltage,1), 'V') +
    hm('อุณหภูมิแบต', tempRange, '°C') + hm('แบต 12V', f(v.aux_12v,2), 'V');
  var html = stat('เซลล์สูงสุด', f(hi,3), 'V', cells ? 'เซลล์ #'+highCell : '') +
    stat('เซลล์ต่ำสุด', f(lo,3), 'V', cells ? 'เซลล์ #'+lowCell : '') +
    stat('ส่วนต่าง', f(delta,1), 'mV', abn.length ? 'เกินเกณฑ์ '+abn.length+' เซลล์' : '', abn.length>0);
  if (Number.isFinite(v.soh)) html += stat('สุขภาพแบต', f(v.soh,1), '%', 'SOH');
  if (Number.isFinite(v.motor_rpm)) html += stat('ความเร็วโดยประมาณ', f(v.speed_kmh,0), 'กม./ชม.', f(v.motor_rpm,0)+' รอบ/นาที');
  if (Number.isFinite(v.motor_temp)) html += stat('มอเตอร์', f(v.motor_temp,0), '°C', 'อินเวอร์เตอร์ '+f(v.inverter_temp,0)+' °C (ทดลอง)', v.motor_temp > 110 || v.inverter_temp > 85);
  if (Number.isFinite(v.motor_torque)) html += stat('แรงบิดโดยประมาณ', f(v.motor_torque,0), 'Nm', 'ยังไม่ยืนยัน');
  if (Number.isFinite(v.insulation_ohm_per_v)) html += stat('ฉนวน', f(v.insulation_ohm_per_v,0), 'Ω/V', f(v.insulation_kohm,0)+' kΩ', v.insulation_ohm_per_v < 500);
  (d.custom||[]).forEach(function(k){ if (k==='insulation_kohm') return; var l = (d.labels||{})[k]||[k,'']; html += stat(esc(l[0]), f(v[k],1), esc(l[1]), (d.errors||{})[k] ? 'ไม่ตอบ' : ''); });
  document.getElementById('summary').innerHTML = html;

  document.getElementById('cellsBody').hidden = !cells;
  document.getElementById('cellsNote').hidden = !!cells;
  document.getElementById('cellsNote').textContent = (d.errors||{}).cells
    ? 'อ่านแรงดันเซลล์ไม่ครบ จะแสดงแผนผังเมื่อได้ข้อมูลครบชุด' : 'รอข้อมูลแรงดันรายเซลล์';
  if (cells) {
    var box = document.getElementById('cells');
    if (box.children.length !== cells.length) {
      box.innerHTML = cells.map(function(_,i){ return '<div class="cell"><b>'+(i+1)+'</b><span></span></div>'; }).join('');
    }
    cells.forEach(function(c,i){
      var el = box.children[i], dv = (c-mean)*1000, t = Math.max(-1,Math.min(1,dv/5));
      el.style.background = t<0 ? mix(tok('--mid'),tok('--low'),-t*.85) : mix(tok('--mid'),tok('--high'),t*.85);
      el.lastChild.textContent = c.toFixed(3);
      el.title = 'เซลล์ #'+(i+1)+' '+c.toFixed(3)+' V ('+(dv>=0?'+':'')+dv.toFixed(1)+' mV จากค่าเฉลี่ย)';
      el.className = 'cell' + (i+1===highCell || i+1===lowCell ? ' ext' : '') + (abn.indexOf(i)>=0 ? ' abn' : '');
    });
    document.getElementById('cellsMeta').innerHTML = '<b>'+cells.length+'</b> เซลล์ · เฉลี่ย <b>'+mean.toFixed(3)+'</b> V · สูงสุด #'+highCell+' <b>'+f(hi,3)+'</b> · ต่ำสุด #'+lowCell+' <b>'+f(lo,3)+'</b> · ส่วนต่าง <b>'+f(delta,1)+'</b> mV' +
      (abn.length ? ' · <span class="bad">ผิดปกติ '+abn.length+' เซลล์: '+abn.map(function(i){ return '#'+(i+1); }).join(', ')+'</span>' : '') +
      (v.soc >= 95 && info.cell_nominal_v && info.cell_nominal_v < 3.3 ? '<br>SOC ใกล้เต็ม: แบต LFP แรงดันชันมากช่วงนี้ เซลล์จะดูห่างกันกว่าปกติ (โดยเฉพาะตอนเพิ่งชาร์จ) ให้ดูเทียบหลังพักรถ และดูว่าเซลล์ชุดเดิมต่ำซ้ำทุกครั้งหรือไม่' : '');
    document.getElementById('cellsLegend').innerHTML =
      '<span><i style="background:'+mix(tok('--mid'),tok('--low'),.85)+'"></i>ต่ำกว่าค่าเฉลี่ย</span>' +
      '<span><i style="background:'+mix(tok('--mid'),tok('--high'),.85)+'"></i>สูงกว่าค่าเฉลี่ย</span>' +
      '<span><i style="box-shadow:inset 0 0 0 2px '+tok('--ink')+'"></i>สูงสุด/ต่ำสุด</span>' +
      '<span><i style="background:'+tok('--bad')+'"></i>ผิดปกติ (ห่างค่าเฉลี่ยเกิน '+abnMv+' mV)</span>';
    bars(cells.map(function(c){ return (c-mean)*1000; }), highCell-1, lowCell-1, abn);
  }
  document.getElementById('temps').hidden = !temps;
  document.getElementById('tempsNote').hidden = !!temps;
  document.getElementById('tempsNote').textContent = (d.errors||{}).temps
    ? 'อ่านอุณหภูมิไม่ครบ จะแสดงแผนผังเมื่อได้ข้อมูลครบชุด' : 'รอข้อมูลอุณหภูมิรายจุด';
  document.getElementById('tempsMeta').innerHTML = 'ต่ำสุด <b>'+f(v.batt_temp_min,1)+'</b> °C · สูงสุด <b>'+f(v.batt_temp_max,1)+'</b> °C · ต่างกัน <b>'+f(v.temp_delta_c,1)+'</b> °C';
  if (temps) {
    var tmin = Math.min.apply(null,temps), tmax = Math.max.apply(null,temps);
    document.getElementById('temps').innerHTML = temps.map(function(t,i){
      var k = tmax>tmin ? (t-tmin)/(tmax-tmin) : 0;
      return '<div class="temp" style="background:'+mix(tok('--mid'),tok('--high'),.15+k*.6)+'"><b>T'+(i+1)+(t===tmax&&tmax>tmin?' · สูงสุด':t===tmin&&tmax>tmin?' · ต่ำสุด':'')+'</b>'+t.toFixed(1)+'°</div>';
    }).join('');
  }
  renderPack(v, info, cells);
  renderDc(Number.isFinite(v.pack_current) ? d.dc : null);
  renderTyres(Number.isFinite(v.motor_rpm) ? d.tyres : null);
}

function renderTyres(t) {
  var box = document.getElementById('tyreCard');
  box.hidden = !t;
  if (!t) return;
  box.className = 'dc ' + t.state;
  var html = '<b>🛞 ลมยาง (เทียบความเร็ว 4 ล้อ)</b><p>'+esc(t.text)+'</p>';
  if (t.dev) html += '<div class="big">'+t.dev.map(function(d,i){ return '<div>'+(d>=0?'+':'')+d.toFixed(2)+'%<small>'+esc(t.wheels[i])+'</small></div>'; }).join('')+'</div>';
  box.innerHTML = html + '<p class="note">+ = ล้อหมุนเร็วขึ้น (ลมอ่อน) · เตือนเมื่อเกิน +'+t.warn_pct+'% · ทดลอง ยังไม่เคยเจอยางอ่อนจริง · เติมลมแล้วพิมพ์ obd tyres reset</p>';
}

function renderDc(dc) {
  var box = document.getElementById('dcCard');
  box.hidden = !dc;
  if (!dc) return;
  box.className = 'dc ' + dc.state;
  var eta = dc.reached ? 'ถึง '+dc.target+'% แล้ว' : (dc.eta_min===null ? 'ยังประเมินไม่ได้' : 'ถึง '+dc.target+'% อีก ~'+Math.round(dc.eta_min)+' นาที');
  box.innerHTML = '<b>⚡ ชาร์จเร็ว DC</b><div class="big"><div>'+f(dc.supply_kw,1)+' kW<small>ตู้จ่ายตอนนี้</small></div><div>'+f(dc.avg_kw,1)+' kW<small>เฉลี่ย 2 นาที</small></div></div>'+
    '<p>'+esc(dc.text)+'</p><p>'+eta+' · ชาร์จแล้ว '+f(dc.kwh,1)+' kWh ≈ <b>'+f(dc.baht,0)+'</b> บาท (ที่ '+f(dc.price,2)+' บาท/kWh)</p>'+
    '<p class="note">เวลาประเมินจากกำลังเฉลี่ย 2 นาทีล่าสุด จริงจะนานกว่านี้เมื่อ SOC สูงเพราะกำลังลดลง</p>';
}

function renderPack(v, info, cells) {
  var b = info.bms || {}, rows = [['รถ', info.car], ['ความจุที่ตั้งไว้', f(info.capacity_kwh,2)+' kWh']];
  if (cells) {
    rows.push(['จำนวนเซลล์', cells.length]);
    if (info.cell_nominal_v && info.capacity_kwh) {
      var rv = cells.length*info.cell_nominal_v;
      rows.push(['แรงดันพิกัด (ประมาณ)', rv.toFixed(1)+' V ('+cells.length+' × '+info.cell_nominal_v+' V)']);
      rows.push(['ความจุพิกัด (ประมาณ)', (info.capacity_kwh*1000/rv).toFixed(1)+' Ah']);
    }
  }
  rows.push(['แรงดันแพ็กตอนนี้', f(v.pack_voltage,1)+' V']);
  if (Number.isFinite(v.soh)) rows.push(['SOH', f(v.soh,1)+' %']);
  if (Number.isFinite(v.insulation_kohm)) rows.push(['ความต้านทานฉนวน', f(v.insulation_kohm,0)+' kΩ ('+f(v.insulation_ohm_per_v,0)+' Ω/V)']);
  [['part_number','รหัสชิ้นส่วน BMS'],['supplier','ผู้ผลิต BMS'],['system_name','ชื่อระบบ'],['hw_number','เลขฮาร์ดแวร์'],['hw_version','เวอร์ชันฮาร์ดแวร์'],['sw_version','เวอร์ชันซอฟต์แวร์']].forEach(function(r){ if (b[r[0]]) rows.push([r[1], b[r[0]]]); });
  if (!b.part_number) rows.push(['รหัส BMS', 'ยังอ่านไม่ได้']);
  document.getElementById('facts').innerHTML = rows.map(function(r){ return '<div><dt>'+esc(r[0])+'</dt><dd>'+esc(String(r[1]===undefined?'-':r[1]))+'</dd></div>'; }).join('');
}

function loadIr() {
  fetch('/ir', {cache:'no-store'}).then(function(r){ return r.json(); }).then(function(d){ ir = d; renderIr(); }).catch(function(){ ir = {}; renderIr(); });
}
function renderIr() {
  var body = document.getElementById('irBody'), cells = (ir||{}).cells;
  if (!Array.isArray(cells) || !cells.length) { body.innerHTML = '<p class="note">ยังไม่มีผลวัด IR รายเซลล์</p>'; return; }
  var med = median(cells);
  var high = cells.map(function(c,i){ return typeof c==='number' && med && c > med*1.5 ? i : -1; }).filter(function(i){ return i>=0; });
  var html = '<div class="meta">วัดเมื่อ <b>'+esc(String(ir.time||'-').replace('T',' '))+'</b> · IR แพ็ก <b>'+f(ir.pack_mohm,0)+'</b> mΩ (R² '+f(ir.r2,2)+') · มัธยฐานรายเซลล์ <b>'+f(med,2)+'</b> mΩ' +
    (high.length ? ' · <span class="bad">สูงผิดปกติ '+high.length+' เซลล์: '+high.map(function(i){ return '#'+(i+1); }).join(', ')+'</span>' : '') + '</div><div class="cells">';
  cells.forEach(function(c,i){
    var t = typeof c==='number' && med ? Math.max(-1,Math.min(1,(c-med)/med*2)) : 0;
    var bg = t<0 ? mix(tok('--mid'),tok('--low'),-t*.7) : mix(tok('--mid'),tok('--high'),t*.85);
    html += '<div class="cell'+(high.indexOf(i)>=0?' abn':'')+'" style="background:'+bg+'" title="เซลล์ #'+(i+1)+'"><b>'+(i+1)+'</b>'+f(c,2)+'</div>';
  });
  body.innerHTML = html + '</div><div class="legend"><span><i style="background:'+tok('--bad')+'"></i>สูงกว่ามัธยฐานเกิน 1.5 เท่า</span><span>หน่วย mΩ</span></div>';
}

function bars(dev, max, min, abn) {
  var W=1100,H=170,L=40,R=8,T=10,B=24,n=dev.length;
  var lim = Math.max(3, Math.ceil(Math.max.apply(null, dev.map(Math.abs))));
  var ih=H-T-B, bw=(W-L-R)/n, out='';
  function y(v){ return T+ih/2-(v/lim)*(ih/2); }
  [-lim,0,lim].forEach(function(g){
    out += '<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y(g)+'" y2="'+y(g)+'" stroke="'+tok('--line')+'"/>';
    out += '<text x="'+(L-6)+'" y="'+(y(g)+4)+'" text-anchor="end">'+(g>0?'+':'')+g+'</text>';
  });
  dev.forEach(function(d,i){
    var y0=y(0), y1=y(d), fill = abn.indexOf(i)>=0 ? tok('--bad') : i===max||i===min ? tok('--ink') : (d<0 ? tok('--low') : tok('--high'));
    out += '<rect x="'+(L+i*bw+1).toFixed(1)+'" y="'+Math.min(y0,y1).toFixed(1)+'" width="'+Math.max(1,bw-2).toFixed(1)+'" height="'+Math.max(.8,Math.abs(y1-y0)).toFixed(1)+'" fill="'+fill+'"/>';
  });
  out += '<text x="'+L+'" y="'+(H-6)+'">mV จากค่าเฉลี่ย · เซลล์ 1–'+n+'</text>';
  document.getElementById('bars').innerHTML = out;
}

var polling = false, nextPoll;
function poll() {
  if (polling || document.hidden) return;
  clearTimeout(nextPoll);
  polling = true;
  var request = new AbortController();
  var timeout = setTimeout(function(){ request.abort(); }, 10000);
  fetch('/data', {cache:'no-store', signal:request.signal})
    .then(function(r){ if (!r.ok) throw new Error(); return r.json(); })
    .then(render)
    .catch(function(){
      var st = document.getElementById('status');
      st.textContent = last.time ? 'ขาดการเชื่อมต่อ · แสดงค่าล่าสุดที่บันทึกไว้' : 'ติดต่อโปรแกรมไม่ได้ กำลังลองใหม่';
      st.title = st.textContent;
      st.className = 'err';
      document.getElementById('sync').textContent = '';
      chip('err', 'ออฟไลน์');
    })
    .finally(function(){
      clearTimeout(timeout);
      polling = false;
      nextPoll = setTimeout(poll, 2000);
    });
}
document.addEventListener('visibilitychange', poll);
show(['cells','temps','ir','pack'].indexOf(tab)>=0 ? tab : 'cells');
poll();
</script>""", HOME_CSS)
