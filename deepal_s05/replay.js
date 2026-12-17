// Playback uses measured samples. Elapsed time, not array position, drives the cursor.
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  if ($('day')) $('day').onchange = e => location.assign('/replay?day=' + encodeURIComponent(e.target.value));
  if (!$('recordings')) {
    if ($('trip')) {
      $('trip').add(new Option('ไม่มีทริป', ''));
      $('trip').disabled = true;
    }
    return;
  }
  const trips = JSON.parse($('recordings').textContent);
  const channels = [
    ['กำลัง', 2, 'kW'], ['ความเร็ว', 1, 'กม./ชม.'], ['แบต', 5, '°C'],
    ['มอเตอร์', 4, '°C'], ['เซลล์', 6, 'mV']
  ];
  const marks = {out:['จ่ายไฟสูงสุด',0], in:['รับไฟคืนสูงสุด',0], battery:['แบตร้อนสุด',2],
                 motor:['มอเตอร์ร้อนสุด',3], spread:['เซลล์ต่างกันสุด',4], speed:['ความเร็วสูงสุด',1]};
  const num = (n, digits=1) => n == null ? '–' : Number(n.toFixed(digits)).toLocaleString('th-TH');
  const pad = n => String(n).padStart(2,'0');
  const clock = secs => [Math.floor(secs/3600)%24, Math.floor(secs/60)%60, Math.floor(secs%60)].map(pad).join(':');
  const buttons = Array.from({length:120}, (_,i) => {
    const b = document.createElement('button');
    b.textContent = i+1;
    b.onclick = () => {
      chosen = i;
      drawTrend();
      renderCells(true);
      $('cellNow').scrollIntoView({block:'nearest'});
    };
    $('pack').append(b);
    return b;
  });
  let data, points, start, duration, index, chosen, lastScan, channel=0;
  let chartY, cursor, running=false, frame, lastTick;
  function time(i) { return clock(start + points[i][0]); }
  function stop() {
    running = false;
    cancelAnimationFrame(frame);
    $('play').textContent = '▶ เล่น';
    $('dash').classList.add('pause');
  }
  function tick(now) {
    if (!running) return;
    cursor = Math.min(duration, cursor + (now-lastTick)*Number($('rate').value)/1000);
    lastTick = now;
    let i = index;
    while (i+1 < points.length && points[i+1][0] <= cursor) i++;
    if (i !== index) show(i);
    if (cursor >= duration) stop();
    else frame = requestAnimationFrame(tick);
  }
  $('play').onclick = () => {
    if (running) return stop();
    if (index === points.length-1) show(0);
    running = true;
    cursor = points[index][0];
    lastTick = performance.now();
    $('play').textContent = 'Ⅱ พัก';
    $('dash').classList.remove('pause');
    frame = requestAnimationFrame(tick);
  };
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
  $('prev').onclick = () => { stop(); show(Math.max(0,index-1)); };
  $('next').onclick = () => { stop(); show(Math.min(points.length-1,index+1)); };
  function seek(seconds) {
    stop();
    let i = 0;
    while (i+1 < points.length && seconds >= (points[i][0]+points[i+1][0])/2) i++;
    show(i);
  }
  $('scrub').oninput = e => seek(Number(e.target.value));
  $('scrub').onkeydown = e => {
    const delta = {ArrowLeft:-1, ArrowDown:-1, ArrowRight:1, ArrowUp:1}[e.key];
    if (delta) {
      e.preventDefault();
      stop();
      show(Math.min(points.length-1, Math.max(0,index+delta)));
    }
  };
  const plot = $('plot');
  function point(e) {
    const rect = plot.getBoundingClientRect();
    seek((e.clientX-rect.left)*duration/rect.width);
  }
  plot.onpointerdown = e => { plot.setPointerCapture(e.pointerId); point(e); };
  plot.onpointermove = e => { if (plot.hasPointerCapture(e.pointerId)) point(e); };

  function draw() {
    const [name, col, unit] = channels[channel];
    const values = points.map(p=>p[col]).filter(v=>v != null);
    let lo = Math.min(...values), hi = Math.max(...values);
    if (!values.length) { lo=0; hi=1; }
    if (col < 3 || col === 6) { lo=Math.min(lo,0); hi=Math.max(hi,0); }
    if (hi === lo) { lo--; hi++; }
    chartY = n => 98 - (n-lo)*90/(hi-lo);
    const zero = col===2 ? chartY(0) : 98;
    const color = col===2 ? 'url(#signed)' : 'var(--accent)';
    let svg = '<defs><linearGradient id="signed" x1="0" x2="0" y1="0" y2="106" gradientUnits="userSpaceOnUse">'
      + '<stop offset="'+zero/106+'" stop-color="var(--s2)"/><stop offset="'+zero/106+'" stop-color="var(--accent)"/></linearGradient></defs>'
      + '<path d="M0 8H500M0 53H500M0 98H500" stroke="var(--line)" stroke-dasharray="3 5"/>'
      + '<path d="M0 '+zero+'H500" stroke="var(--muted)" opacity=".55"/>';
    let segment = [];
    function flush() {
      if (segment.length===1) {
        svg += '<circle cx="'+segment[0][0]+'" cy="'+segment[0][1]+'" r="2.5" fill="var(--accent)"/>';
      } else if (segment.length) {
        const d = 'M'+segment.join('L');
        svg += '<path d="'+d+'L'+segment[segment.length-1][0]+','+zero+'H'+segment[0][0]+'Z" fill="'+color+'" opacity=".15"/>'
          + '<path d="'+d+'" fill="none" stroke="'+color+'" stroke-linejoin="round" stroke-width="1.9" vector-effect="non-scaling-stroke"/>';
      }
      segment = [];
    }
    const breaks = new Set(data.breaks[col]);
    for (const [i,p] of points.entries()) {
      if (breaks.has(i)) flush();
      if (p[col]==null) flush();
      else segment.push([(p[0]*500/duration).toFixed(2), chartY(p[col]).toFixed(2)]);
    }
    flush();
    $('trace').innerHTML=svg;
    $('scale').textContent=values.length ? num(lo)+' ถึง '+num(hi)+' '+unit : 'ไม่มีข้อมูลช่วงนี้';
    $('explain').textContent=(col===2 ? 'สีส้มคือจ่ายไฟ สีเขียวคือรับไฟคืน · ' :
      col===6 ? 'ส่วนต่างแรงดันสูงสุดกับต่ำสุด · ' : '') +
      'แสดง '+points.length+' จาก '+data.count+' จุดที่บันทึก';
    Array.from($('channels').children).forEach((b,i)=>b.setAttribute('aria-pressed',i===channel));
  }
  function median(vs) {
    const sorted = [...vs].sort((a,b)=>a-b);
    return (sorted[59]+sorted[60])/2;
  }
  function drawTrend() {
    $('trend').hidden = chosen==null;
    $('follow').hidden = chosen==null;
    if ($('trend').hidden) return;
    const values = data.scans.map(([,vs])=>vs[chosen]-median(vs));
    const low = Math.min(...values), high = Math.max(...values);
    const scale = 35/Math.max(5,-low,high);
    $('range').textContent = 'เซลล์ '+(chosen+1)+' · '+num(low)+' ถึง '+num(high)+' mV';
    $('comparison').textContent = 'ต่ำกว่าค่ากลาง '+values.filter(v=>v<0).length+
      ' จาก '+values.length+' รอบที่แสดงตลอดทริป';
    const bars = values.map((v,i)=>{
      const x = 3+494*data.scans[i][0]/duration;
      const color = v<0 ? '#3a8fef' : '#f5923c';
      return '<path d="M'+x+' 40v'+(-v*scale)+'" stroke="'+color+'" stroke-width="5"/>';
    });
    $('bars').innerHTML = '<path d="M0 40H500" stroke="var(--muted)"/>'+bars.join('')+
      '<path id="nowLine" d="M0 0V80" stroke="var(--ink)" stroke-width="2"/>';
  }
  $('follow').onclick = () => { chosen = null; drawTrend(); renderCells(true); };
  function renderCells(force) {
    const elapsed = points[index][0];
    if (!$('trend').hidden) $('nowLine').setAttribute('transform','translate('+(3+494*elapsed/duration)+' 0)');
    let scan = null;
    for (const row of data.scans) {
      if (row[0] > elapsed) break;
      scan = row;
    }
    if (scan && elapsed - scan[0] > 120) scan = null;
    if (!force && lastScan === scan) return;
    lastScan = scan;
    $('pack').hidden = !scan;
    $('stamp').textContent = scan ? 'วัดเมื่อ '+clock(start+scan[0]) : '';
    if (!scan) {
      $('cellNow').textContent = 'ยังไม่มีข้อมูลครบ 120 เซลล์ในช่วง 2 นาทีก่อนจุดนี้';
      return;
    }
    const vs = scan[1], mid = median(vs);
    const k = chosen==null ? vs.indexOf(Math.min(...vs)) : chosen;
    const diff = vs[k]-mid;
    $('cellNow').textContent = (chosen==null?'ต่ำสุด · ':'')+'เซลล์ '+(k+1)+' · '+(vs[k]/1000).toFixed(3)+' V · '+
      (diff>0?'+':'')+num(diff)+' mV จากค่ากลาง';
    buttons.forEach((b,i) => {
      const delta = vs[i]-mid;
      b.setAttribute('aria-pressed',k===i);
      b.setAttribute('aria-label','เซลล์ '+(i+1)+' '+vs[i]+' มิลลิโวลต์');
      b.style.backgroundColor = delta ? 'rgba('+(delta<0?'58,143,239':'245,146,60')+','+Math.min(.68,Math.abs(delta)/30)+')' : '';
    });
  }
  function show(i) {
    index = i;
    const [s, v, kw, soc, motor, batt] = points[i];
    const idle = kw==null || Math.abs(kw)<.05;
    $('speed').textContent = num(v,0);
    $('power').textContent = kw==null?'–':num(Math.abs(kw));
    $('direction').textContent = kw==null?'ไม่มีค่ากำลัง':idle?'พัก · kW':kw<0?'รับคืน · kW':'จ่ายออก · kW';
    $('dash').classList.toggle('return',kw<0);
    $('dash').classList.toggle('idle',idle);
    $('dash').classList.toggle('stop',!v);
    $('road').style.animationDuration = Math.max(.24,26/(v||1))+'s';
    $('chargeFill').setAttribute('width',109*soc/100);
    $('soc').textContent = num(soc)+'%';
    $('motor').textContent = num(motor)+' °C';
    $('battery').textContent = num(batt)+' °C';
    $('at').textContent = time(i);
    $('scrub').value = s;
    $('scrub').setAttribute('aria-valuetext', time(i));
    $('prev').disabled = !index;
    $('next').disabled = i === points.length-1;
    const [,col,unit] = channels[channel], y = points[i][col];
    $('reading').textContent = num(y)+' '+unit;
    $('needle').style.left = $('dot').style.left = (100*s/duration)+'%';
    $('dot').hidden = y==null;
    if (y!=null) $('dot').style.top = (100*chartY(y)/106)+'%';
    for (const b of $('jumps').children) b.setAttribute('aria-pressed', Number(b.dataset.jump)===i);
    renderCells(false);
  }
  function load(n) {
    stop();
    data = trips[n]; points = data.points;
    chosen = null; lastScan = undefined;
    duration = points[points.length-1][0];
    start = data.start.split(':').reduce((a,b)=>60*a+Number(b),0);
    $('scrub').max = duration;
    $('begin').textContent = time(0);
    $('end').textContent = time(points.length-1);
    $('out').textContent=num(data.out,2);
    $('gain').textContent=num(data.in,2);
    $('net').textContent=num(data.out==null?null:data.out-data.in,2);
    $('saving').textContent = 'หน่วย kWh · '+(data.out>0?'รับไฟกลับ '+num(100*data.in/data.out)+'% ของที่จ่ายออก':'ไม่มีค่าจ่ายไฟสำหรับเทียบ')+
      (data.partial?' · ข้อมูลขาดบางช่วง คำนวณเฉพาะช่วงที่วัดได้':'');
    $('jumps').textContent='';
    for (const [key,[title,tab]] of Object.entries(marks)) {
      const i=data.marks[key];
      if (i==null) continue;
      const [,col,unit]=channels[tab];
      const b=document.createElement('button');
      b.dataset.jump=i;
      const value=points[i][col];
      b.innerHTML='<span>'+title+'<em>↗</em></span><b>'+num(key==='in'?-value:value)+' '+unit+'</b><span>'+time(i)+'</span>';
      b.onclick=()=>{
        stop(); channel=tab; draw(); show(i);
        if ($('player').getBoundingClientRect().top < 60) $('player').scrollIntoView({block:'start'});
      };
      $('jumps').append(b);
    }
    channel=0;
    drawTrend(); draw(); show(0);
  }
  channels.forEach(([name],i)=>{
    const b=document.createElement('button');
    b.textContent=name;
    b.onclick=()=>{channel=i;draw();show(index);};
    $('channels').append(b);
  });
  trips.forEach((t,i)=>$('trip').add(new Option(t.start.slice(0,5)+' · '+num(t.km)+' กม.',i)));
  $('trip').onchange=e=>load(Number(e.target.value));
  load(0);
})();
