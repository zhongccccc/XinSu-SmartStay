/* 芯宿·智控 —— 客房智能屏（DSI 原屏 / 800×480） */
(function () {
  'use strict';

  var ROOM = (new URLSearchParams(location.search).get('room') || '8801').trim();
  function $(s) { return document.querySelector(s); }
  function $$(s) { return Array.prototype.slice.call(document.querySelectorAll(s)); }

  /* ---------- 自适应缩放 ---------- */
  function fit() {
    var sw = window.innerWidth, sh = window.innerHeight;
    var st = $('#stage');
    if (sw > 800.5 || sh > 480.5) {
      /* 窗口比面板大（启动偶发没拿到 800×480 全屏时）→ 不再放大，1:1 贴左上，
         避免整屏被放大裁切（“占比奇怪”）。正常 800×480 全屏不会走到这里。 */
      st.style.left = '0'; st.style.top = '0';
      st.style.transform = 'translate(0,0) scale(1)';
      return;
    }
    st.style.left = '50%'; st.style.top = '50%';
    var s = Math.min(sw / 800, sh / 480);
    st.style.transform = 'translate(-50%,-50%) scale(' + s + ')';
  }
  window.addEventListener('resize', fit);
  fit();

  /* ---------- 基础工具 ---------- */
  function getJSON(path) {
    return fetch(path, { cache: 'no-store' }).then(function (r) {
      if (!r.ok) throw new Error('http ' + r.status);
      return r.json();
    });
  }
  function postJSON(path, body, timeoutMs) {
    /* 2026-12-26：加超时（之前 fetch 无超时，请求一挂住 → BUSY 永远不清 → 全部按钮点不动） */
    var ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (_) {} }, timeoutMs || 15000) : null;
    return fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      signal: ctrl ? ctrl.signal : undefined
    }).then(function (r) { return r.json(); })
      .then(function (d) { if (timer) clearTimeout(timer); return d; },
            function (e) { if (timer) clearTimeout(timer); throw e; });
  }

  var TOAST_T = null;
  function toast(msg) {
    var el = $('#toast');
    el.textContent = msg || '';
    el.classList.add('on');
    if (TOAST_T) clearTimeout(TOAST_T);
    TOAST_T = setTimeout(function () { el.classList.remove('on'); }, 3000);
  }

  /* ---------- 时钟 ---------- */
  function tick() {
    var d = new Date();
    var hh = ('0' + d.getHours()).slice(-2);
    var mm = ('0' + d.getMinutes()).slice(-2);
    $('#clock').textContent = hh + ':' + mm;
  }
  tick();
  setInterval(tick, 5000);

  $('#roomLabel').textContent = ROOM + ' 房 · 小芯语音助手';
  $('#iRoom').textContent = ROOM;

  /* ---------- 房号实时跟随一体机最新入住（2026-12-27） ----------
     客房屏原来把房号写死成 URL 里的 ?room=8801；现在每次轮询 /api/state，
     取 inhouse 的第一条（inhouse_orders() 按订单 id 倒序 = 最新入住那间）→ 实时改 ROOM。 */
  function applyRoom(no) {
    no = (no || '').trim();
    if (!no || no === ROOM) return;
    ROOM = no;
    var rl = $('#roomLabel'); if (rl) rl.textContent = ROOM + ' 房 · 小芯语音助手';
    var ir = $('#iRoom'); if (ir) ir.textContent = ROOM;
  }
  function refreshRoomBind() {
    return getJSON('/api/state').then(function (st) {
      var ih = st && st.inhouse;
      if (ih && ih.length && ih[0]) {
        var no = ih[0].room || ih[0].room_no || '';
        if (no) applyRoom(String(no));
      }
    }).catch(function () {});
  }
  refreshRoomBind();
  setInterval(refreshRoomBind, 2000);

  /* ============================================================
     环境数据 / 设备状态
     ============================================================ */
  var HOME = null;

  function renderHome() {
    var d = HOME || {};
    var x = d.data || {};
    var online = !!d.online;
    var pill = $('#connPill');
    pill.classList.toggle('ok', online);
    pill.classList.toggle('bad', !online);
    $('#connText').textContent = online ? '板卡在线' : '板卡离线';

    $('#vTemp').textContent = (x.temp == null) ? '--' : Number(x.temp).toFixed(1);
    $('#vHum').textContent = (x.hum == null) ? '--' : Math.round(Number(x.hum));
    $('#vLux').textContent = (x.lux == null) ? '--' : Math.round(Number(x.lux));
    $('#vGas').textContent = (x.gas == null) ? '--' : Math.round(Number(x.gas));

    var gasBad = !!d.alarm;
    var gasEl = $('#vGasUnit');
    gasEl.textContent = gasBad ? '偏高' : '正常';
    $('#vGasUnit').style.color = gasBad ? 'var(--warn)' : '';
    var al = $('#vAlarm');
    al.textContent = gasBad ? '⚠ 燃气偏高，请注意通风' : '燃气正常';
    al.className = 'alarm' + (gasBad ? ' warn' : '');
    var gasCard = $('#vGas') && $('#vGas').closest('.env');
    if (gasCard) gasCard.classList.toggle('warn', gasBad);

    $('#vPir').textContent = x.pir ? '有人' : '无人';

    if (x._ts || HOME && HOME.ts) {
      $('#vUpdated').textContent = '数据已更新';
    }
    var nw = new Date();
    $('#vUpdated').textContent = '更新 ' +
      ('0' + nw.getHours()).slice(-2) + ':' +
      ('0' + nw.getMinutes()).slice(-2) + ':' +
      ('0' + nw.getSeconds()).slice(-2);

    /* 灯光状态 */
    var lightOn = !!x.light;
    $$('.b[data-act="light-on"]').forEach(function (b) { b.classList.toggle('on', lightOn); });
    $$('.b[data-act="light-off"]').forEach(function (b) { b.classList.toggle('on', !lightOn); });
    $('#stLight').textContent = lightOn ? '已开' : '已关';

    /* 风扇状态 */
    var fan = Number(x.fan || 0);
    $('#stFan').textContent = fan <= 0 ? '已关' : (fan + ' 档');
    var fanBtn = fan <= 0 ? 'fan-0' : (fan <= 44 ? 'fan-30' : (fan <= 74 ? 'fan-60' : 'fan-90'));
    $$('.b[data-act^="fan-"]').forEach(function (b) {
      b.classList.toggle('on', b.getAttribute('data-act') === fanBtn);
    });
  }

  function refreshHome() {
    return getJSON('/api/home').then(function (d) {
      HOME = d;
      try { renderHome(); } catch (err) {
        document.getElementById('connText').textContent = '渲染错误 ' + (err && err.message);
      }
    }).catch(function (e) {
      var pill = $('#connPill');
      pill.classList.remove('ok');
      pill.classList.add('bad');
      $('#connText').textContent = '连接断开 ' + ((e && e.message) || '');
    });
  }
  refreshHome();
  setInterval(refreshHome, 2500);

  /* 2026-12-26：客房音响音量模块 */
  var volDragging = false;
  function paintVol(v, fromSlider) {
    var e = document.getElementById('stVol');
    if (e) e.textContent = (Number(v) <= 0 ? '静音' : (Number(v) + '%'));
    var sl = document.getElementById('volSlider');
    if (sl && !fromSlider && !volDragging) sl.value = v;
  }
  function refreshVol() {
    return getJSON('/api/volume').then(function (d) {
      if (d && d.ok) paintVol(d.volume);
    }).catch(function () {});
  }
  refreshVol();
  setInterval(refreshVol, 3000);
  /* 2026-12-26：音量滑动条（拖动时实时显示，松手提交） */
  (function bindVolSlider() {
    var sl = document.getElementById('volSlider');
    if (!sl) return;
    sl.addEventListener('input', function () {
      volDragging = true;
      paintVol(parseInt(sl.value, 10) || 0, true);
    });
    sl.addEventListener('change', function () {
      volDragging = false;
      var v = parseInt(sl.value, 10) || 0;
      postJSON('/api/volume', { volume: v }).then(function (r) {
        if (r && r.ok) { paintVol(r.volume); } else { toast('音量调节失败'); }
      }).catch(function () { toast('音量调节失败'); });
    });
  })();

  /* ============================================================
     小芯：状态 / 对话记录
     ============================================================ */
  var ASSIST = null;
  var CHAT_SIG = null;
  var BUSY = false;
  var BUSY_T = 0;
  /* 2026-12-26：BUSY 看门狗 —— 任何请求挂住/异常，15s 后强制恢复按钮，不再卡死 */
  function setBusy(v) {
    BUSY = !!v;
    if (BUSY_T) { clearTimeout(BUSY_T); BUSY_T = 0; }
    if (BUSY) {
      BUSY_T = setTimeout(function () {
        BUSY = false; BUSY_T = 0;
        try { toast('操作超时，请重试'); } catch (_) {}
        var b = $('#btnTalk');
        if (b) b.classList.remove('rec', 'busy');
        var t = $('#talkTxt');
        if (t) t.textContent = '按住说话';
      }, 15000);
    }
  }

  function cleanUserText(t) {
    var s = (t || '').replace(/^[^，,。.！!？?\s]*(?:小芯|小新|小心|小欣)[，,。.\s]*/, '');
    s = s.replace(/^(?:小芯|小新|小心|小欣)[，,。.\s]*/, '');
    return s.trim() || (t || '');
  }

  function bubble(text, who) {
    var d = document.createElement('div');
    d.className = 'msg ' + who;
    d.textContent = text;
    return d;
  }

  function renderChat(history) {
    var box = $('#chat');
    // 客房屏只显示客房自己的对话（一体机的对话不混进来）
    var items = (history || []).filter(function (h) { return h.source !== 'kiosk'; });
    var sig = items.map(function (h) {
      return [h.ts, h.text, h.reply].join('|');
    }).join('~');
    if (sig === CHAT_SIG) return;
    CHAT_SIG = sig;
    box.innerHTML = '';
    if (!items.length) {
      var e = document.createElement('div');
      e.className = 'empty';
      e.textContent = '您好，我是小芯。\n说「小芯小芯，睡眠模式」「小芯小芯，现在多少度」，' +
        '或者点下面的「按住说话」，直接说指令就行。';
      box.appendChild(e);
      return;
    }
    var recent = items.slice(-6);
    recent.forEach(function (h) {
      var t = cleanUserText(h.text || '');
      if (t) box.appendChild(bubble(t, 'me'));
      if (h.reply) box.appendChild(bubble(h.reply, 'bot'));
    });
    box.scrollTop = box.scrollHeight;
  }

  function renderAssist() {
    var st = ASSIST || {};
    var on = !!st.running;
    var btn = $('#btnListen');
    btn.classList.toggle('off', !on);
    $('#listenText').textContent = on ? '小芯监听中' : '语音已关闭';
    if (!st.asr_ready) {
      $('#chatHint').textContent = '语音识别加载中…';
    } else {
      $('#chatHint').textContent = '说「小芯小芯」唤醒，或点下面说话';
    }
    /* 当前场景高亮（来自 /api/assistant/status 的 scene_key） */
    var sk = st.scene_key || '';
    $$('.sc').forEach(function (b) {
      b.classList.toggle('on', b.getAttribute('data-act') === 'scene-' + sk);
    });
    renderChat(st.history || []);
  }

  function refreshStatus() {
    return postJSON('/api/assistant/status', {}).then(function (d) {
      ASSIST = d;
      renderAssist();
    }).catch(function () {});
  }
  refreshStatus();
  setInterval(refreshStatus, 2000);

  /* 点顶栏监听开关：开 / 关 常驻唤醒监听 */
  $('#btnListen').addEventListener('pointerdown', function (ev) {
    ev.preventDefault();
    var on = !!(ASSIST && ASSIST.running);
    var p = on ? postJSON('/api/assistant/stop', {}) : postJSON('/api/assistant/start', {});
    p.then(function () {
      toast(on ? '已关闭常驻监听' : '小芯已开始监听，说「小芯小芯」唤醒');
      setTimeout(refreshStatus, 600);
    }).catch(function () { toast('操作失败'); });
  });

  /* ============================================================
     说话（按住说话）：先停常驻监听（麦克风独占），录完再恢复
     ============================================================ */
  function doListen() {
    if (BUSY) return;
    setBusy(true);
    var btn = $('#btnTalk');
    var txt = $('#talkTxt');
    btn.classList.add('rec', 'busy');
    txt.textContent = '我在听…';
    var t1 = setTimeout(function () { txt.textContent = '识别中…'; }, 3200);
    var t2 = setTimeout(function () { txt.textContent = '思考中…'; }, 6000);
    var t3 = setTimeout(function () { txt.textContent = '马上就好…'; }, 12000);

    var wasRunning = !!(ASSIST && ASSIST.running);
    var p = Promise.resolve();
    if (wasRunning) {
      p = postJSON('/api/assistant/stop', {}).then(function () {
        return new Promise(function (r) { setTimeout(r, 300); });
      });
    }
    p.then(function () {
      return postJSON('/api/assistant/listen', { seconds: 3, source: 'room' }, 60000);
    }).then(function (r) {
      if (r && r.text) {
        toast(r.reply || '收到');
      } else {
        toast((r && r.reply) || '没听清，请再说一次');
      }
    }).catch(function () {
      toast('语音调用失败，请重试');
    }).then(function () {
      clearTimeout(t1); clearTimeout(t2); clearTimeout(t3);
      btn.classList.remove('rec', 'busy');
      txt.textContent = '按住说话';
      setBusy(false);
      var tail = wasRunning ? postJSON('/api/assistant/start', {}) : Promise.resolve();
      tail.then(function () { setTimeout(refreshStatus, 500); });
    });
  }

  $('#btnTalk').addEventListener('pointerdown', function (ev) {
    ev.preventDefault();
    doListen();
  });

  /* ============================================================
     指令（统一走 小芯 的意图处理：真实控制家居板 / 生成工单 / 大模型）
     ============================================================ */
  function say(text) {
    if (BUSY) return Promise.resolve();
    setBusy(true);
    return postJSON('/api/assistant/voice', { text: '小芯小芯，' + text, room: ROOM }, 60000)
      .then(function (r) {
        if (r && r.ok) toast(r.reply || '好的');
        else toast((r && r.reply) || '没听懂，请再说一次');
      })
      .catch(function () { toast('助手暂时不可用'); })
      .then(function () {
        setBusy(false);
        return new Promise(function (res) { setTimeout(res, 600); });
      })
      .then(function () { return refreshStatus(); });
  }

  var ACT_TEXT = {
    'music-play': '播放音乐',
    'music-next': '下一首',
    'music-pause': '暂停',
    'music-stop': '关掉音乐',
    'vol-down': '音量减小',
    'vol-up': '音量增大',
    'svc-water': '送两瓶水',
    'svc-slippers': '送一双拖鞋',
    'svc-clean': '打扫房间',
    'svc-repair': '报修',
    'q-temp': '现在多少度',
    'q-env': '房间环境怎么样',
    'q-light-on': '开灯',
    'q-light-off': '关灯',
    'q-fan-on': '开风扇',
    'q-fan-off': '关风扇',
    'scene-welcome': '回房模式',
    'scene-read': '阅读模式',
    'scene-movie': '观影模式',
    'scene-sleep': '睡眠模式',
    'scene-night': '起夜模式',
    'scene-eco': '节能模式'
  };

  function handleAct(act) {
    if (BUSY) return;
    /* 2026-12-26：音量 ± （调客房音响 sink 音量，±10%） */
    if (act === 'vol-down' || act === 'vol-up') {
      setBusy(true);
      postJSON('/api/volume', { delta: act === 'vol-up' ? 10 : -10 }).then(function (r) {
        if (r && r.ok) { paintVol(r.volume); toast('音量 ' + r.volume + '%'); }
        else { toast('音量调节失败'); }
      }).catch(function () { toast('音量调节失败'); })
        .then(function () { setTimeout(function () { setBusy(false); }, 400); });
      return;
    }
    if (act === 'light-on' || act === 'light-off') {
      setBusy(true);
      postJSON('/api/home/light', { on: act === 'light-on' }).then(function (r) {
        toast(r && r.ok ? (act === 'light-on' ? '灯已打开' : '灯已关闭') : ((r && r.msg) || '灯控失败'));
        setTimeout(refreshHome, 500);
      }).catch(function () { toast('灯控失败'); })
        .then(function () { setTimeout(function () { setBusy(false); }, 500); });
      return;
    }
    if (act.indexOf('fan-') === 0) {
      var duty = parseInt(act.slice(4), 10) || 0;
      setBusy(true);
      postJSON('/api/home/fan', { duty: duty }).then(function (r) {
        toast(r && r.ok ? (duty ? ('风扇调到 ' + duty + ' 档') : '风扇已关') : ((r && r.msg) || '风扇控制失败'));
        setTimeout(refreshHome, 500);
      }).catch(function () { toast('风扇控制失败'); })
        .then(function () { setTimeout(function () { setBusy(false); }, 500); });
      return;
    }
    var t = ACT_TEXT[act];
    if (t) say(t);
  }

  /* 触摸屏常只出 pointerdown，统一用 pointerdown 触发（click 由浏览器兜底但不再监听） */
  document.addEventListener('pointerdown', function (ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest('[data-act]') : null;
    if (!el) return;
    ev.preventDefault();
    handleAct(el.getAttribute('data-act'));
  }, { passive: false });
})();
