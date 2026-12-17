"""Offline-friendly, touch-first S05 trip player."""

import csv
from html import escape
import json
from pathlib import Path

from . import replay, ui

TITLE = "ดูทริปย้อนหลัง"
CSS = """
#picker, .frame, .split, .readings, .controls, .stats, #jumps { display:grid; gap:10px; min-width:0 }
#picker { grid-template-columns:minmax(0,1fr) minmax(0,1.35fr); }
#picker label { min-width:0; color:var(--muted); font-size:.83rem; }
#picker select, .controls select { width:100%; font:inherit; font-size:16px; font-weight:600;
  color:var(--ink); padding:7px; border:1px solid var(--line); border-radius:13px;
  min-width:0; background:var(--surface); min-height:44px; margin-top:4px; }
.frame, .split { gap:14px; align-content:start; }
.frame { font-variant-numeric:tabular-nums; }
.dash { --flow:#ffbc70; background:linear-gradient(158deg,#0c263c,#104356 72%,#0b2535);
  border-radius:22px; color:#fff; overflow:hidden; box-shadow:var(--shadow); }
.dash.return { --flow:#56efcc; }
.dash.idle { --flow:#cadde8; }
.dash small { font-size:.8rem; color:#c2dce5; }
.hud, .inline { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.hud { padding:16px 18px 0; align-items:start; }
.hud b { display:block; font-size:2.65rem; letter-spacing:-.04em; line-height:1.1; }
.hud .power { text-align:right; color:var(--flow); }
.hud .power small { color:inherit; }
.scene { display:block; width:100%; margin:-4px 0 0; }
#road { animation:road 1.1s linear infinite; }
#stream { animation:flow .85s linear infinite; }
.return #stream { animation-direction:reverse; }
.dash.stop #road, .dash.pause #stream, .dash.pause #road { animation-play-state:paused; }
.idle #stream { visibility:hidden; }
@keyframes road { to { stroke-dashoffset:58 } }
@keyframes flow { to { stroke-dashoffset:20 } }
.readings, .stats { grid-template-columns:repeat(3,minmax(0,1fr)); text-align:center; }
.readings { padding:10px 0 13px; background:#00182455; gap:0; }
.readings div + div { border-left:1px solid #ffffff29; }
.readings b, .stats b { display:block; font-size:1.18rem; letter-spacing:-.02em; }
.player button, #jumps button, #pack button { font:inherit; cursor:pointer; border:0; }
.tabs { display:flex; justify-content:space-between; gap:3px; margin-bottom:10px; }
.tabs button, .controls button { background:var(--surface2); color:var(--muted); border-radius:11px;
  font-weight:600; min-height:42px; flex:1; padding:4px; font-size:.85rem; }
.tabs button[aria-pressed=true] { background:var(--accent-soft); color:var(--accent); }
#plot { position:relative; cursor:crosshair; touch-action:pan-y; }
#trace { display:block; width:100%; height:106px; }
#needle { position:absolute; top:0; bottom:0; width:2px; background:var(--ink); pointer-events:none; }
#dot { position:absolute; width:12px; height:12px; border:2px solid var(--surface);
  transform:translate(-50%,-50%); border-radius:100%; background:var(--ink); pointer-events:none; }
#scrub { margin:0; width:100%; height:32px; cursor:pointer; accent-color:var(--accent); }
.legend { font-size:.84rem; color:var(--muted); }
#at { font-weight:700; color:var(--accent); }
.controls { grid-template-columns:1fr 1.55fr 1fr 1.4fr; gap:6px; margin-top:10px; }
.controls #play { background:var(--accent); color:var(--accent-ink); }
.controls select { padding:4px; margin:0; }
.stats { gap:4px; margin-bottom:10px; }
.stats span, #jumps span { font-size:.8rem; color:var(--muted); }
#jumps { grid-template-columns:repeat(2,minmax(0,1fr)); gap:7px; }
#jumps button { background:var(--surface2); display:grid; text-align:left; gap:3px; padding:10px;
  font-size:.86rem; color:var(--ink); border-radius:13px; }
#jumps button b { font-size:1.06rem; }
#jumps button[aria-pressed=true] { box-shadow:inset 0 0 0 2px var(--accent); background:var(--accent-soft); }
#jumps span { display:flex; justify-content:space-between; flex-wrap:wrap; }
#jumps em { font-style:normal; color:var(--accent); }
#pack { display:grid; grid-template-columns:repeat(10,minmax(0,1fr)); gap:4px; margin:14px 0; }
#pack button { border-radius:6px; padding:0; min-height:32px; font-size:.75rem; font-weight:600;
  background:var(--surface2); color:var(--ink); }
#pack button[aria-pressed=true] { outline:2px solid var(--ink); outline-offset:1px; }
#cellNow { background:var(--surface2); border-radius:12px; padding:10px; font-size:.9rem; }
#trend { margin-top:10px; font-size:.84rem; color:var(--muted); }
#bars { display:block; width:100%; height:80px; }
#follow { padding:6px 10px; font:inherit; font-weight:600; color:var(--accent);
  background:var(--accent-soft); border:0; border-radius:10px; cursor:pointer; min-height:42px; }
#stamp { font-size:.78rem; color:var(--muted); }
#player { scroll-margin-top:15px; }
.card p:last-child { margin-bottom:0; }
@media(min-width:780px) {
  #picker { max-width:540px; }
  .frame { grid-template-columns:1.06fr 1fr; align-items:start; gap:18px; }
  #player { position:sticky; top:84px; }
}
@media(max-width:370px) {
  main.page { padding-left:9px; padding-right:9px; }
  .card { padding:12px; }
  .hud b { font-size:2.15rem; }
  #pack { grid-template-columns:repeat(8,minmax(0,1fr)); }
  #picker { gap:6px; }
  #picker select { padding:3px; }
}
"""

# An original side profile with an illuminated path to the driven axle.
SCENE = """
<svg class="scene" viewBox="0 0 380 119" aria-hidden="true">
<defs>
 <linearGradient id="paint" x2="0" y2="1">
  <stop stop-color="#ffffff"/><stop offset=".42" stop-color="#d6e5f0"/>
  <stop offset=".61" stop-color="#83a5bf"/><stop offset=".92" stop-color="#587489"/>
  <stop offset="1" stop-color="#9fc4d7"/>
 </linearGradient>
 <linearGradient id="glass" x2=".65" y2="1"><stop stop-color="#527387"/><stop offset="1" stop-color="#091d2d"/></linearGradient>
 <linearGradient id="beam"><stop stop-color="#beffff" stop-opacity=".5"/><stop offset="1" stop-color="#beffff" stop-opacity="0"/></linearGradient>
 <g id="wheel"><circle r="20" fill="#071420" stroke="#172733" stroke-width="2"/>
 <circle r="14.5" fill="#374f61" stroke="#b3c9d5" stroke-width="1.5"/>
 <path d="M0-13L4-3L12-4L5 2L8 11L0 5L-8 11L-5 2L-12-4L-4-3Z" fill="#93aebe"/>
 <circle r="4" fill="#162f40" stroke="#e3edf2"/></g>
</defs>
<path d="M0 57L26 54 65 39 102 47 146 32 182 48 240 36 297 48 340 24 380 38V105H0Z" fill="#20566a"/>
<path d="M0 74L38 63 89 69 128 47 184 62 268 70 323 56 361 67 380 61V104H0Z" fill="#153c50"/>
<path d="M0 94H380V119H0Z" fill="#102d40"/><path d="M0 94H380" stroke="#418299"/>
<path id="road" d="M0 110H380" stroke="#508398" stroke-width="2" stroke-dasharray="28 30"/>
<ellipse cx="187" cy="98" rx="149" ry="6" fill="#071b29"/>
<path d="M309 53L380 43V86L309 61Z" fill="url(#beam)"/>
<path d="M54 78L55 49 121 31 261 47 321 63 319 82 304 87H80Z" fill="#0a1c2a"/>
<path d="M52 68L55 47 67 41 82 24 76 21 119 17Q145 10 192 14Q214 15 228 23L267 41
 L303 48Q322 51 325 63L328 77 320 84 303 85Q302 55 279 55Q254 55 254 85H130Q128 55 104 55
 Q80 55 79 85L58 80 51 74Z" fill="url(#paint)" stroke="#c7dce6" stroke-width="1"/>
<path d="M82 40L100 23Q141 13 192 17Q210 18 223 24L261 43 143 43Z" fill="url(#glass)" stroke="#355369"/>
<path d="M120 19L111 42M176 16L174 43M226 25L247 43" stroke="#112b3b" stroke-width="5"/>
<path d="M127 21L118 40H139L163 18M191 19L214 22 187 40H179Z" fill="#d2f6ff" opacity=".14"/>
<path d="M88 45Q189 53 303 46M130 80L244 76 299 52" stroke="#ecfbff" opacity=".75" fill="none"/>
<path d="M116 42L134 75 240 74 245 44M175 44L178 75" fill="none" stroke="#506d82"/>
<path d="M132 51H143M191 51H202" stroke="#26465a" stroke-width="2" stroke-linecap="round"/>
<path d="M221 44Q224 36 236 39L238 45Z" fill="#162d40"/>
<path d="M55 48L87 51 69 54 54 53Z" fill="#ff6761"/><path d="M292 51L319 55 323 60 303 57Z" fill="#d9ffff"/>
<path d="M309 67H325L317 78H305" fill="#1d3a4a"/>
<use href="#wheel" x="104" y="80"/><use href="#wheel" x="279" y="80"/>
<rect x="135" y="76" width="115" height="11" rx="4" fill="#092734" stroke="#92acbe"/>
<rect id="chargeFill" x="138" y="79" width="109" height="5" rx="2" fill="#56efcc"/>
<path id="stream" d="M109 81H232" stroke="var(--flow)" stroke-width="3" stroke-linecap="round" stroke-dasharray="4 16"/>
</svg>
"""

BODY = """
<div class="frame">
<div class="split" id="player">
  <section class="dash pause" id="dash">
    <div class="hud"><div><b id="speed"></b><small>กม./ชม.</small></div>
    <div class="power"><b id="power"></b><small id="direction"></small></div></div>
    """ + SCENE + """
    <div class="readings">
      <div><small>แบตเหลือ</small><b id="soc"></b></div>
      <div><small>แบตร้อนสุด</small><b id="battery"></b></div>
      <div><small>มอเตอร์</small><b id="motor"></b></div>
    </div>
  </section>
  <section class="card player">
    <div class="tabs" id="channels" aria-label="เลือกกราฟ"></div>
    <div class="inline legend"><span id="scale"></span><b id="reading"></b></div>
    <div id="plot"><svg id="trace" viewBox="0 0 500 106" preserveAspectRatio="none" aria-hidden="true"></svg>
      <span id="needle"></span><span id="dot"></span></div>
    <input id="scrub" type="range" min="0" value="0" aria-label="เลื่อนเวลาในทริป">
    <div class="inline legend"><span id="begin"></span><b id="at"></b><span id="end"></span></div>
    <div class="controls">
      <button id="prev" aria-label="จุดก่อนหน้า">◀|</button>
      <button id="play">▶ เล่น</button>
      <button id="next" aria-label="จุดถัดไป">|▶</button>
      <select id="rate" aria-label="ความเร็วการเล่น">
        <option value="1">1 เท่า</option><option value="10">10 เท่า</option>
        <option value="30" selected>30 เท่า</option><option value="60">60 เท่า</option>
      </select>
    </div>
    <p class="muted" id="explain"></p>
  </section>
</div>
<div class="split">
  <section class="card">
    <h2>พลังงานตลอดทริป</h2>
    <div class="stats"><div><span>จ่ายออก</span><b id="out"></b></div>
      <div><span>รับคืน</span><b id="gain"></b></div><div><span>ใช้สุทธิ</span><b id="net"></b></div></div>
    <p class="muted" id="saving"></p>
  </section>
  <section class="card">
    <h2>แตะเพื่อย้อนดูช่วงสำคัญ</h2>
    <div id="jumps"></div>
  </section>
  <section class="card">
    <div class="inline"><h2>แรงดัน 120 เซลล์</h2><span id="stamp"></span></div>
    <div id="cellNow"></div>
    <div id="trend" hidden>
      <div class="inline"><b id="range"></b><button id="follow">กลับไปดูค่าต่ำสุด</button></div>
      <svg id="bars" viewBox="0 0 500 80" preserveAspectRatio="none" aria-hidden="true"></svg>
      <div id="comparison"></div>
    </div>
    <div id="pack"></div>
    <p class="muted">แตะหมายเลขเพื่อติดตามเซลล์เดิมขณะเล่น สีฟ้าคือต่ำกว่าค่ากลาง
    สีส้มคือสูงกว่า เรียงตามหมายเลขที่อ่านได้ สีแสดงความต่างของแรงดันในรอบนั้น
    ตำแหน่งจริงในแพ็กยังไม่ยืนยัน</p>
  </section>
  <p class="muted">แสดงไม่เกิน 16 ช่วงล่าสุดของวันที่เลือก เฉพาะช่วงที่ขับอย่างน้อย 300 เมตร
  แยกช่วงเมื่อข้อมูลห่างเกิน 30 วินาที ระยะทางและพลังงานเป็นค่าประมาณจากบันทึก</p>
</div>
</div>
"""


def render(days, selected, trips, demo=False):
    def date_label(day):
        return "%s/%s/%s" % (day[6:], day[4:6], day[:4])

    selector = '<div id="picker"><label>วันที่บันทึก<select id="day"%s>' % (
        ' disabled' if demo else '')
    for day in days:
        selector += '<option value="%s"%s>%s</option>' % (
            escape(day), ' selected' if day == selected else '', escape(date_label(day)))
    selector += '</select></label><label>ช่วงขับ<select id="trip"></select></label></div>'
    body = selector if days else ""
    if trips:
        body += BODY
        payload = json.dumps(trips, separators=(",", ":"), allow_nan=False).replace("<", r"\u003c")
        body += '<script id="recordings" type="application/json">%s</script>' % payload
    else:
        body += ui.empty("ยังไม่มีช่วงขับอย่างน้อย 300 เมตรในวันนี้ ลองเลือกวันอื่น" if days else
                         "ยังไม่มีบันทึกการขับ เมื่อ Pi บันทึกทริปแรกแล้วให้เปิดหน้านี้อีกครั้ง", "gauge")
    script = Path(__file__).with_name("replay.js").read_text(encoding="utf-8")
    body += "<script>" + script + "</script>"
    if demo:
        return ui.document(TITLE, '<main class="page"><h1>ดูทริปย้อนหลัง · ข้อมูลจำลอง</h1>'
                           + body + "</main>", CSS)
    return ui.shell(TITLE, body, sub="Deepal S05 · จากบันทึกการขับ", css=CSS)


def page(folder, day):
    days = replay.days(folder)
    if day and day not in days:
        return ui.shell(TITLE, ui.empty("ไม่พบวันที่เลือก", "gauge")), 404
    selected = day or (days[0] if days else None)
    try:
        trips = replay.trips(folder, selected) if selected else []
    except (OSError, ValueError, csv.Error):
        return ui.shell(TITLE, ui.empty("เปิดบันทึกไม่ได้ กรุณาลองอีกครั้ง", "gauge")), 503
    return render(days, selected, trips), 200
