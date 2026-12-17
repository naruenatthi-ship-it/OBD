// The dashboard polls saved summaries only. Keep the user's search and open cards.
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const states = {all:'ทั้งหมด', testing:'กำลังเก็บข้อมูล', lead:'มีเบาะแส',
    conflict:'ข้อมูลขัดแย้ง', waiting:'รอข้อมูล', verified:'ยืนยันแล้ว'};
  const n = x => x.toLocaleString('th-TH');
  const opened = new Set();
  let data, limit=24, busy=false;
  function add(parent, tag, text, cls) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    parent.append(el);
    return el;
  }
  function ratio(parent, stats, label) {
    const line=add(parent,'div',null,'between percent');
    add(line,'span',label+' '+n(stats.hits)+' / '+n(stats.samples));
    // Never round an almost-passing match up to the threshold.
    const percent = Math.floor(1000*stats.hits/stats.samples)/10;
    add(line,'b',n(percent)+'%');
    add(add(parent,'div',null,'track'),'i').style.width=percent+'%';
  }
  function requirements(parent, stats, targets) {
    const fields={samples:'รอบที่เทียบได้', days:'วันที่ตรงกัน', distinct:'หมายเลขที่ตรงกัน',
      active:'ช่วงที่ตัวนับเพิ่มตรงทิศ', opposite:'ช่วงเทียบอีกทิศ', percent:'อัตราตรงกัน'};
    const missing=[];
    for (const [key,goal] of Object.entries(targets)) {
      const rate = key==='percent';
      const value = rate ? Math.floor(1000*stats.hits/stats.samples)/10 : stats[key];
      const pass = value>=goal;
      const line=add(parent,'div',null,'step'+(pass?' ok':''));
      add(line,'span',fields[key]);
      add(line,'b',(pass?'✓ ':'')+n(value)+(rate?'%':'')+' / '+goal+(rate?'%':''));
      if (!pass) missing.push(rate?'อัตราตรงกันต่ำกว่า '+goal+'%':
        'ขาดอีก '+(goal-value)+' '+({samples:'รอบ',days:'วัน',distinct:'หมายเลข',
          active:'ช่วงที่เพิ่มตรงทิศ',opposite:'ช่วงเทียบอีกทิศ'})[key]);
    }
    if (stats.last) add(parent,'div','เทียบล่าสุดในวันที่ '+stats.last,'muted');
    return missing[0] || 'ผ่านเกณฑ์เบื้องต้น · รอยืนยันกับรถจริง';
  }
  function card(r) {
    const el = add($('cards'),'details',null,'card');
    el.dataset.state=r.state;
    el.dataset.key=r.key;
    el.open=opened.has(r.key);
    el.ontoggle=()=>{
      if (el.isConnected) {
        if (el.open) opened.add(r.key);
        else opened.delete(r.key);
      }
    };
    const main=add(el,'summary'), head=add(main,'div',null,'head');
    const [ecu,did]=r.key.split('_');
    add(head,'strong',did,'mono');
    add(head,'span',ecu,'mono ecu');
    add(head,'span',states[r.state],'pill');
    add(head,'i');
    add(main,'b',r.title,'subject');
    const proof=add(el,'div',null,'proof');
    add(proof,'p',r.note);
    let hint='';
    if (r.index) {
      ratio(main,r.index,'ตรงกัน (รอบ)');
      hint=requirements(proof,r.index,data.indexMin);
      if (r.state==='conflict') hint='ตรงน้อยกว่าครึ่ง · ต้องทบทวนสมมติฐาน';
    } else if (r.key==='7A1_F264') {
      for (const side of ['out','in']) {
        if (!r[side]) continue;
        const label=side==='out'?'จ่ายออก':'รับเข้า';
        ratio(main,r[side],label+' (ช่วง)');
        add(proof,'b','ไฟ'+label+' · 1 kWh ต่อหน่วย');
        const outcome=requirements(proof,r[side],data.counterMin);
        add(proof,'p',outcome);
      }
      hint=r.out?'แตะดูเกณฑ์แยกสองทิศทาง':'รอช่วงที่รับหรือจ่ายไฟสุทธิอย่างน้อย 5 kWh';
      if (r.windows!=null) add(proof,'p','การทดสอบสูตรพลังงานอื่นที่ใช้ช่วง 0.5 kWh มี '+n(r.windows)+' ช่วง');
    } else if (/^7A1_F25[4-7]$/.test(r.key)) {
      hint='รอรอบที่จับคู่รหัสกับค่าที่อ่านใหม่ได้';
      add(proof,'p','ต้องเทียบอย่างน้อย '+data.indexMin.samples+' รอบ ตรงกันอย่างน้อย '+
        data.indexMin.percent+'% ครอบคลุม '+data.indexMin.days+' วัน และ '+data.indexMin.distinct+' หมายเลข');
    }
    if (r.points) {
      const sample='ตัวอย่าง '+n(r.points)+' จุด'+(r.sessions?' ใน '+n(r.sessions)+' ช่วง':'');
      add(proof,'p',sample+' · เลือกไม่เกิน 32 จุดต่อช่วง จาก 120 ช่วงล่าสุด'+(r.last?' · ล่าสุด '+r.last:''));
      if (!hint) hint=sample;
    }
    if (r.span!=null) add(proof,'p','ระดับแบตต่างกัน '+n(r.span)+' จุดเปอร์เซ็นต์');
    if (r.saved) {
      const text='Pi เก็บไว้ '+n(r.saved)+' ตัวอย่างล่าสุด';
      add(proof,'p',text+' · เก็บแบบหมุนเวียนสูงสุด 64 จุด');
      if (!hint) hint=text;
    }
    for (const clue of r.clues) if (clue!==r.title) add(proof,'p',clue+' · ยังไม่ยืนยัน');
    if (!hint && r.state!=='verified') hint=r.note;
    if (hint) add(main,'div',hint,'next');
    if (!r.index && !r.out && !r.points && !r.saved && !r.clues.length && hint===r.note) {
      proof.firstChild.textContent=r.state==='conflict'?'ข้อสรุปนี้ใช้กับสูตรที่ระบุ ความหมายอื่นของรหัสยังต้องทดสอบ':'ยังไม่มีตัวอย่างที่นำมาเทียบได้ในรายงานล่าสุด';
    }
  }
  function results() {
    const term=$('find').value.toLowerCase().replace(/[\s_-]/g,'');
    const status=$('filter').value;
    const rows=data.rows.filter(r=>(status==='all'||r.state===status) &&
      [r.key,r.title,r.note,...r.clues].join(' ').toLowerCase().replace(/[\s_-]/g,'').includes(term));
    $('cards').textContent='';
    rows.slice(0,limit).forEach(card);
    $('found').textContent='พบ '+n(rows.length)+' รหัส';
    $('more').hidden=rows.length<=limit;
    if (!rows.length) add($('cards'),'div','ไม่พบรหัส ลองล้างคำค้นหรือเลือกสถานะทั้งหมด','card empty');
  }
  function paint(next) {
    data=next;
    const total=key=>data.rows.filter(r=>key==='all'||r.state===key).length;
    $('count').textContent=n(total('all'));
    $('verified').textContent=n(total('verified'));
    $('leads').textContent=n(total('lead'));
    $('last').textContent=data.last?'ข้อมูลถึง '+data.last:'รอผลวิเคราะห์';
    const {planned,completed,answered}=data.scan;
    $('scan').hidden=!(planned && completed!=null && completed<=planned);
    if (!$('scan').hidden) {
      $('scanned').style.width=(100*completed/planned)+'%';
      $('plan').textContent=(data.paused?'พักสำรวจ ':'สำรวจ ')+n(completed)+' / '+n(planned);
      $('answers').textContent=answered==null?'':'ตอบกลับ '+n(answered);
    }
    const msg=data.damaged?'อ่านรายงานไม่ครบ รอซิงก์ครั้งถัดไป':
      data.legacy?'รายงานรุ่นเดิม รอซิงก์ผลทดสอบรายรหัสรอบใหม่':
      !data.last?'ยังไม่มีผลวิเคราะห์จากเซิร์ฟเวอร์ แสดงข้อมูลที่มีบนเครื่องและรหัสจากโปรไฟล์รถ':
      data.skipped?'ข้ามไฟล์ที่อ่านไม่ได้ '+n(data.skipped)+' ไฟล์':'';
    $('hint').hidden=!msg;
    $('hint').textContent=msg;
    const status=$('filter').value || 'all';
    $('filter').textContent='';
    Object.entries(states).forEach(([key,label])=>$('filter').add(new Option(label+' ('+n(total(key))+')',key)));
    $('filter').value=status;
    results();
  }
  $('find').oninput=$('filter').onchange=()=>{limit=24; results();};
  $('more').onclick=()=>{limit+=24; results();};
  paint(JSON.parse($('initial').textContent));
  if (!$('refresh')) return;
  async function refresh() {
    if (busy || document.hidden) return;
    busy=$('refresh').disabled=true;
    const cancel=new AbortController(), timer=setTimeout(()=>cancel.abort(),12000);
    try {
      const response=await fetch('/codes.json',{cache:'no-store',signal:cancel.signal});
      if (!response.ok) throw new Error();
      const next=await response.json();
      if (!$('hint').hidden || JSON.stringify(data)!==JSON.stringify(next)) paint(next);
    } catch {
      $('hint').hidden=false;
      $('hint').textContent='โหลดผลใหม่ไม่ได้ กำลังแสดงข้อมูลเดิม';
    } finally {
      clearTimeout(timer);
      busy=$('refresh').disabled=false;
    }
  }
  $('refresh').onclick=refresh;
  document.addEventListener('visibilitychange',refresh);
  setInterval(refresh,60000);
})();
