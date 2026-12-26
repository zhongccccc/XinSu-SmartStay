/* 芯宿·智控 一体机前端 */
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));
let STATE = null;
let DEVICES = null;
let NET = { ip: '', ssid: '', host: 'shiqi.local' };
let LAST_STEP = null;
let IDLE_TIMER = null;

/* ---------- 自适应缩放：固定 800x480 舞台 ----------
   2026-12-26：改用 CSS zoom 做“原生放大”，不再用 transform scale。
   · transform scale + will-change → 按 800×480 栅格化再放大 2.25× → 大字发虚（“像素差”）；
   · transform scale 不带 will-change → 每次改动按 1920 重栅格化 → 卡。
   zoom 把布局本身变成 1800×1080，再配合 will-change:transform 缓存合成层 → 清晰且流畅。 */
function fit() {
  const s = Math.min(window.innerWidth / 800, window.innerHeight / 480);
  const st = $('#stage');
  st.style.zoom = s;
  st.style.transform = 'translate(-50%,-50%)';
}
window.addEventListener('resize', fit);

/* ---------- API ---------- */
async function api(path, body) {
  // body === null 表示 GET，其余一律 POST（默认空对象）
  if (body === null) {
    const r = await fetch(path);
    return await r.json();
  }
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {})
  });
  return await r.json();
}

/* ---------- 渲染 ---------- */
const STEP_ORDER = ['ident', 'face', 'room', 'stay', 'phone', 'pay', 'done'];
let STAY_SYNCED = false;   // 只同步一次，避免覆盖用户的选择
const MOCK = { id: {}, pay: {} };

function showStep(step) {
  $$('.screen').forEach((el) => el.classList.remove('on'));
  const map = { idle: 'scr-idle', ident: 'scr-ident', face: 'scr-face', room: 'scr-room',
                stay: 'scr-stay',
                phone: 'scr-phone', pay: 'scr-pay', issue: 'scr-issue', done: 'scr-done',
                pending: 'scr-pending' };
  const el = document.getElementById(map[step] || 'scr-idle');
  if (el) el.classList.add('on');
  if (step !== 'stay') STAY_SYNCED = false;
  // 离开手机号步骤要收起键盘，否则数字键盘会盖住后面的页面
  if (step !== 'phone') {
    try { if (typeof OSK !== 'undefined') OSK.close(); } catch (_) {}
  }

  // 返回键：待机页没有上级；下发门锁是瞬态步骤，也不显示
  const back = $('#btnBack');
  if (back) back.classList.toggle('hide', step === 'idle' || step === 'issue' || step === 'pending');

  const idx = STEP_ORDER.indexOf(step);
  $$('#steps i').forEach((i) => {
    i.classList.remove('on', 'done');
    const k = STEP_ORDER.indexOf(i.dataset.s);
    if (k >= 0 && idx >= 0) {
      if (k < idx) i.classList.add('done');
      if (k === idx) i.classList.add('on');
    }
  });
}

/* ---------- 人脸核验明细展示（有效帧 / 相似度 / 判定 / 耗时） ---------- */
function faceInfoText(info) {
  if (!info) return '';
  const dec = info.decision || '';
  let word = '判定 —';
  let cls = '';
  if (dec === 'pass' || dec === 'manual') { word = '判定 通过'; cls = 'ok'; }
  else if (dec === 'review') { word = '判定 灰区 → 转人工复核'; cls = 'review'; }
  else if (dec === 'retry') { word = '判定 未通过（可重试）'; cls = 'bad'; }
  else if (dec === 'error') { word = '判定 异常'; cls = 'bad'; }
  const parts = ['<span class="' + cls + '">' + word + '</span>'];
  if (info.frames != null) parts.push('有效帧 <b>' + (info.valid != null ? info.valid : '?') + '/' + info.frames + '</b>');
  if (typeof info.score === 'number') parts.push('相似度 <b>' + info.score.toFixed(3) + '</b>');
  if (info.ms != null) parts.push('耗时 <b>' + (Number(info.ms) / 1000).toFixed(2) + 's</b>');
  return parts.join(' · ');
}
function paintFaceInfo(info) {
  const el = document.getElementById('faceResult');
  if (!el) return;
  el.innerHTML = info ? faceInfoText(info) : '';
}

function render(state) {
  if (!state) return;
  STATE = state;
  window.__LAST_STATE = state;
  const step = state.step;
  showStep(step);
  /* 2026-12-26：进入手机号步骤先清掉上一次的手机号（显示 + 键盘值都清），避免上次号码残留 */
  if (step === 'phone' && LAST_STEP !== 'phone') {
    try { PHONE_BUF = ''; } catch (_) {}
    try { if (typeof OSK !== 'undefined') OSK.close(); } catch (_) {}
  }
  if ($('#hotelSub')) $('#hotelSub').textContent = state.hotel_sub || '深圳湾科技园店';

  if (step === 'room') renderRooms(state);
  if (step === 'stay') renderStay(state);
  if (step === 'phone') renderPhone(state);
  if (step === 'done' && window.__startDoneCountdown) window.__startDoneCountdown(120);
  const cs = document.querySelector('.call-staff');
  if (cs) cs.style.display = (step === 'idle') ? '' : 'none';
  if (step === 'pay') { $('#payAmount').textContent = state.price || state.total || 0; }
  if (step === 'pending') {
    // 待处理：门锁未确认（lock）或 退房时门锁撤销失败（revoke）
    const kind = state.pending_kind || 'lock';
    $('#pendRoom').textContent = state.pending_room || (state.room && state.room.no) || '----';
    $('#pendCode').textContent = state.lock_code || '------';
    $('#pendLock').textContent = kind === 'revoke' ? '撤销失败' : '未授权 · 待处理';
    $('#pendTitle').textContent = kind === 'revoke' ? '退房未完成，待前台处理' : '门锁未确认，尚未授权';
    $('#pendMsg').textContent = kind === 'revoke'
      ? '门锁凭证撤销失败，该房间暂不可再次出售。请联系前台工作人员处理（可稍后重试退房）。'
      : '门锁未响应：开门码已生成但尚未授权。请到前台由工作人员人工核验；该房间已为您保留。';
  }
  if (step === 'done') {
    // 完成页不能盖着键盘，否则挡住房号和开门码
    try { if (typeof OSK !== 'undefined') OSK.close(); } catch (_) {}
    $('#doneRoom').textContent = (state.room && state.room.no) || '----';
    $('#doneCode').textContent = state.lock_code || '------';
    // 门锁状态：只有门锁确认成功才显示「已授权」
    const lockOK = state.lock_ok !== false;
    $('#doneLock').textContent = lockOK ? '已授权' : '未授权 · 待处理';
    $('#doneLock').style.color = lockOK ? '' : '#ffb020';
    renderSms(state);
  }
  if (step === 'ident') {
    $('#identHint').textContent = state.msg || '芯片面朝上，平放于感应区，保持 6 秒';
  }
  if (step === 'face') {
    const img = $('#camImg');
    // 每次进入人脸页都重新拉流（避免上一次的连接错误留下黑屏）
    if (LAST_STEP !== 'face') {
      img.src = img.dataset.src + '?t=' + Date.now();
      if (window.__guardCam) window.__guardCam();
      /* 人脸：不自动通过，必须由用户点「立即识别」 */
      const bf = $('#btnFace');
      if (bf) { bf.disabled = false; bf.textContent = '立即识别'; }
    }
    img.style.display = 'block';
    $('#camFallback').style.display = state.camera_ok === false ? 'block' : 'none';
    const fh = $('#faceHint');
    if (fh) {
      if (state.face_reason && LAST_STEP !== 'face-in') {
        fh.textContent = state.face_reason;
        fh.style.color = '#ff9aa8';
      } else if (state.guest) {
        fh.textContent = `${state.guest} 您好，请保持面部在框内`;
        fh.style.color = '';
      }
    }
    /* 实时的核验结果明细（有效帧 / 相似度 / 判定 / 耗时） */
    paintFaceInfo(state.face_info || (state.face && typeof state.face === 'object' ? state.face : null));
    /* 灰区 → 转人工复核；复核按钮只对 staff/admin 模式可见 */
    const fr = $('#btnFaceReview');
    if (fr) fr.style.display = ((state.face_review && document.body.classList.contains('staff')) ? '' : 'none');
  } else if (LAST_STEP === 'face') {
    window.__autoFaceOnce = false;      /* 下次进人脸页重新自动放行 */
    const img = $('#camImg');
    img.removeAttribute('src');
    const bf = $('#btnFace');
    if (bf) { bf.disabled = false; bf.textContent = '立即识别'; }
  }
  // 离开待机页时收起语音服务面板，避免挡住办理流程
  if (step !== 'idle') {
    const sheet0 = document.getElementById('serviceSheet');
    if (sheet0) {
      sheet0.classList.remove('on', 'kbd-on');
      const kp0 = document.getElementById('kbdPanel');
      if (kp0) kp0.classList.remove('on');
    }
  }
  LAST_STEP = step;
}

function renderRooms(state) {
  const g = $('#roomGrid');
  if (g.dataset.built === '1') return;
  g.dataset.built = '1';
  g.innerHTML = '';
  (state.rooms || []).forEach((r) => {
    const d = document.createElement('div');
    d.className = 'room' + (r.occupied ? ' room-busy' : '');
    d.innerHTML = `<b>${r.no}</b><div class="t">${r.type}</div>
      <div class="t">${(r.tags || []).map((t) => `<span class="tag">${t}</span>`).join('')}</div>
      <div class="p"><small>¥</small>${r.price}</div>` +
      (r.occupied ? '<div class="busy-badge">已订房</div>' : '');
    d.onclick = async () => {
      if (r.occupied) { toast('房间 ' + r.no + ' 已订房，请选择其他房间'); return; }
      await api('/api/room/' + r.no);
    };
    g.appendChild(d);
  });
}

/* ---------- 联系方式（手机号） ---------- */
let PHONE_BUF = '';


/* ========== 统一屏幕键盘 ========== */
const OSK = {
  el: null, keys: null, target: null, mode: 'num', value: '', title: '',
  layerBtn: null,

  init() {
    this.el = document.getElementById('osk');
    this.keys = document.getElementById('oskKeys');
    this.layerBtn = document.getElementById('oskLayer');
    if (!this.el || !this.keys) return false;

    const close = document.getElementById('oskClose');
    if (close) close.onclick = () => this.close();
    if (this.layerBtn) this.layerBtn.onclick = () => {
      this.setMode(this.mode === 'num' ? 'text' : 'num');
    };

    // 触摸屏 click 不稳定，按键用 pointerdown
    document.addEventListener('pointerdown', (ev) => {
      const k = ev.target && ev.target.closest ? ev.target.closest('.osk-key') : null;
      if (!k) return;
      ev.preventDefault();
      this.press(k.dataset.k);
    }, true);
    return true;
  },

  open({ mode = 'num', title = '输入', value = '', onChange = null, onDone = null, max = 40,
         allowText = true }) {
    if (!this.el) this.init();
    if (!this.el) { try { toast('键盘元素未找到'); } catch (_) {} return; }
    this.mode = mode;
    this.title = title;
    this.value = value || '';
    this.onChange = onChange;
    this.onDone = onDone;
    this.max = max;
    this.allowText = allowText;
    document.getElementById('oskTitle').textContent = title;
    if (this.layerBtn) {
      // 纯数字输入（手机号）不需要 ABC/123 切换
      this.layerBtn.style.display = allowText ? '' : 'none';
      this.layerBtn.textContent = (mode === 'num') ? 'ABC' : '123';
    }
    this.render();
    this.sync();
    this.el.classList.add('on');
    document.body.classList.add('osk-open');
  },

  close() {
    if (!this.el) return;
    this.el.classList.remove('on');
    document.body.classList.remove('osk-open');
    this.target = null;
  },

  isOpen() { return this.el && this.el.classList.contains('on'); },

  setMode(m) {
    if (this.allowText === false && m !== 'num') return;
    this.mode = m;
    if (this.layerBtn) this.layerBtn.textContent = (m === 'num') ? 'ABC' : '123';
    this.render();
    this.sync();
  },

  rows() {
    if (this.mode === 'num') {
      return [
        ['1', '2', '3'], ['4', '5', '6'], ['7', '8', '9'],
        [{ k: 'del', t: '删除', c: 'fn' }, '0', { k: 'ok', t: '确定', c: 'ok' }],
      ];
    }
    const L = (arr) => arr.map((x) => x);
    return [
      L('1234567890'.split('')),
      L('qwertyuiop'.split('')),
      L('asdfghjkl@'.split('')),
      L('zxcvbnm._-'.split('')),
      [{ k: 'space', t: '空格', c: 'space' }, { k: 'del', t: '删除', c: 'fn' },
       { k: 'ok', t: '确定', c: 'ok' }],
    ];
  },

  render() {
    if (!this.keys) return;
    this.keys.innerHTML = '';
    this.rows().forEach((row) => {
      const d = document.createElement('div');
      d.className = 'osk-row';
      row.forEach((item) => {
        const b = document.createElement('button');
        const key = (typeof item === 'string') ? item : item.k;
        const label = (typeof item === 'string') ? item : item.t;
        const cls = (typeof item === 'string') ? '' : item.c;
        b.className = 'osk-key' + (cls ? ' ' + cls : '');
        b.dataset.k = key;
        b.textContent = label;
        d.appendChild(b);
      });
      this.keys.appendChild(d);
    });
  },

  sync() {
    const el = document.getElementById('oskValue');
    if (el) {
      el.textContent = this.mode === 'num'
        ? this.value.padEnd(Math.min(this.max, 11), '_')
        : (this.value || '');
    }
    if (this.onChange) this.onChange(this.value);
  },

  press(k) {
    if (!k) return;
    if (k === 'del') {
      this.value = this.value.slice(0, -1);
    } else if (k === 'space') {
      this.value += ' ';
    } else if (k === 'ok') {
      if (this.onDone) this.onDone(this.value);
      return;
    } else if (k.length === 1) {
      if (this.value.length >= this.max) return;
      this.value += k;
    }
    this.sync();
  },

  setValue(v) { this.value = v || ''; this.sync(); },
};

/* ========== 联系方式页 ========== */
function renderPhoneDisplay() {
  const d = document.getElementById('phoneDisplay');
  if (!d) return;
  d.textContent = PHONE_BUF.padEnd(11, '_');
  d.classList.toggle('typing', PHONE_BUF.length > 0);
}

function applyPhoneMode() {
  PHONE_BUF = '';
  renderPhoneDisplay();
  const sub = document.getElementById('phoneErr');
  if (sub) {
    sub.textContent = '请输入 11 位手机号';
    sub.classList.remove('err');
  }
  openPhoneOSK();
}

function openPhoneOSK() {
  // 已经为该页打开过就只同步，避免状态推送时反复重开
  if (OSK.isOpen() && OSK.title === '手机号') {
    OSK.setValue(PHONE_BUF);
    return;
  }
  OSK.open({
    mode: 'num',
    title: '手机号',
    value: PHONE_BUF,
    max: 11,
    allowText: false,
    onChange: (v) => { PHONE_BUF = v; renderPhoneDisplay(); },
    onDone: () => submitPhone(),
  });
}

function validPhone(v) { return /^1[3-9]\d{9}$/.test(v); }

let PHONE_BUSY = false;
async function submitPhone() {
  if (PHONE_BUSY) return;
  const sub = document.getElementById('phoneErr');
  const ok = validPhone(PHONE_BUF);
  if (!ok) {
    if (sub) { sub.textContent = '请输入正确的 11 位手机号'; sub.classList.add('err'); }
    return;
  }
  PHONE_BUSY = true;
  if (sub) { sub.textContent = '登记中…'; sub.classList.remove('err'); }
  try {
    await api('/api/phone', { phone: PHONE_BUF });
    OSK.close();
  } catch (_) {
    if (sub) { sub.textContent = '网络异常，请重试'; sub.classList.add('err'); }
  } finally {
    PHONE_BUSY = false;
  }
}

/* ---------- 入住时间 ---------- */
let STAY = { offset: 0, nights: 1, time: '14:00', price: 0 };

function _fmtDate(offset, nights) {
  const d = new Date();
  d.setDate(d.getDate() + offset);
  const out = new Date(d.getTime());
  out.setDate(out.getDate() + nights);
  const f = (x) => `${x.getMonth() + 1}月${x.getDate()}日`;
  return [f(d), f(out)];
}

/* 只根据本地选择重算显示，不碰后端数据 */
function updateStaySummary() {
  const [din, dout] = _fmtDate(STAY.offset, STAY.nights);
  const inEl = document.getElementById('stayIn');
  const outEl = document.getElementById('stayOut');
  const totEl = document.getElementById('stayTotal');
  if (inEl) inEl.textContent = din + ' ' + STAY.time;
  if (outEl) outEl.textContent = dout + ' 12:00';
  if (totEl) totEl.textContent = '¥' + (STAY.price * STAY.nights);
}

/* 进入该步骤：从后端同步一次，然后刷新显示 */
function renderStay(state) {
  const room = state.room || {};
  STAY.price = Number(room.price || 0);
  if (!STAY_SYNCED && state.stay && state.stay.nights) {
    STAY.nights = Number(state.stay.nights) || 1;
    STAY.offset = Number(state.stay.offset || 0);
    if (state.stay.checkin_time) STAY.time = state.stay.checkin_time;
    // 让按钮高亮与状态一致
    const mark = (id, attr, val) => {
      const g = document.getElementById(id);
      if (!g) return;
      g.querySelectorAll('.seg').forEach((b) => {
        b.classList.toggle('on', String(b.dataset[attr]) === String(val));
      });
    };
    mark('stayCheckin', 'off', STAY.offset);
    mark('stayNights', 'n', STAY.nights);
    mark('stayTime', 't', STAY.time);
  }
  STAY_SYNCED = true;
  const hint = document.getElementById('stayHint');
  if (hint && room.no) {
    hint.textContent = `已选 ${room.no} · ${room.type} · ¥${STAY.price}/晚`;
  }
  updateStaySummary();
}

function bindStay() {
  const grp = document.getElementById('stayCheckin');
  const night = document.getElementById('stayNights');
  const tgrp = document.getElementById('stayTime');
  if (grp) {
    grp.querySelectorAll('.seg').forEach((b) => {
      b.onclick = () => {
        grp.querySelectorAll('.seg').forEach((x) => x.classList.remove('on'));
        b.classList.add('on');
        STAY.offset = Number(b.dataset.off || 0);
        updateStaySummary();
      };
    });
  }
  if (night) {
    night.querySelectorAll('.seg').forEach((b) => {
      b.onclick = () => {
        night.querySelectorAll('.seg').forEach((x) => x.classList.remove('on'));
        b.classList.add('on');
        STAY.nights = Number(b.dataset.n || 1);
        updateStaySummary();
      };
    });
  }
  if (tgrp) {
    tgrp.querySelectorAll('.seg').forEach((b) => {
      b.onclick = () => {
        tgrp.querySelectorAll('.seg').forEach((x) => x.classList.remove('on'));
        b.classList.add('on');
        STAY.time = b.dataset.t || '14:00';
        updateStaySummary();
      };
    });
  }
  const ok = document.getElementById('btnStayOk');
  if (ok) {
    ok.onclick = async () => {
      if (ok.dataset.busy === '1') return;
      ok.dataset.busy = '1';
      try {
        await api('/api/stay', { offset: STAY.offset, nights: STAY.nights, time: STAY.time });
      } finally {
        setTimeout(() => { ok.dataset.busy = '0'; }, 800);
      }
    };
  }
}

function renderPhone(state) {
  renderPhoneDisplay();
  const sub = document.getElementById('phoneErr');
  if (sub && !PHONE_BUF) {
    sub.textContent = '请输入 11 位手机号';
    sub.classList.remove('err');
  }
  openPhoneOSK();
}

function maskPhone(p) {
  p = String(p || '');
  if (p.indexOf('@') > 0) {
    const parts = p.split('@');
    const n = parts[0];
    return (n.length > 2 ? n.slice(0, 2) + '***' : '***') + '@' + parts[1];
  }
  return p.length === 11 ? p.slice(0, 3) + '****' + p.slice(-4) : p;
}

function renderSms(state) {
  const el = document.getElementById('cardBind');
  if (!el) return;
  const st = String(state.sms_status || '');
  const ph = maskPhone(state.phone);
  if (st === 'sent') {
    el.textContent = '开门码已发送到手机 ' + ph + '，也可直接在门锁键盘输入';
  } else if (st.indexOf('failed') === 0) {
    el.textContent = '开门码未能发送到手机 ' + ph + '，请拍照留存本页开门码';
  } else {
    el.textContent = '到房间后在门锁键盘上输入开门码即可开锁';
  }
}

document.addEventListener('DOMContentLoaded', () => {
  bindStay();
  // 语音输入框：点一下就弹统一键盘
  const say = document.getElementById('sayInput');
  if (say) {
    const bind = () => {
      if (OSK.isOpen() && OSK.title === '输入') return;
      OSK.open({
        mode: 'text',
        title: '输入',
        value: say.value,
        max: 80,
        onChange: (v) => { say.value = v; },
        onDone: () => {
          const v = say.value.trim();
          OSK.close();
          if (v) { say.value = ''; sendVoice(v); }
        },
      });
    };
    say.addEventListener('focus', bind);
    say.addEventListener('pointerdown', bind);
  }
});

function renderDevices(d) {
  if (!d) return;
  DEVICES = d;
  const bar = $('#devbar');
  bar.innerHTML = '';
  /* 大屏底栏不显示「房卡读写」状态（2026-12-26 需求） */
  (d.items || []).filter((it) => !/房卡/.test(it.label || '')).forEach((it) => {
    const s = document.createElement('div');
    s.className = 'dev ' + (it.present ? 'ok' : 'off');
    s.innerHTML = `<i class="dot"></i>${it.label}`;
    s.title = it.detail || '';
    bar.appendChild(s);
  });
  const sp = document.createElement('div'); sp.className = 'spacer'; bar.appendChild(sp);
  const v = document.createElement('div'); v.className = 'ver';
  const isAdmin = document.body.classList.contains('admin');
  v.textContent = (isAdmin && NET.ip) ? ('K1 · ' + NET.ip) : 'RISC-V K1 · Bianbu 2.3.5';
  v.title = (NET.ssid ? ('WiFi: ' + NET.ssid + '   ') : '') + 'ssh shiqi@' + (NET.host || 'shiqi.local');
  bar.appendChild(v);
}

/* ---------- 事件 ---------- */
async function poll() {
  try {
    const st = await api('/api/state', null);
    render(st);
  } catch (e) { /* ignore */ }
  try {
    const dv = await api('/api/devices', null);
    renderDevices(dv);
  } catch (e) { /* ignore */ }
}

function connectSSE() {
  const es = new EventSource('/api/events');
window.__ES = es;
  es.addEventListener('state', (e) => { try { render(JSON.parse(e.data).data); } catch (_) {} });
  es.addEventListener('scan', (e) => {
    let d = {};
    try { d = JSON.parse(e.data).data; } catch (_) {}
    flashScan(d.kind);
    toast('已识别 ' + (d.kind === 'rfid' ? '房卡 ' : '条码 ') + d.code);
    if (d.kind === 'rfid') { addMsg('（读到房卡 ' + d.code + '）', 'bot'); }
  });
  es.addEventListener('voice', (e) => {
    const d = JSON.parse(e.data).data;
    // 客房屏的对话不显示在一体机的语音面板里（双屏对话分开）
    if (d.source === 'room') return;
    addMsgOnce(d.id, d.text, 'me');
    addMsgOnce(d.id, d.reply, 'bot');
    // 双屏分工：客房语音对话显示在客房智能屏(/room)上，一体机不再自动弹语音面板
    // （仍可点右上角「语音服务」手动打开）
    // openSheet(true);
  });
  es.addEventListener('card_door', (e) => {
    let d = {};
    try { d = JSON.parse(e.data).data; } catch (_) {}
    const box = document.querySelector('#checkoutOk .co-ok-box');
    const mask = document.getElementById('checkoutOk');
    if (!mask) return;
    if (d && d.ok) {
      document.getElementById('coIcon').textContent = '✓';
      document.getElementById('coTitle').textContent = '退房成功';
      document.getElementById('coRoom').textContent = d.room || '';
      document.getElementById('coSub').textContent = '开门凭证已作废，欢迎再次光临';
      if (box) box.classList.remove('bad');
    } else {
      document.getElementById('coIcon').textContent = '!';
      document.getElementById('coTitle').textContent = '未找到入住记录';
      document.getElementById('coRoom').textContent = '';
      document.getElementById('coSub').textContent = '请确认房卡或到前台咨询';
      if (box) box.classList.add('bad');
    }
    mask.classList.add('on');
    clearTimeout(window.__coTimer);
    window.__coTimer = setTimeout(() => mask.classList.remove('on'), 6000);
  });  es.addEventListener('lock', (e) => {
    let d = {};
    try { d = JSON.parse(e.data).data; } catch (_) {}
    const t = (d.type || '').toUpperCase();
    if (t === 'DOOR') {
      toast(d.value === 'open' ? '门已打开' : '门已关闭');
    } else if (t === 'ALARM') {
      toast('门锁告警：' + d.value);
    } else if (t === 'CARD') {
      toast('门锁刷卡 ' + d.value);
    } else if (t === 'FP') {
      toast('指纹开门 #' + d.value);
    }
  });
  es.onerror = () => { es.close(); setTimeout(connectSSE, 3000); };
}

function flashScan(kind) {
  const el = $(kind === 'rfid' ? '#scr-idle' : '#scr-pay');
  if (el) { el.animate([{ filter: 'brightness(1.6)' }, { filter: 'brightness(1)' }], 350); }
}

let TOAST_TIMER = null;
function toast(text) {
  const t = $('#toast');
  if (!t) return;
  t.textContent = text;
  t.classList.add('on');
  if (TOAST_TIMER) clearTimeout(TOAST_TIMER);
  TOAST_TIMER = setTimeout(() => t.classList.remove('on'), 4000);
}

/* 退房键盘的数字行：每个字符占固定宽度（等宽格），否则 — 占位符(全角) 比数字宽，
   每输一位整行就变窄、居中后 .pinbox 跟着缩 —— 就是“输数字的时候一直变小”。 */
function setFixedCells(el, text) {
  if (!el) return;
  const frag = document.createDocumentFragment();
  for (const ch of String(text || '')) {
    const s = document.createElement('span');
    s.className = 'cell';
    s.textContent = ch;
    frag.appendChild(s);
  }
  el.innerHTML = '';
  el.appendChild(frag);
}

/* 退房失败弹窗：复用 checkoutOk 的居中弹框（红框 + ! 图标），自动消失；
   之前失败只把一行小字写在键盘下面，客人看不到，以为没反应。 */
function coFailPopup(title, sub, ms) {
  const ok = document.getElementById('checkoutOk');
  if (!ok) return;
  const box = ok.querySelector('.co-ok-box');
  const ic = document.getElementById('coIcon');
  const t = document.getElementById('coTitle');
  const r = document.getElementById('coRoom');
  const s = document.getElementById('coSub');
  if (ic) ic.textContent = '!';
  if (t) t.textContent = title || '退房未完成';
  if (r) r.textContent = '';
  if (s) s.textContent = sub || '';
  if (box) box.classList.add('bad');
  ok.classList.add('on');
  clearTimeout(window.__coTimer);
  window.__coTimer = setTimeout(() => {
    ok.classList.remove('on');
    if (box) box.classList.remove('bad');
    if (ic) ic.textContent = '✓';
  }, ms || 5000);
}

/* ---------- 交互 ---------- */
/* 顶部按钮统一用 pointerdown 绑定（这块触摸屏常常只出 pointerdown、不出 click）。
   bindTap 定义在下方，这里用内联等价写法，避免依赖加载顺序。 */
function tapBind(el, fn) {
  if (!el) return;
  let lastDown = 0;
  el.addEventListener('pointerdown', (ev) => {
    lastDown = Date.now();
    if (ev.cancelable) ev.preventDefault();
    fn(ev);
  }, { passive: false });
  el.addEventListener('click', (ev) => {
    if (Date.now() - lastDown < 800) return;
    ev.preventDefault();
    fn(ev);
  });
}

let __backBusy = false;
tapBind(document.getElementById('btnBack'), async () => {
  if (__backBusy) return;
  __backBusy = true;
  try { await api('/api/back', {}); } catch (_) {} finally { __backBusy = false; }
});
tapBind(document.getElementById('btnStart'), async () => {
  resetRoomGrid(); await api('/api/session/start');
});

$('#btnMockId').onclick = () => api('/api/idcard/mock');
/* 2026-12-26：付款页的「演示：模拟扫码支付」按钮已删除（正式流程只走扫码器付款码） */
$('#btnFinish').onclick = async () => { resetRoomGrid(); await api('/api/reset'); };   /* 只回待机，保留门锁凭证 */
$('#btnFace').onclick = async () => {
  const b = $('#btnFace'); b.disabled = true; b.textContent = '识别中…';
  let done = false;
  const guard = setTimeout(() => {
    if (done) return;
    b.disabled = false; b.textContent = '开始人脸核验';
    toast('摄像头无响应，请重试或联系工作人员');
  }, 12000);
  try {
    await api('/api/face', { capture: true });
  } catch (_) {
    toast('网络异常，请重试');
  } finally {
    done = true; clearTimeout(guard);
    b.disabled = false; b.textContent = '开始人脸核验';
  }
  setTimeout(() => { b.disabled = false; b.textContent = '开始人脸核验'; }, 800);
};

function resetRoomGrid() { const g = $('#roomGrid'); g.dataset.built = '0'; }

/* ---------- 呼叫前台 ---------- */
(function bindCallStaff() {
  const b = document.getElementById('btnCallStaff');
  if (!b) return;
  b.onclick = async () => {
    await api('/api/voice', { text: '呼叫前台，需要工作人员协助' });
    toast('已呼叫前台，请稍候');
  };
})();

/* ---------- 完成页开门码倒计时 ---------- */
(function bindDoneCountdown() {
  let timer = null;
  window.__startDoneCountdown = function (seconds) {
    const el = document.getElementById('doneCd');
    if (!el) return;
    clearInterval(timer);
    let left = seconds;
    const tick = () => {
      el.textContent = left > 0 ? '（' + left + 's）' : '';
      if (left-- <= 0) clearInterval(timer);
    };
    tick();
    timer = setInterval(tick, 1000);
  };
})();

/* 触摸屏点按钮常常只出 pointerdown、不出 click（现场实测），
   所以统一用 pointerdown 立即响应，click 作为兜底并去重。 */
function bindTap(el, fn) {
  let lastDown = 0;
  el.addEventListener('pointerdown', (ev) => {
    lastDown = Date.now();
    if (ev.cancelable) ev.preventDefault();   // 抑制 300ms click 延迟
    fn(ev);
  }, { passive: false });
  el.addEventListener('click', (ev) => {
    // 只屏蔽「同一次触摸」跟出来的 click，快速连按不受影响
    if (Date.now() - lastDown < 800) return;
    ev.preventDefault();
    fn(ev);
  });
}

/* ---------- 退房（待机页入口 + 房间列表） ---------- */
(function bindCheckout() {
  const sheet = () => $('#checkoutSheet');
  const listEl = () => $('#coList');

  function fill() {
    const rows = (STATE && STATE.inhouse) || [];
    const box = listEl();
    box.innerHTML = '';
    if (!rows.length) {
      box.innerHTML = '<div class="co-empty">当前没有在住订单</div>';
      return;
    }
    rows.slice(0, 20).forEach((o) => {
      const d = document.createElement('div');
      d.className = 'co-item';
      d.setAttribute('data-room', o.room || '');
      d.innerHTML = '<span>房间 <b>' + (o.room || '-') + '</b> · ' +
        (o.guest || '-') + ' · 码 ' + (o.lock_code || '-') + '</span><span>退房 ›</span>';
      box.appendChild(d);
    });
  }

  const btn = $('#btnCheckoutIdle');
  if (btn) window.__openCoSheet = () => { fill(); sheet().classList.add('on'); };

  const cl = $('#coClose');
  if (cl) cl.addEventListener('click', () => sheet().classList.remove('on'));

  const box = listEl();
  if (box) box.addEventListener('click', async (ev) => {
    const item = ev.target.closest ? ev.target.closest('.co-item') : null;
    if (!item) return;
    const room = item.getAttribute('data-room');
    if (!room) return;
    await api('/api/checkout', { room: room });
    toast('房间 ' + room + ' 已退房，凭证已作废');
    sheet().classList.remove('on');
  });
})();
/* ---------- 门锁键盘（板端本地校验） ---------- */
(function bindPinPad() {
  const mask = () => $('#pinPad');
  let buf = '';
  const disp = () => {
    const s = buf.padEnd(6, '—').split('').join(' ');
    $('#pinDisp').textContent = s;
  };
  const msg = (t, cls) => {
    const el = $('#pinMsg');
    el.textContent = t;
    el.className = 'pinmsg' + (cls ? ' ' + cls : '');
  };
  const co = $('#btnCheckout');
  if (co) {
    co.onclick = async () => {
      const r = await api('/api/checkout', {});
      toast((r && r.message) || '退房完成｜凭证已作废');
      resetRoomGrid();
    };
  }
  $('#btnDoorPad').onclick = () => {
    buf = '';
    disp();
    msg('输入开门码后按 #');
    mask().classList.add('on');
  };
  $('#btnPinClose').onclick = () => mask().classList.remove('on');
  document.querySelectorAll('#pinPad .pingrid button').forEach((b) => {
    bindTap(b, async () => {
      const k = b.dataset.k;
      if (k === '*') { buf = ''; disp(); msg('已清空'); return; }
      if (k === '#') {
        if (buf.length < 4) { msg('至少 4 位', 'bad'); return; }
        msg('校验中…');
        const r = await api('/api/lock/code', { pin: buf });
        if (r.ok) { msg('✓ 门锁已开启（板端校验通过）', 'ok'); }
        else { msg('✗ 开门码错误（板端拒绝）', 'bad'); }
        buf = '';
        disp();
        return;
      }
      if (buf.length < 6) { buf += k; disp(); }
    });
  });
})();

/* ---------- 长按左上角 logo 1.5 秒 → 退出确认 ---------- */
(function bindExit() {
  const brand = document.querySelector('.brand');
  const mask = () => $('#exitMask');
  let timer = null;
  brand.addEventListener('pointerdown', () => {
    clearTimeout(timer);
    timer = setTimeout(() => mask().classList.add('on'), 1500);
  });
  ['pointerup', 'pointerleave', 'pointercancel'].forEach((ev) =>
    brand.addEventListener(ev, () => clearTimeout(timer)));
  $('#btnExitCancel').onclick = () => mask().classList.remove('on');
  $('#btnExitOk').onclick = async () => {
    mask().classList.remove('on');
    await api('/api/kiosk/exit', {});
  };
})();

/* 摄像头不可用降级 */
$('#camImg').onerror = () => {
  if (STATE && STATE.camera_ok) return;   // 有摄像头时可能是瞬时抖动，不隐藏画面
  $('#camImg').style.display = 'none';
  $('#camFallback').style.display = 'block';
};

/* ---------- 语音面板 ---------- */
function openSheet(on) { $('#serviceSheet').classList.toggle('on', on); }
$('#btnService').onclick = () => openSheet(!$('#serviceSheet').classList.contains('on'));
$('#btnCloseService').onclick = () => openSheet(false);

function addMsg(text, who) {
  const c = $('#chat');
  const d = document.createElement('div');
  d.className = 'msg ' + who;
  d.textContent = text;
  c.appendChild(d);
  c.scrollTop = c.scrollHeight;
}

/* 同一条语音消息会从 HTTP 响应和 SSE 推送各来一次，按 id 去重 */
const MSG_SEEN = new Set();
function addMsgOnce(id, text, who) {
  if (!text && text !== 0) return;
  if (!id) { addMsg(text, who); return; }
  const key = id + '|' + who;
  if (MSG_SEEN.has(key)) return;
  MSG_SEEN.add(key);
  if (MSG_SEEN.size > 300) MSG_SEEN.clear();
  addMsg(text, who);
}

/* ---------- 流式大模型问答 ---------- */
const STREAM_BUBBLE = {};
function streamBubble(id) {
  let el = STREAM_BUBBLE[id];
  if (el && document.body.contains(el)) return el;
  const c = $('#chat');
  el = document.createElement('div');
  el.className = 'msg bot streaming';
  c.appendChild(el);
  c.scrollTop = c.scrollHeight;
  STREAM_BUBBLE[id] = el;
  return el;
}
(function bindStreamEvents() {
  const es = window.__ES;
  if (!es) return;
  es.addEventListener('chat_start', (e) => {
    let d = {};
    try { d = JSON.parse(e.data).data; } catch (_) {}
    addMsgOnce(d.id, d.text, 'me');
    streamBubble(d.id).textContent = '';
  });
  es.addEventListener('chat_chunk', (e) => {
    let d = {};
    try { d = JSON.parse(e.data).data; } catch (_) {}
    const el = streamBubble(d.id);
    el.textContent += (d.piece || '');
    const c = $('#chat');
    c.scrollTop = c.scrollHeight;
  });
  es.addEventListener('chat_done', (e) => {
    let d = {};
    try { d = JSON.parse(e.data).data; } catch (_) {}
    const el = STREAM_BUBBLE[d.id];
    if (el) { el.classList.remove('streaming'); delete STREAM_BUBBLE[d.id]; }
  });
})();

async function sendVoice(text) {
  if (!text.trim()) return;
  // 先走规则（开灯/送水等立即执行），没命中规则再走真正的流式大模型
  const r = await api('/api/voice', { text });
  // 注意：/api/voice 的 chat 分支已经把答案算好并播报了（reply 非空）。
  // 再调 /api/chat/stream 会重复问一次大模型 → 重复气泡 + 重复播报；
  // 只有确实没有应答（reply 为空）时才走流式兜底。
  if (r && r.kind === 'chat' && !r.cached && !r.reply) {
    await api('/api/chat/stream', { text });
    return;
  }
  addMsgOnce(r.id, r.text || text, 'me');
  addMsgOnce(r.id, r.reply || '（无应答）', 'bot');
}
$('#btnSend').onclick = () => { const v = $('#sayInput').value; $('#sayInput').value = ''; sendVoice(v); };
$('#sayInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('#btnSend').click(); });

$$('#quickCmds button').forEach((b) => { b.onclick = () => sendVoice(b.textContent); });

/* 客房助手：点一下听 3 秒，识别里必须含"小芯"才执行 */
$('#btnRoom').onclick = async () => {
  const b = $('#btnRoom');
  if (!b || b.dataset.busy === '1') return;
  b.dataset.busy = '1';
  b.classList.add('rec');
  b.textContent = '🛏 我在听…';
  const timers = [
    setTimeout(() => { b.textContent = '🛏 识别中…'; }, 2600),
    setTimeout(() => { b.textContent = '🛏 处理中…'; }, 5000),
  ];
  try {
    const r = await api('/api/assistant/listen', { seconds: 3, source: 'kiosk' });
    if (r && r.text) {
      addMsgOnce((r.id || Date.now()) + '-r', r.text, 'me');
      addMsgOnce((r.id || Date.now()) + '-ra', r.reply || '（没有听到小芯）', 'bot');
    } else {
      addMsg((r && r.reply) || '没听清，请再说一次', 'bot');
    }
  } catch (e) {
    addMsg('客房助手调用失败', 'bot');
  } finally {
    timers.forEach(clearTimeout);
    b.classList.remove('rec');
    b.textContent = '🛏 小芯';
    b.dataset.busy = '0';
  }
};

/* 麦克风：点一下开始听，说完自动停 -> SenseVoice 识别 -> 大模型回答 */
$('#btnMic').onclick = async () => {
  const b = $('#btnMic');
  if (!b || b.dataset.busy === '1') return;
  b.dataset.busy = '1';
  b.classList.add('rec');
  b.textContent = '🎙 我在听…';
  // 进度提示：让用户知道机器在干活，避免以为卡死
  const timers = [
    setTimeout(() => { b.textContent = '🔍 识别中…'; }, 2200),
    setTimeout(() => { b.textContent = '🧠 思考中…'; }, 4800),
    setTimeout(() => { b.textContent = '🔊 正在回复…'; }, 9000),
  ];
  try {
    const r = await api('/api/voice/listen', { seconds: 2 });
    if (r && r.text) {
      addMsgOnce(r.id, r.text, 'me');
      addMsgOnce(r.id, r.reply || '（没听清，请再说一次）', 'bot');
    } else {
      addMsg((r && r.reply) || '没听清，请再说一次', 'bot');
    }
  } catch (e) {
    addMsg('语音识别调用失败，请检查麦克风', 'bot');
  } finally {
    timers.forEach(clearTimeout);
    b.classList.remove('rec');
    b.textContent = '🎙 说话';
    b.dataset.busy = '0';
  }
};

/* ---------- 时钟 ---------- */
function tick() {
  const d = new Date();
  $('#clock').textContent = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

/* ---------- 支付二维码（装饰用 canvas） ---------- */
function drawQr() {
  const c = $('#payQr'); if (!c) return;
  const ctx = c.getContext('2d');
  const n = 25, s = c.width / n;
  ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, c.width, c.height);
  ctx.fillStyle = '#101a33';
  let seed = 7;
  const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
  for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
    if (rnd() > 0.52) ctx.fillRect(x * s, y * s, s, s);
  }
  const corner = (ox, oy) => {
    ctx.fillStyle = '#101a33'; ctx.fillRect(ox, oy, s * 7, s * 7);
    ctx.fillStyle = '#fff'; ctx.fillRect(ox + s, oy + s, s * 5, s * 5);
    ctx.fillStyle = '#101a33'; ctx.fillRect(ox + s * 2, oy + s * 2, s * 3, s * 3);
  };
  corner(0, 0); corner(c.width - s * 7, 0); corner(0, c.height - s * 7);
}

/* ---------- 启动 ---------- */
fit(); tick(); setInterval(tick, 10000);
drawQr();
poll();
setInterval(poll, 3000);
connectSSE();

/* 诊断：上报视口与主按钮位置（排查触摸坐标） */
setTimeout(() => {
  try {
    const b = $('#btnStart').getBoundingClientRect();
    fetch('/api/debug/click', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ev: 'rect', x: Math.round(b.left), y: Math.round(b.top),
                             type: `${window.innerWidth}x${window.innerHeight}@${window.devicePixelRatio}`,
                             target: `${Math.round(b.width)}x${Math.round(b.height)}` })
    });
  } catch (_) {}
}, 1200);
/* 触摸日志：仅 ?debug=1 时启用。
   否则每次点击都会多发两个请求，后端忙时会明显拖慢键盘响应。 */
if (/[?&]debug=1/.test(location.search)) {
document.addEventListener('pointerdown', (e) => {
  try {
    fetch('/api/debug/click', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ x: e.clientX, y: e.clientY, type: e.pointerType, ev: 'down',
                             target: (e.target && (e.target.id || e.target.className)) || '' })
    });
  } catch (_) {}
}, true);
document.addEventListener('click', (e) => {
  try {
    fetch('/api/debug/click', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ x: e.clientX, y: e.clientY, type: e.pointerType, ev: 'click',
                             target: (e.target && (e.target.id || e.target.className)) || '' })
    });
  } catch (_) {}
}, true);
}


/* 前台模式：URL 带 ?staff=1 才显示调试按钮 */
if (/[?&]staff=1/.test(location.search)) document.body.classList.add('staff');
if (/[?&]admin=1/.test(location.search)) {
  document.body.classList.add('staff');
  document.body.classList.add('admin');
}


/* 退房入口：明确引导 */
(function bindCoGuide() {
  const entry = document.getElementById('btnCheckoutIdle');
  const guide = document.getElementById('coGuide');
  const sheet = document.getElementById('checkoutSheet');
  if (!entry || !guide) return;
  /* 点「我要退房」时让后端播报怎么退房 */
  entry.addEventListener('click', () => {
    try { api('/api/checkout/guide', {}); } catch (_) {}
  });

  entry.onclick = () => {
    try { api('/api/checkout/guide', {}); } catch (_) {}
    if (window.__openCoPhone) window.__openCoPhone();
    else guide.classList.add('on');
  };
  const close = document.getElementById('coGuideClose');
  if (close) close.onclick = () => guide.classList.remove('on');
  const pick = document.getElementById('coGuidePick');
  if (pick) pick.onclick = () => {
    guide.classList.remove('on');
    if (window.__openCoSheet) window.__openCoSheet();
    else if (sheet) sheet.classList.add('on');
  };
  guide.onclick = (e) => { if (e.target === guide) guide.classList.remove('on'); };
})();

/* 调试：?co=1 直接打开退房引导 */
if (/[?&]co=1/.test(location.search)) {
  const g = document.getElementById('coGuide');
  if (g) setTimeout(() => g.classList.add('on'), 300);
}

/* 无卡退房：输入开门码 */
(function bindCoCode() {
  const mask = document.getElementById('coCode');
  const disp = document.getElementById('coCodeDisp');
  const msg = document.getElementById('coCodeMsg');
  const pick = document.getElementById('coGuidePick');
  const closeBtn = document.getElementById('coCodeClose');
  const guide = document.getElementById('coGuide');
  if (!mask || !pick) return;

  let buf = '';
  const render = () => {
    setFixedCells(disp, buf.padEnd(6, '·'));
  };

  const open = () => {
    buf = '';
    render();
    msg.textContent = '请输入入住时显示的 6 位开门码';
    mask.classList.add('on');
  };

  pick.onclick = () => {
    if (guide) guide.classList.remove('on');
    open();
  };
  if (closeBtn) closeBtn.onclick = () => mask.classList.remove('on');

  const submit = async () => {
    if (buf.length !== 6) { msg.textContent = '请输入完整的 6 位开门码'; return; }
    const r = await api('/api/checkout', { pin: buf });
    if (r && r.ok) {
      mask.classList.remove('on');
      const box = document.querySelector('#checkoutOk .co-ok-box');
      document.getElementById('coIcon').textContent = '✓';
      document.getElementById('coTitle').textContent = '退房成功';
      document.getElementById('coRoom').textContent = r.room || '';
      document.getElementById('coSub').textContent = '开门凭证已作废，欢迎再次光临';
      if (box) box.classList.remove('bad');
      const ok = document.getElementById('checkoutOk');
      if (ok) {
        ok.classList.add('on');
        clearTimeout(window.__coTimer);
        window.__coTimer = setTimeout(() => ok.classList.remove('on'), 6000);
      }
    } else {
      msg.textContent = (r && r.msg) || '开门码不正确';
      buf = '';
      render();
      try { coFailPopup('退房未完成', (r && r.msg) || '开门码不正确', 4500); } catch (_) {}
    }
  };

  mask.querySelectorAll('.pingrid button').forEach((b) => {
    bindTap(b, () => {
      const k = b.dataset.c;
      if (k === '*') buf = buf.slice(0, -1);
      else if (k === '#') { submit(); return; }
      else if (buf.length < 6) buf += k;
      render();
    });
  });
})();

/* 退房：凭手机号（替代原刷卡退房） */
(function bindCoPhone() {
  const mask = document.getElementById('coPhone');
  if (!mask) return;
  const disp = document.getElementById('coPhoneDisp');
  const msgEl = document.getElementById('coPhoneMsg');
  let buf = '';

  const render = () => { setFixedCells(disp, buf.padEnd(11, '—')); };
  const msg = (t, bad) => {
    msgEl.textContent = t;
    msgEl.className = 'pinmsg' + (bad ? ' err' : '');
  };

  window.__openCoPhone = () => {
    buf = '';
    render();
    msg('请输入办理入住时登记的手机号');
    mask.classList.add('on');
  };

  const close = document.getElementById('coPhoneClose');
  if (close) close.onclick = () => mask.classList.remove('on');

  const toCode = document.getElementById('coPhoneCode');
  if (toCode) toCode.onclick = () => {
    mask.classList.remove('on');
    const g = document.getElementById('coGuidePick');
    if (g) g.click();
  };

  const submit = async () => {
    if (buf.length !== 11) { msg('请输入完整的 11 位手机号', true); return; }
    msg('正在办理…');
    let r = null;
    try {
      r = await api('/api/checkout', { phone: buf });
    } catch (_) {
      msg('网络异常，请重试', true);
      return;
    }
    if (!r || !r.ok) {
      msg((r && r.msg) || '退房失败，请核对手机号', true);
      buf = '';
      render();
      try { coFailPopup('退房未完成', (r && r.msg) || '退房失败，请核对手机号', 4500); } catch (_) {}
      return;
    }
    mask.classList.remove('on');
    const ok = document.getElementById('checkoutOk');
    const boxOk = ok ? ok.querySelector('.co-ok-box') : null;
    if (boxOk) boxOk.classList.remove('bad');
    const icon = document.getElementById('coIcon');
    if (icon) icon.textContent = '✓';
    document.getElementById('coTitle').textContent = '退房成功';
    document.getElementById('coRoom').textContent = r.room || '';
    document.getElementById('coSub').textContent = '开门凭证已作废，欢迎再次光临';
    if (ok) {
      ok.classList.add('on');
      clearTimeout(window.__coTimer);
      window.__coTimer = setTimeout(() => ok.classList.remove('on'), 6000);
    }
    try { resetRoomGrid(); } catch (_) {}
  };

  mask.querySelectorAll('.pingrid button').forEach((b) => {
    bindTap(b, () => {
      const k = b.dataset.p;
      if (k === 'del') { buf = buf.slice(0, -1); render(); return; }
      if (k === 'ok') { submit(); return; }
      if (buf.length < 11) { buf += k; render(); }
      if (buf.length === 11) submit();
    });
  });
})();

/* 调试：?cocode=1 直接打开开门码键盘 */
if (/[?&]cocode=1/.test(location.search)) {
  setTimeout(() => {
    const p = document.getElementById('coGuidePick');
    if (p) p.click();
  }, 400);
}

/* 客房环境（智能家居板） */
(function bindHomeEnv() {
  const $id = (x) => document.getElementById(x);

  const paint = (d) => {
    if (!d) return;
    const data = d.data || {};
    const online = !!d.online;
    const dot = $id('envDot'), st = $id('envState');
    if (dot) dot.classList.toggle('on', online);
    if (st) st.textContent = online ? (d.firmware || '在线') : '未连接';

    const t = data.temp, h = data.hum, l = data.lux, g = data.gas;
    if ($id('envTemp')) $id('envTemp').textContent = (t == null || t < -90) ? '--' : t.toFixed(1);
    if ($id('envHum')) $id('envHum').textContent = (h == null || h < 0) ? '--' : h.toFixed(1);
    if ($id('envLux')) $id('envLux').textContent = (l == null || l < 0) ? '--' : l;
    if ($id('envGas')) $id('envGas').textContent = (g == null) ? '--' : g;
    if ($id('envPir')) $id('envPir').textContent = data.pir ? '有人' : '无人';
    if ($id('envPir')) $id('envPir').style.color = data.pir ? '#ff7a8a' : '#8fa4c8';
    if ($id('envLight')) {
      const lit = !!data.light;
      $id('envLight').textContent = lit ? '已开' : '已关';
      $id('envLight').style.color = lit ? '#ffc46b' : '#8fa4c8';
    }
    if ($id('envFan')) {
      const f = data.fan || 0;
      $id('envFan').textContent = f ? ('开 ' + f) : '开';
    }

    const chip = $id('envChip');
    if (chip) chip.textContent = ((t == null || t < -90) ? '--' : t.toFixed(1)) + '°C · ' +
      ((h == null || h < 0) ? '--' : h.toFixed(1)) + '%';

    const panel = $id('homeEnv');
    if (panel) panel.classList.toggle('alarm', !!(d.alarm || (g && g > 2500)));
    if ($id('envGas')) $id('envGas').style.color = (g && g > 2500) ? '#ff7a8a' : '#eaf2ff';
  };

  const refresh = async () => {
    try {
      const r = await fetch('/api/home');
      paint(await r.json());
    } catch (_) { }
  };

  const post = async (url, body) => {
    try { await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) }); } catch (_) { }
    refresh();
  };

  const on = (id, fn) => { const b = $id(id); if (b) b.onclick = fn; };
  on('btnEnvLightOn', () => { post('/api/home/light', { on: true }); toast('已开灯'); });
  on('btnEnvLightOff', () => { post('/api/home/light', { on: false }); toast('已关灯'); });
  on('btnEnvFanOn', () => { post('/api/home/fan', { duty: 60 }); toast('风扇已开'); });
  on('btnEnvFanOff', () => { post('/api/home/fan', { duty: 0 }); toast('风扇已关'); });

  setInterval(refresh, 5000);
  refresh();

  /* 燃气报警实时推送 */
  try {
    es.addEventListener('home_alarm', (e) => {
      let d = {};
      try { d = JSON.parse(e.data).data || {}; } catch (_) { }
      toast('⚠ 燃气浓度超标（' + (d.gas || '?') + '），已自动生成工单');
    });
    es.addEventListener('home_pir', (e) => {
      let d = {};
      try { d = JSON.parse(e.data).data || {}; } catch (_) { }
      if (d.pir) toast('客房检测到有人');
    });
  } catch (_) { }
})();

/* 调试：?svc=1 直接打开语音服务面板 */
if (/[?&]svc=1/.test(location.search)) {
  setTimeout(() => {
    const b = document.getElementById('btnService');
    if (b) b.click();
  }, 500);
}

/* 长按 logo 3 秒进入前台模式（现场无法输 URL 时用） */
(function bindStaffLongPress() {
  const logo = document.querySelector('.brand .logo');
  if (!logo) return;
  /* 长按 logo：只负责"退出应用"（管理员入口见下方 5 连点版本号） */
  let t = null;
  const start = () => {
    clearTimeout(t);
    t = setTimeout(() => {
      document.body.classList.add('staff');
    }, 3000);
  };
  const stop = () => clearTimeout(t);
  logo.addEventListener('mousedown', start);
  logo.addEventListener('touchstart', start, { passive: true });
  logo.addEventListener('mouseup', stop);
  logo.addEventListener('mouseleave', stop);
  logo.addEventListener('touchend', stop);
})();


/* 摄像头流保护：4 秒内没出画就切到降级提示，并停止重试，避免渲染进程空转 */
(function guardCamStream() {
  const img = document.getElementById('camImg');
  const fb = document.getElementById('camFallback');
  if (!img) return;
  let tries = 0;

  const showFallback = (msg) => {
    img.style.display = 'none';
    if (fb) { fb.style.display = 'flex'; fb.textContent = msg || '摄像头暂时不可用'; }
  };

  img.addEventListener('load', () => {
    tries = 0;
    clearTimeout(window.__camTimer);
    img.style.display = '';
    if (fb) fb.style.display = 'none';
  });

  img.addEventListener('error', () => {
    tries += 1;
    if (tries >= 2) { showFallback('摄像头暂时不可用，请联系工作人员'); return; }
    setTimeout(() => { img.src = img.dataset.src + '?t=' + Date.now(); }, 1500);
  });

  window.__guardCam = () => {
    clearTimeout(window.__camTimer);
    window.__camTimer = setTimeout(() => {
      if (!img.complete || img.naturalWidth === 0) {
        showFallback('摄像头画面加载超时');
        img.removeAttribute('src');   /* 断开流，防止无限重连 */
      }
    }, 4000);
  };
})();


/* ---------- 管理员模式：任意房间退房 ---------- */
(function bindAdminMode() {
  const $id = (x) => document.getElementById(x);

  /* 退出管理员模式 */
  const badge = $id('adminBadge');
  if (badge) badge.onclick = () => {
    document.body.classList.remove('admin');
    document.body.classList.remove('staff');
    if (typeof renderDevices === 'function') renderDevices(DEVICES);
    const s = $id('checkoutSheet'); if (s) s.classList.remove('on');
    const c = $id('coConfirm'); if (c) c.classList.remove('on');
    try { if (STATE) render(STATE); } catch (_) {}
    try { toast('已退出管理员模式'); } catch (_) {}
  };

  /* 打开退房管理 */
  const btn = $id('btnAdminCheckout');
  if (btn) btn.onclick = () => {
    if (window.__openCoSheet) window.__openCoSheet();
  };

  /* 点房间 -> 先确认，再退房 */
  let pendingRoom = null;
  const list = $id('coList');
  if (list) {
    list.addEventListener('click', (ev) => {
      const item = ev.target.closest ? ev.target.closest('.co-item') : null;
      if (!item) return;
      /* 只接管管理员模式下的点击；普通模式保持原逻辑 */
      if (!document.body.classList.contains('admin')) return;
      ev.stopPropagation();
      ev.preventDefault();
      pendingRoom = item.getAttribute('data-room') || null;
      if (!pendingRoom) return;
      const txt = $id('coConfirmTxt');
      if (txt) txt.textContent = '确定为房间 ' + pendingRoom + ' 退房吗？';
      const s = $id('checkoutSheet'); if (s) s.classList.remove('on');
      const c = $id('coConfirm'); if (c) c.classList.add('on');
    }, true);   /* 捕获阶段先处理，避免和原逻辑冲突 */
  }

  const cancel = $id('coCancelBtn');
  if (cancel) cancel.onclick = () => {
    const c = $id('coConfirm'); if (c) c.classList.remove('on');
    const s = $id('checkoutSheet'); if (s) s.classList.add('on');
  };

  const ok = $id('coOkBtn');
  if (ok) ok.onclick = async () => {
    const c = $id('coConfirm'); if (c) c.classList.remove('on');
    if (!pendingRoom) return;
    const room = pendingRoom;
    pendingRoom = null;
    try {
      const r = await api('/api/checkout', { room: room });
      if (r && r.ok === false) {
        toast('房间 ' + room + ' 退房失败，请重试');
      } else {
        toast('房间 ' + room + ' 已退房，凭证已作废');
      }
    } catch (_) {
      toast('网络异常，退房失败');
    }
  };
})();


/* 调试：?cosheet=1 自动打开退房列表 */
if (/[?&]cosheet=1/.test(location.search)) {
  setTimeout(() => {
    if (window.__openCoSheet) window.__openCoSheet();
  }, 1500);
}


/* ---------- 管理员入口：连点右下角版本号 5 次 ---------- */
(function bindAdminGesture() {
  let taps = 0;
  let timer = null;

  document.addEventListener('click', (ev) => {
    const t = ev.target;
    if (!t || !t.classList || !t.classList.contains('ver')) return;
    taps += 1;
    clearTimeout(timer);
    timer = setTimeout(() => { taps = 0; }, 2500);
    if (taps >= 5) {
      taps = 0;
      document.body.classList.add('staff');
      document.body.classList.add('admin');
      if (typeof renderDevices === 'function') renderDevices(DEVICES);
      try { if (STATE) render(STATE); } catch (_) {}
      try { toast('已进入管理员模式'); } catch (_) {}
    }
  });
})();


/* ---------- 底部显示当前 IP ---------- */
(function showNet() {
  const paint = (d) => {
    if (!d) return;
    NET = { ip: d.ip || '', ssid: d.ssid || '', host: d.host || 'shiqi.local' };
    renderDevices(DEVICES);      /* 重建 devbar，带上 IP */
  };
  const load = async () => {
    try {
      const r = await fetch('/api/net');
      paint(await r.json());
    } catch (_) {}
  };
  load();
  setInterval(load, 60000);
})();


/* ---------- 人脸：点「立即识别」→ 5 秒后进入下一步 ---------- */
(function bindFaceCapture() {
  const btn = document.getElementById('btnFace');
  if (!btn) return;
  if (btn.dataset.bound === '1') return;
  btn.dataset.bound = '1';

  btn.addEventListener('click', async () => {
    if (btn.disabled) return;
    if (!STATE || STATE.step !== 'face') return;

    btn.disabled = true;
    const hint = document.getElementById('faceHint');
    const old = hint ? hint.textContent : '';
    /* 立刻发起比对（本机模型约 3~5 秒），期间显示进度 */
    if (hint) { hint.textContent = '正在比对… 请保持不动'; hint.style.color = ''; }

    const doVerify = async () => {
      let res = null;
      try {
        res = await api('/api/face', { capture: true });
      } catch (_) {}
      const st = res || STATE || {};
      const f0 = (st.face && typeof st.face === 'object') ? st.face : {};
      if (st.step && st.step !== 'face') {
        /* 通过：页面会切走；顺手 toast 一下结果（相似度/有效帧/耗时） */
        try {
          toast('人脸核验通过 · 相似度 ' + (f0.score != null ? Number(f0.score).toFixed(2) : '--')
                + ' · ' + (f0.valid != null ? (f0.valid + '/' + f0.frames + ' 帧') : '')
                + ' · ' + ((Number(f0.ms || 0)) / 1000).toFixed(2) + 's');
        } catch (_) {}
        return;
      }
      /* 没通过：恢复按钮并说明原因 + 展示明细（有效帧/相似度/判定/耗时） */
      btn.disabled = false;
      btn.textContent = '重新识别';
      const f = (st.face && typeof st.face === 'object') ? st.face : ((st.face_info) || {});
      paintFaceInfo(f);
      const why = f.reason || st.face_reason || '未通过，请正对摄像头再试一次';
      if (hint) {
        hint.textContent = why;
        hint.style.color = (f.decision === 'review') ? '#ffb020' : '#ff9aa8';
      }
      if (f.decision === 'review' && STATE) { STATE.face_review = true; try { render(st); } catch (_) {} }
    };

    doVerify();
  });
})();


/* ---------- 灰区 → 转人工复核（仅 staff/admin 模式可操作） ---------- */
(function bindFaceReview() {
  const btn = document.getElementById('btnFaceReview');
  if (!btn) return;
  btn.addEventListener('click', async () => {
    if (!document.body.classList.contains('staff')) {
      try { toast('请工作人员操作'); } catch (_) {}
      return;
    }
    if (!STATE || STATE.step !== 'face' || !STATE.face_review) return;
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await api('/api/face/review', { approve: true, by: 'staff' });
      if (r && r.step) {
        render(r);
        try { toast('人工复核通过，继续办理'); } catch (_) {}
      }
    } catch (_) {}
    btn.disabled = false;
  });
})();

/* ---------- 待处理页：返回待机 ---------- */
(function bindPendingFinish() {
  const b = document.getElementById('btnPendFinish');
  if (!b) return;
  b.addEventListener('click', async () => {
    try { const r = await api('/api/reset', {}); if (r && r.step) render(r); } catch (_) {}
  });
})();

/* ---------- 人脸页：跳过人脸（测试用，按下即触发） ----------
   现场实测：这块触摸屏点这个按钮只产生 pointerdown，不产生 click，
   所以改成 pointerdown 直接触发（click 保留做兜底）。 */
(function bindFaceSkip() {
  let busy = false;

  async function doSkip() {
    if (busy) return;
    if (!STATE || STATE.step !== 'face') {
      try { toast('当前不在人脸页'); } catch (_) {}
      return;
    }
    busy = true;
    const btn = document.getElementById('btnFaceSkip');
    if (btn) btn.disabled = true;
    const hint = document.getElementById('faceHint');
    if (hint) { hint.textContent = '测试模式：正在跳过…'; hint.style.color = '#ffd28a'; }
    try { toast('已跳过人脸比对'); } catch (_) {}
    try {
      const r = await api('/api/face', { skip: true });
      if (!r || !r.step) throw new Error('no response');
      busy = false;
      if (btn) btn.disabled = false;
    } catch (e) {
      busy = false;
      if (btn) btn.disabled = false;
      if (hint) { hint.textContent = '跳过失败，请重试'; }
    }
  }

  function isSkip(t) {
    return !!(t && t.closest && t.closest('#btnFaceSkip'));
  }

  let lastRun = 0;
  document.addEventListener('pointerdown', (ev) => {
    if (!isSkip(ev.target)) return;
    ev.preventDefault();
    const now = Date.now();
    if (now - lastRun < 800) return;   // 防止同一次点击触发两次
    lastRun = now;
    doSkip();
  }, true);
})();

/* ---------- 交互性能探针（只在“慢”的时候上报 [ui] lag，平时几乎零开销） ---------- */
(function perfProbe() {
  const post = (ev, ms, target) => {
    try {
      fetch('/api/debug/click', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ev: ev, x: Math.round(ms), y: 0, type: 'perf', target: (target || '') + '' }) });
    } catch (_) {}
  };
  try {
    new PerformanceObserver((list) => {
      list.getEntries().forEach((e) => { if (e.duration > 120) post('longtask', e.duration, (STATE && STATE.step) || ''); });
    }).observe({ entryTypes: ['longtask'] });
  } catch (_) {}
  let last = performance.now();
  setInterval(() => {
    const now = performance.now();
    const lag = now - last - 300;
    last = now;
    if (lag > 120) post('lag', lag, (STATE && STATE.step) || '');
  }, 300);
  document.addEventListener('pointerdown', (e) => {
    const t = e.target;
    if (!t || !t.closest) return;
    if (!t.closest('.osk-key') && !t.closest('.pingrid button') && !t.closest('.room')) return;
    const t0 = performance.now();
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const dt = performance.now() - t0;
      if (dt > 80) post('keylag', dt,
        ((t.dataset && (t.dataset.k || t.dataset.p || t.dataset.room || '')) || '?') + '@' + ((STATE && STATE.step) || ''));
    }));
  }, true);
})();


/* ---------- 内部测试：三击底部状态栏的「身份证」或「摄像头」 → 身份证/人脸测试面板 ---------- */
(function bindTestMode() {
  let taps = 0, tapTimer = null, pollT = null;
  const $id = (x) => document.getElementById(x);

  function paint(t) {
    t = t || {};
    const st = $id('tpStatus');
    if (st) st.textContent = t.active ? ('测试中 · 摄像头' + (t.camera_ok ? '已就绪' : '未就绪')) : '';
    const card = t.card || null;
    const cEl = $id('tpCard');
    const cImg = $id('tpCardImg');
    if (card) {
      cEl.textContent = card.name + '  ' + card.idno + '  ·  ' +
        new Date(card.ts * 1000).toTimeString().slice(0, 8);
      if (card.photo && cImg.dataset.ts !== String(card.ts)) {
        cImg.src = card.photo; cImg.dataset.ts = String(card.ts);
      }
    } else if (cEl) {
      cEl.textContent = '把身份证放到读卡区…（可反复换卡）';
    }
    const fr = t.face;
    if (fr) {
      $id('tpFaceRes').textContent = '判定 ' + (fr.decision || '—') +
        ' · 相似度 ' + Number(fr.score || 0).toFixed(3) +
        ' · 有效帧 ' + (fr.valid || 0) + '/' + (fr.frames || 0) +
        ' · 耗时 ' + (fr.ms || 0) + 'ms · ' + (fr.reason || '');
    }
  }

  async function pollTest() {
    try {
      const r = await fetch('/api/test/state', { cache: 'no-store' });
      paint(await r.json());
    } catch (_) {}
  }

  async function openTest() {
    const p = $id('testPanel'); if (!p) return;
    p.classList.add('on');
    try {
      await fetch('/api/test/start', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: 'both' }) });
    } catch (_) {}
    const cam = $id('tpCam');
    cam.src = '/api/camera/stream?t=' + Date.now();
    $id('tpCard').textContent = '把身份证放到读卡区…（可反复换卡）';
    $id('tpFaceRes').textContent = '—';
    const im = $id('tpCardImg'); im.removeAttribute('src'); im.dataset.ts = '';
    if (pollT) clearInterval(pollT);
    pollT = setInterval(pollTest, 700);
    pollTest();
  }

  async function closeTest() {
    const p = $id('testPanel'); if (!p) return;
    p.classList.remove('on');
    if (pollT) { clearInterval(pollT); pollT = null; }
    const cam = $id('tpCam'); if (cam) cam.removeAttribute('src');
    try {
      await fetch('/api/test/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    } catch (_) {}
  }

  /* 三击底栏里的「身份证」或「摄像头」（device 状态项）→ 打开内部测试面板 */
  document.addEventListener('pointerdown', (ev) => {
    const el = ev.target && ev.target.closest ? ev.target.closest('.dev') : null;
    if (!el) return;
    const txt = (el.textContent || '');
    if (txt.indexOf('身份证') < 0 && txt.indexOf('摄像头') < 0) return;
    taps += 1;
    clearTimeout(tapTimer);
    tapTimer = setTimeout(() => { taps = 0; }, 1500);
    if (taps >= 3) {
      taps = 0;
      clearTimeout(tapTimer);
      openTest();
    }
  });

  const c = $id('tpClose'); if (c) c.onclick = () => closeTest();
  const fb = $id('tpFaceBtn');
  if (fb) fb.onclick = async () => {
    fb.disabled = true; fb.textContent = '比对中…';
    try {
      const r = await fetch('/api/test/face', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ frames: 3 }) });
      const d = await r.json();
      const res = (d && d.result) || {};
      $id('tpFaceRes').textContent = '判定 ' + (res.decision || '—') +
        ' · 相似度 ' + Number(res.score || 0).toFixed(3) +
        ' · 有效帧 ' + (res.valid || 0) + '/' + (res.frames || 0) +
        ' · 耗时 ' + (res.ms || 0) + 'ms · ' + (res.reason || '');
    } catch (_) {
      $id('tpFaceRes').textContent = '比对请求失败';
    }
    fb.disabled = false; fb.textContent = '开始人脸比对';
  };
})();
