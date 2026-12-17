"""Mobile code tracker. All assets are served by the dashboard itself."""

import json
from pathlib import Path

from . import ui

TITLE = "ความคืบหน้ารายรหัส"
CSS = """
main.page { max-width:980px; gap:12px; font-variant-numeric:tabular-nums; }
[hidden] { display:none!important; }
#overview { border-radius:22px; padding:16px 18px; color:white;
  background:linear-gradient(115deg,#0d283d,#114953); }
#when,.between,.head { display:flex; align-items:center; justify-content:space-between; gap:8px; }
#when { font-size:.85rem; color:#d2ebf2; }
#when b { color:#70efd1; }
#totals { display:grid; grid-template-columns:repeat(3,1fr); margin:14px 0; }
#totals div { display:grid; text-align:center; font-size:.85rem; color:#c4dce4; }
#totals div + div { border-left:1px solid #ffffff29; }
#totals b { font-size:1.9rem; line-height:1.2; color:#fff; }
#totals div:nth-child(2) b { color:#ffd592; }
#totals div:last-child b { color:#63f0cc; }
#scan { color:#d2ebf2; font-size:.82rem; }
.track { background:var(--surface2); height:7px; border-radius:9px; overflow:hidden; }
.track i { display:block; height:100%; border-radius:9px; background:var(--tone); }
#scan .track { margin:0 0 8px; background:#ffffff24; --tone:#63f0cc; }
#hint { background:var(--warnbg); border-radius:12px; padding:10px; color:var(--warn); }
#filters { display:flex; gap:8px; }
#filters input,#filters select { padding:10px; min-height:46px; min-width:0; font:inherit;
  font-size:16px; color:var(--ink); background:var(--surface);
  border:1px solid var(--line); border-radius:13px; }
#filters input { flex:1; width:100%; }
#filters select { max-width:47%; font-weight:600; }
#cards { display:grid; gap:10px; align-items:start; min-width:0; }
#cards details { --tone:var(--muted); --soft:var(--surface2); padding:0; overflow-wrap:anywhere; }
#cards [data-state="lead"] { --tone:var(--warn); --soft:var(--warnbg); }
#cards [data-state="verified"] { --tone:var(--ok); --soft:var(--okbg); }
#cards [data-state="conflict"] { --tone:var(--bad); --soft:var(--badbg); }
#cards [data-state="testing"] { --tone:var(--accent); --soft:var(--accent-soft); }
#cards summary { padding:14px 16px; display:block; list-style:none; }
#cards summary::-webkit-details-marker { display:none; }
.head { gap:6px; }
.head strong { font-size:1.22rem; letter-spacing:.02em; }
.head .ecu { color:var(--muted); font-size:.84rem; flex:1; }
.head .pill { padding:4px 9px; border-radius:20px; font-size:.8rem;
  color:var(--tone); background:var(--soft); font-weight:600; }
.head i { width:8px; height:8px; transform:rotate(45deg); border:solid var(--muted);
  border-width:0 1.5px 1.5px 0; margin:0 3px 4px 6px; }
details[open] .head i { transform:rotate(225deg); margin:4px 3px 0 6px; }
.subject { display:block; font-size:1.03rem; margin-top:5px; }
.next { color:var(--muted); font-size:.86rem; margin-top:5px; }
.percent { font-size:.87rem; margin:8px 0 5px; }
.percent b { color:var(--tone); }
.proof { padding:12px 16px; border-top:1px solid var(--line); font-size:.89rem; }
.proof p { margin:5px 0 9px; }
.step { display:flex; justify-content:space-between; gap:8px; margin:5px 0; }
.step b { color:var(--warn); }
.step.ok b { color:var(--ok); }
#more,.iconbtn { cursor:pointer; }
@media(min-width:740px) { #cards { grid-template-columns:repeat(2,minmax(0,1fr)); } }
@media(max-width:370px) { main.page { padding:10px; } #filters input,#filters select { padding:6px; }
  #overview { padding:14px 12px; } #cards summary { padding:12px; } }
"""

BODY = """
<section id="overview">
  <div id="when"><b>Deepal S05</b><span id="last"></span></div>
  <div id="totals">
    <div><b id="count">–</b>รหัสในรายการ</div>
    <div><b id="leads">–</b>มีเบาะแส</div>
    <div><b id="verified">–</b>ยืนยันแล้ว</div>
  </div>
  <div id="scan" hidden><div class="track"><i id="scanned"></i></div>
    <div class="between"><span id="plan"></span><span id="answers"></span></div>
  </div>
</section>
<div id="hint" role="status" hidden></div>
<div id="filters">
  <input id="find" type="search" placeholder="ค้นหารหัสหรือชื่อ" aria-label="ค้นหารหัสหรือชื่อ">
  <select id="filter" aria-label="เลือกสถานะ"></select>
</div>
<div class="between muted"><span id="found" aria-live="polite"></span><span>แตะรหัสเพื่อดูหลักฐาน</span></div>
<div id="cards"></div>
<button class="btn tonal" id="more" hidden>แสดงเพิ่ม</button>
<div class="muted">เปอร์เซ็นต์บนการ์ดคือสัดส่วนที่ตรงกับสมมติฐาน การผ่านเกณฑ์เป็นเพียงเบาะแส
ต้องตรวจสอบความหมายกับรถจริงก่อนยืนยัน จำนวนที่รถตอบกลับนับจากแผนสำรวจแยกต่างหาก</div>
<noscript>เปิด JavaScript เพื่อดูสถานะรายรหัส</noscript>
"""


def render(data, demo=False):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                         allow_nan=False).replace("<", r"\u003c")
    script = Path(__file__).with_name("codes.js").read_text(encoding="utf-8")
    body = BODY + '<script type="application/json" id="initial">%s</script><script>%s</script>' % (
        payload, script)
    if demo:
        return ui.document(TITLE, '<main class="page"><h1>ความคืบหน้ารายรหัส · ข้อมูลจำลอง</h1>'
                           + body + "</main>", CSS)
    button = ('<button class="iconbtn" id="refresh" aria-label="โหลดผลล่าสุด">'
              '<svg viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" fill="none">'
              '<path d="M20 10A8 8 0 1 0 20 15M20 4v6h-6"/></svg></button>')
    return ui.shell(TITLE, body, css=CSS, right=button, back="/",
                    sub="ตรวจผลใหม่ทุกนาทีเมื่อเปิดหน้านี้")
