'use strict';

const $ = (id) => document.getElementById(id);
const api = async (path, opts) => {
  const r = await fetch(path, opts);
  const txt = await r.text();
  let data;
  try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { raw: txt }; }
  if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
};
const post = (path, body) => api(path, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body || {}),
});

/* ---------- 标签页 ---------- */
document.querySelectorAll('.tab').forEach((b) => {
  b.onclick = () => {
    document.querySelectorAll('.tab').forEach((x) => x.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach((x) => x.classList.remove('active'));
    b.classList.add('active');
    $('tab-' + b.dataset.tab).classList.add('active');
    if (b.dataset.tab === 'device') loadDevices();
    if (b.dataset.tab === 'logs') loadLogs();
    if (b.dataset.tab === 'config') loadConfig();
    if (b.dataset.tab === 'about') loadAbout();
  };
});

/* ---------- 状态 ---------- */
// 已登录时点过「重新登录」，才让二维码露出来
let qrIntent = false;
// 正在申请二维码（防止状态轮询和自动出码撞车、反复请求）
let qrBusy = false;
// 上次申请时间，失败后别每 2 秒重试一次
let qrTriedAt = 0;
// 上一次拿到的状态，按钮点击时用它立即重算视图，不必等下一轮轮询
let lastStatus = { logged_in: false, poller: {}, qr: {} };

// 没在采集时只能点「启动」，在采集时只能点「停止」
// 样式也跟着走：能按的那个用品牌蓝（primary），另一个退回 ghost 灰，
// 否则采集中会出现「蓝色的启动按钮是灰的、白色的停止按钮才是能点的」这种反直觉画面
// stopping 期间两个都禁掉：线程还没退出，此时点「启动」后端不会真的重启（start 见到线程活着就返回）
function setPollerButtons(running, stopping = false) {
  const start = $('btn-start'), stop = $('btn-stop');
  start.disabled = running || stopping;
  stop.disabled = !running || stopping;
  start.className = (!running && !stopping) ? 'primary' : 'ghost';
  stop.className = (running && !stopping) ? 'primary' : 'ghost';
}

async function refreshStatus() {
  let s;
  try { s = await api('/api/status'); } catch (e) { return; }
  lastStatus = s;

  const p = s.poller || {};
  // 「在采集」以线程活着且没被叫停为准；点停止后线程可能还在 sleep，不算在采集
  const running = !!p.alive && !p.stopping;
  $('dot').className = 'dot ' + (s.logged_in ? (running ? 'ok' : 'idle') : 'bad');
  $('st-state').textContent = !s.logged_in ? '未登录'
    : (p.stopping ? '停止中…' : (running ? '运行中' : '已停止'));
  $('st-detail').textContent = p.last_error ? ('错误：' + p.last_error) : (running ? '正常' : '');
  setPollerButtons(running, !!p.stopping);
  $('st-user').textContent = s.logged_in ? ('已登录 ' + s.user_id) : '未登录';
  $('st-token').textContent = p.token_age == null ? '' :
    ('令牌 ' + Math.round(p.token_age / 60) + ' 分钟前刷新');
  const devs = s.devices || [];
  if (!devs.length) {
    $('st-device').textContent = '未选择';
    $('st-hw').textContent = '';
  } else if (devs.length === 1) {
    $('st-device').textContent = devs[0].name || devs[0].miot_did;
    $('st-hw').textContent = devs[0].hardware
      ? (devs[0].hardware + (devs[0].mina_id ? '' : '（未解析）')) : '';
  } else {
    $('st-device').textContent = devs.length + ' 台';
    $('st-hw').textContent = devs.map((d) => d.name || d.miot_did).join(' · ');
  }
  // 单台出错时把音箱名带上，否则「出错：…」看不出是哪个房间
  const bad = devs.filter((d) => d.last_error);
  const err = bad.length ? ((bad[0].name || bad[0].miot_did) + '：' + bad[0].last_error)
    : (p.last_error || '');
  $('st-detail').textContent = err ? ('错误：' + err)
    : (p.last_push_error ? ('推送失败：' + p.last_push_error) : (running ? '正常' : ''));
  // 轮询节奏：多台时台间间隔自动变小；接口慢或台数多，上轮耗时会超过设定值
  const pace = [];
  if (p.interval) pace.push('每台 ' + p.interval + ' 秒');
  if (devs.length > 1 && p.device_gap) pace.push('台间 ' + p.device_gap + ' 秒');
  if (p.cycle) pace.push('实际周期 ' + p.cycle + ' 秒');
  $('st-pace').textContent = pace.join(' · ');
  $('st-count').textContent = (p.records || 0) + ' / ' + (p.pushed || 0);
  $('st-lastok').textContent = p.last_ok ? ('最后成功 ' + new Date(p.last_ok * 1000).toLocaleTimeString()) : '';
  $('st-last').textContent = p.last_record ? JSON.stringify(p.last_record, null, 2) : '—';

  // 登录视图（已登录 / 扫码二选一）
  syncLoginView(s, p);
}

/* ---------- 登录 ---------- */
const QR_TEXT = { idle: '准备中', waiting: '等待扫码', done: '已登录', expired: '二维码已过期', error: '出错了' };

// 根据服务端状态决定显示哪个视图：未登录必须出码，已登录只在点过「重新登录」后出码
function syncLoginView(s, p) {
  const q = s.qr || {};
  const loggedIn = !!s.logged_in;

  // 扫码成功 → 收回二维码，回到「已登录」
  if (loggedIn && q.state === 'done') qrIntent = false;

  // 没登录时无条件出码；已登录时只有点过「重新登录」才出码
  const panel = !loggedIn || qrIntent;
  $('login-done').hidden = !loggedIn || panel;
  $('login-qr').hidden = !panel;
  $('btn-cancel').hidden = !loggedIn;
  if (!panel) $('qr').innerHTML = '';

  if (loggedIn) {
    $('lg-user').textContent = '已登录' + (s.user_id ? ' · ' + s.user_id : '');
    $('lg-token').textContent = p.token_age == null ? '' :
      ('令牌 ' + Math.round(p.token_age / 60) + ' 分钟前刷新');
  }
  if (!panel) return;

  $('qr-state').textContent = QR_TEXT[q.state] || q.state || '—';
  if (q.state === 'waiting') {
    $('qr-msg').textContent = '剩余 ' + q.expires_in + ' 秒 · 请用米家 App 扫码';
  } else if (q.message) {
    $('qr-msg').textContent = q.message;
  } else if (q.state === 'done') {
    $('qr-msg').textContent = '账号 ' + (q.user_id || '');
  } else if (q.state === 'idle') {
    $('qr-msg').textContent = '正在申请二维码…';
  }

  // 过期自动换一张；没登录但还没有码（首屏、刚退出登录）也自动来一张
  // 上一轮二维码已过期时不必等冷却，直接换新的
  const need = q.state === 'expired' ||
    (!loggedIn && (q.state === 'idle' || q.state === 'done'));
  if (need && !qrBusy && (q.state === 'expired' || Date.now() - qrTriedAt > 5000)) requestQr();
}

async function requestQr() {
  qrBusy = true;
  qrTriedAt = Date.now();
  $('qr-msg').textContent = '正在申请二维码…';
  $('qr-state').textContent = QR_TEXT.idle;
  try {
    const r = await post('/api/login/qr');
    const box = $('qr');
    box.innerHTML = '';
    const img = document.createElement('img');
    img.src = '/api/login/qr.png?ts=' + Date.now();
    img.width = 220; img.height = 220; img.alt = '小米登录二维码';
    img.onerror = () => { box.innerHTML = '<span class="hint">图片加载失败</span>'; };
    box.appendChild(img);
    $('qr-state').textContent = QR_TEXT.waiting;
    $('qr-msg').textContent = '用米家 App 扫码（' + r.expires_in + ' 秒有效）';
  } catch (e) {
    $('qr-state').textContent = QR_TEXT.error;
    $('qr-msg').textContent = e.message;
  } finally {
    qrBusy = false;
  }
  // 这里不再调 refreshStatus：界面上该更新的已经更新，
  // 让 2 秒一次的状态轮询去对齐即可，避免「状态没变 → 又申请一次」的死循环。
}
$('btn-qr').onclick = requestQr;

function relayoutLogin() { syncLoginView(lastStatus, lastStatus.poller || {}); }

$('btn-relogin').onclick = () => {
  qrIntent = true;
  qrTriedAt = 0;
  $('login-done').hidden = true;      // 立刻切换，别等 2 秒轮询
  $('login-qr').hidden = false;
  $('btn-cancel').hidden = false;
  requestQr();
};
// 已登录时看码看烦了，收回去；现有登录不受影响
$('btn-cancel').onclick = () => {
  qrIntent = false;
  $('qr').innerHTML = '';
  relayoutLogin();
};

$('btn-logout').onclick = async () => {
  if (!confirm('退出后会停止采集，确定？')) return;
  await post('/api/logout');
  qrIntent = false;
  qrTriedAt = 0;            // 退出后立刻给新码，不等冷却
  $('qr').innerHTML = '';
  refreshStatus();          // 变成未登录 → 自动重新出码
};

/* ---------- 设备 ---------- */
// 列表缓存：勾选时本地先改、再整体提交，不必每点一下就重拉一次小米接口
let devCache = [];

async function loadDevices() {
  const ul = $('dev-list');
  ul.innerHTML = '<li class="empty">加载中…</li>';
  try {
    const r = await api('/api/devices');
    devCache = r.devices || [];
    if (!devCache.length) { ul.innerHTML = '<li class="empty">没有找到音箱</li>'; return; }
    renderDevices();
  } catch (e) {
    ul.innerHTML = '<li class="empty">' + e.message + '</li>';
  }
}

function renderDevices() {
  const ul = $('dev-list');
  const chosen = devCache.filter((d) => d.selected);
  $('dev-sum').textContent = chosen.length
    ? '已选 ' + chosen.length + ' 台'
    : '还没选，采集不会启动';
  ul.innerHTML = '';
  devCache.forEach((d) => {
    const li = document.createElement('li');
    li.className = 'dev' + (d.selected ? ' sel' : '');

    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = !!d.selected;
    box.setAttribute('aria-label', d.name || d.miot_did);

    const body = document.createElement('div');
    body.className = 'dev-body';
    const name = document.createElement('div');
    name.className = 'dev-name';
    name.textContent = d.name || d.miot_did;      // 用 textContent：设备名可能带特殊字符
    const meta = document.createElement('div');
    meta.className = 'dev-meta';
    meta.textContent = [d.hardware, d.miot_did, d.online === false ? '离线' : '']
      .filter(Boolean).join(' · ');
    body.append(name, meta);

    const side = document.createElement('div');
    side.className = 'dev-side';
    if (!d.selected) {
      side.textContent = '未选';
    } else if (d.last_error) {
      side.textContent = '出错';
      side.title = d.last_error;
      side.classList.add('bad');
    } else {
      side.textContent = (d.ok ? '正常' : '等待') + ' · ' + (d.records || 0) + ' 条';
    }

    li.append(box, body, side);
    li.onclick = (ev) => {
      if (ev.target === box) return;      // 勾选框自己会触发 change
      box.checked = !box.checked;
      toggleDevice(d, box.checked);
    };
    box.onchange = () => toggleDevice(d, box.checked);
    ul.appendChild(li);
  });
}

async function toggleDevice(d, on) {
  d.selected = on;
  renderDevices();      // 先给反馈，失败再退回去
  try {
    await post('/api/devices', {
      devices: devCache.filter((x) => x.selected)
        .map((x) => ({ miot_did: x.miot_did, name: x.name })),
    });
  } catch (e) {
    d.selected = !on;
    renderDevices();
    alert('保存失败：' + e.message);
  }
  refreshStatus();
}
$('btn-refresh-dev').onclick = loadDevices;

/* ---------- 设置 ---------- */
// 上次载入/保存后的表单快照，用来判断有没有改动
let cfgSig = '';

function readCfgForm() {
  return {
    poller: {
      interval: parseFloat($('cf-interval').value) || 1.5,
      limit: parseInt($('cf-limit').value, 10) || 10,
    },
    sinks: {
      jsonl: { enabled: $('cf-jsonl').checked },
      webhook: { enabled: $('cf-wh').checked, url: $('cf-wh-url').value.trim() },
    },
  };
}
const cfgSigNow = () => JSON.stringify(readCfgForm());

// 数字框留空/越界时不允许保存，避免「看起来没改」却发了个兜底值出去
function cfgFormValid() {
  const iv = $('cf-interval').value.trim();
  const lm = $('cf-limit').value.trim();
  const ivN = parseFloat(iv);
  const lmN = parseInt(lm, 10);
  return iv !== '' && isFinite(ivN) && ivN >= 1 && ivN <= 60
    && lm !== '' && isFinite(lmN) && lmN >= 1 && lmN <= 50;
}

// 只有改过（且合法）才让「保存设置」可点
function syncSaveBtn() {
  const dirty = cfgSig !== '' && cfgSigNow() !== cfgSig;
  $('btn-save').disabled = !dirty || !cfgFormValid();
}

function listenCfg() {
  ['cf-interval', 'cf-limit', 'cf-wh-url'].forEach((id) => {
    $(id).addEventListener('input', () => { $('save-msg').textContent = ''; syncSaveBtn(); });
  });
  ['cf-jsonl', 'cf-wh'].forEach((id) => {
    $(id).addEventListener('change', () => { $('save-msg').textContent = ''; syncSaveBtn(); });
  });
}
listenCfg();

async function loadConfig() {
  // 有未保存的改动就别拿服务端值覆盖掉
  if (cfgSig && cfgSigNow() !== cfgSig) return;
  try {
    const c = await api('/api/config');
    $('cf-interval').value = c.poller.interval;
    $('cf-limit').value = c.poller.limit;
    $('cf-jsonl').checked = !!c.sinks.jsonl.enabled;
    $('cf-wh').checked = !!c.sinks.webhook.enabled;
    $('cf-wh-url').value = c.sinks.webhook.url || '';
    cfgSig = cfgSigNow();
    syncSaveBtn();
  } catch (e) { /* ignore */ }
}

$('btn-save').onclick = async () => {
  const payload = readCfgForm();
  try {
    await post('/api/config', payload);
    // 服务端会做归一化（比如 1.50 → 1.5），按真正存下的值回填，避免一直显示“有改动”
    $('cf-interval').value = payload.poller.interval;
    $('cf-limit').value = payload.poller.limit;
    $('cf-wh-url').value = payload.sinks.webhook.url;
    cfgSig = cfgSigNow();
    syncSaveBtn();
    $('save-msg').textContent = '已保存 ' + new Date().toLocaleTimeString();
  } catch (e) {
    $('save-msg').textContent = e.message;
  }
};

$('btn-test').onclick = async () => {
  $('test-msg').textContent = '发送中…';
  try {
    await post('/api/test-push', {
      webhook: { enabled: true, url: $('cf-wh-url').value.trim() },
    });
    $('test-msg').textContent = '推送成功';
  } catch (e) {
    $('test-msg').textContent = '失败：' + e.message;
  }
};

/* ---------- 采集开关 ---------- */
// 点完先按目标状态置灰（防连点），再让 refreshStatus 用服务端真实状态纠正
$('btn-start').onclick = async () => {
  setPollerButtons(true);
  try { await post('/api/poller', { action: 'start' }); } finally { refreshStatus(); }
};
$('btn-stop').onclick = async () => {
  setPollerButtons(false);
  try { await post('/api/poller', { action: 'stop' }); } finally { refreshStatus(); }
};

/* ---------- 关于 / 升级 ---------- */
let upManifest = null;      // 检查到的新版本清单，升级时原样回传

async function loadAbout() {
  try {
    const v = await api('/api/version');
    $('ab-ver').textContent = 'EchoRosetta v' + v.version;
    $('ab-meta').textContent = (v.docker ? '运行在容器内' : '本机直接运行')
      + ' · 代码目录 ' + v.app_root;
    $('ab-repo').textContent = 'github.com/' + (v.update_repo || '');
    const l = v.last || {};
    if (l.to) {
      $('ab-last-card').hidden = false;
      $('ab-last').textContent = 'v' + l.from + ' → v' + l.to + ' · ' +
        new Date(l.at * 1000).toLocaleString();
      $('btn-rollback').hidden = !l.backup;     // 回滚过一次就没备份了
    } else {
      $('ab-last-card').hidden = true;
    }
  } catch (e) {
    $('ab-ver').textContent = '拿不到版本信息：' + e.message;
  }
}

$('btn-check').onclick = async () => {
  $('ab-msg').textContent = '检查中…';
  $('btn-upgrade').hidden = true;
  $('ab-notes').hidden = true;
  upManifest = null;
  try {
    const r = await post('/api/update/check', {});
    if (r.has_update) {
      upManifest = r;
      $('ab-msg').textContent = '发现新版本 v' + r.version + '（当前 v' + r.current + '）';
      $('ab-new').textContent = 'v' + r.version;
      $('btn-upgrade').hidden = false;
      if (r.notes) {
        $('ab-notes').hidden = false;
        $('ab-notes').textContent = r.notes;
      }
    } else {
      $('ab-msg').textContent = '已是最新版本 v' + r.current;
    }
  } catch (e) {
    $('ab-msg').textContent = '检查失败：' + e.message;
  }
};

// 重启期间接口会断，轮询到新版本号就自动刷新页面
function waitRestart(target) {
  let n = 0;
  const timer = setInterval(async () => {
    n += 1;
    try {
      const v = await api('/api/version');
      if (!target || v.version === target) {
        clearInterval(timer);
        if (typeof location !== 'undefined') location.reload();
        return;
      }
    } catch (e) { /* 正在重启，正常 */ }
    if (n > 40) {
      clearInterval(timer);
      $('ab-msg').textContent = '等太久了，请手动刷新页面';
    }
  }, 1500);
}

$('btn-upgrade').onclick = async () => {
  if (!upManifest) return;
  if (!confirm('会用新版本替换程序代码并重启采集器（约 5 秒），确定升级？')) return;
  $('btn-upgrade').disabled = true;
  $('ab-msg').textContent = '正在下载并安装…';
  try {
    await post('/api/update/apply', upManifest);
  } catch (e) {
    $('ab-msg').textContent = '升级失败：' + e.message;
    $('btn-upgrade').disabled = false;
    return;
  }
  $('ab-msg').textContent = '已安装 v' + upManifest.version + '，正在重启…';
  waitRestart(upManifest.version);
};

$('btn-rollback').onclick = async () => {
  if (!confirm('回滚会用上次的备份覆盖当前代码并重启，确定？')) return;
  $('ab-rb-msg').textContent = '正在回滚…';
  try {
    await post('/api/update/rollback');
  } catch (e) {
    $('ab-rb-msg').textContent = '回滚失败：' + e.message;
    return;
  }
  $('ab-rb-msg').textContent = '已回滚，正在重启…';
  waitRestart(null);
};

/* ---------- 日志 ---------- */
async function loadLogs() {
  if (!document.querySelector('#tab-logs.active') && !$('log-auto').checked) return;
  try {
    const r = await api('/api/logs?n=120');
    $('logs').textContent = r.logs.map((l) => l.t + '  ' + l.msg).join('\n') || '—';
  } catch (e) { /* ignore */ }
}
$('log-auto').onchange = () => { if ($('log-auto').checked) loadLogs(); };

/* ---------- 定时刷新 ---------- */
// 首屏刷一次，未登录时 syncLoginView 会自动申请二维码
refreshStatus();
setInterval(refreshStatus, 2000);
setInterval(() => { if ($('log-auto').checked) loadLogs(); }, 3000);
