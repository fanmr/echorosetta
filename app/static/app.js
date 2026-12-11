'use strict';

const $ = (id) => document.getElementById(id);

// 设了管理密码而这张浏览器没登录：接口回 401 + auth:true，这里统一弹密码框，
// 免得每个调用点都写一遍（后台轮询撞上它也不该让页面报一堆错）
function showGate(msg) {
  const g = $('gate');
  if (!g || !g.hidden) return;      // 已经挡着了：别让 2 秒一次的轮询反复改写提示
  g.hidden = false;
  if (msg) text('gate-msg', msg);
  $('gate-pw').focus();
}

const api = async (path, opts) => {
  const r = await fetch(path, opts);
  const txt = await r.text();
  let data;
  try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { raw: txt }; }
  if (r.status === 401 && data.auth && path !== '/api/auth/login') {
    showGate('登录已过期，再输一次密码');
    throw new Error('需要管理密码');
  }
  if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
};
const post = (path, body) => api(path, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body || {}),
});
const sleep = (ms) => new Promise((res) => setTimeout(res, ms));

/* ---------- 标签页（地址栏 #设置 也能直接打开） ---------- */
const TABS = ['status', 'login', 'device', 'config', 'logs', 'about'];

function showTab(name, remember = true) {
  if (!TABS.includes(name)) name = 'status';
  document.querySelectorAll('.tab').forEach((x) => {
    x.classList.toggle('active', x.dataset.tab === name);
  });
  document.querySelectorAll('.tab-panel').forEach((x) => {
    x.classList.toggle('active', x.id === 'tab-' + name);
  });
  if (remember && history.replaceState) history.replaceState(null, '', '#' + name);
  if (name === 'device') loadDevices();
  if (name === 'logs') loadLogs();
  if (name === 'config') loadConfig();
  if (name === 'about') loadAbout();
}

document.querySelectorAll('.tab').forEach((b) => {
  b.onclick = () => showTab(b.dataset.tab);
});
$('brand').onclick = (e) => { e.preventDefault(); showTab('status'); };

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
// stopping 期间两个都禁掉：线程还没退出，此时点「启动」后端不会真的重启
function setPollerButtons(running, stopping = false) {
  const start = $('btn-start'), stop = $('btn-stop');
  start.disabled = running || stopping;
  stop.disabled = !running || stopping;
  start.className = (!running && !stopping) ? 'primary' : 'ghost';
  stop.className = (running && !stopping) ? 'primary' : 'ghost';
}

function text(id, value) {
  const el = $(id);
  if (el && el.textContent !== value) el.textContent = value;
}

// 「今天听到」这类数字：0 也照常显示，别留空
function num(id, value) {
  text(id, value == null || value === '' ? '—' : String(value));
}

async function refreshStatus() {
  let s;
  try { s = await api('/api/status'); } catch (e) { return; }
  lastStatus = s;

  const p = s.poller || {};
  // 「在采集」以线程活着且没被叫停为准；点停止后线程可能还在 sleep，不算在采集
  const running = !!p.alive && !p.stopping;
  const devs = s.devices || [];

  $('dot').className = 'dot ' + (s.logged_in ? (running ? 'ok' : 'idle') : 'bad');
  text('st-state', !s.logged_in ? '未登录'
    : (p.stopping ? '停止中' : (running ? '正在采集' : '已停止')));
  setPollerButtons(running, !!p.stopping);

  // 第一行概览：用一句人话说清现在是什么状态
  text('st-sub', !s.logged_in ? '还没登录小米账号，先去「登录」扫个码。'
    : (p.stopping ? '采集线程正在收尾，稍等。'
      : (running ? '每台音箱按下面的节奏看一眼，新对话会自动收下。'
        : '采集已暂停，点「启动采集」继续。')));

  // 哪几台在听
  text('st-device', !devs.length ? '还没选音箱'
    : (devs.length === 1 ? (devs[0].name || devs[0].miot_did)
      : devs.length + ' 台 · ' + devs.map((d) => d.name || d.miot_did).join('、')));

  num('st-today', p.records);
  num('st-pushed', p.pushed);
  text('st-gap', p.interval || '—');

  // 明细（放在「运行信息」里，不放主视觉）
  text('st-user', s.logged_in ? ('已登录' + (s.user_id ? ' · ' + s.user_id : '')) : '未登录');
  text('st-token', p.token_age == null ? '—'
    : ('约 ' + Math.max(1, Math.round(p.token_age / 60)) + ' 分钟前刷新'));
  const pace = [];
  if (p.interval) pace.push('每台 ' + p.interval + ' 秒');
  const quietN = devs.filter((d) => d.quiet).length;
  if (quietN) pace.push(quietN + ' 台节奏放慢到 ' + (p.slow_interval || 1) + ' 秒');
  if (p.cycle) pace.push('实际一轮 ' + p.cycle + ' 秒');
  // 小米 code=999 抖动：跳过一轮、下一轮自动补，不影响采集，只在这里露个脸
  if (p.flaky) pace.push('小米抖动 ' + p.flaky + ' 次');
  // 推送失败还没补上的：多半是 HA 在重启，队列会自己退避重试
  if (p.queue) {
    pace.push(p.queue + ' 条待补推'
      + (p.queue_oldest ? '（最久 ' + p.queue_oldest + ' 秒）' : ''));
  }
  text('st-pace', pace.join(' · ') || '—');
  text('st-lastok', p.last_ok ? new Date(p.last_ok * 1000).toLocaleTimeString() : '—');

  // 单台出错时把音箱名带上，否则「出错：…」看不出是哪个房间
  const bad = devs.filter((d) => d.last_error);
  const err = bad.length ? ((bad[0].name || bad[0].miot_did) + '：' + bad[0].last_error)
    : (p.last_error || p.last_push_error
      || (p.queue_dropped ? '有 ' + p.queue_dropped + ' 条推送没送到，已放弃' : ''));
  $('st-err-row').hidden = !err;
  text('st-err', err);

  // 设置页里给个真实路径，别让人猜 data/ 在哪
  if (s.data_dir) text('cf-jsonl-path', s.data_dir + '/records/');

  renderLast(p.recent);
  syncLoginView(s, p);
}

// 「最近听到」：把每条对话走完的整条线画出来 ——
//   听到 → 小爱回 → EchoRosetta 有没有插手 → 动了哪台、做什么 → 成没成。
// 前两步采集器自己知道；后三步来自 HA 集成执行完 POST 回来的回执（/api/trace）。
// 显示最近几条：回执比记录晚 1~5 秒到，只盯最后一条的话，它可能已经被下一句顶掉了。
let lastSig = '';

const VERB_CN = { on: '打开', start: '启动', off: '关闭', play: '播放',
  pause: '暂停', resume: '继续', charge: '回充' };

function renderLast(recs) {
  const box = $('st-flow');
  const list = (recs || []).filter((r) => r && r.query);
  if (!list.length) {
    lastSig = '';
    if (!box.querySelector('.empty')) {
      box.innerHTML = '<p class="empty">还没有听到对话。对着音箱说一句试试。</p>';
    }
    return;
  }

  // 哪台音箱、几点：挂在每段「听到」的右侧（见 drawOne），卡片头不再重复一遍
  // 每 2 秒刷一次状态：内容没变就别重建 DOM（会打断选中文字、还会闪一下）。
  // 回执到达会换 at，所以「结果」由「已下发」变成「没响应」时能及时重画。
  const sig = list.map((r) => (r.rid || r.t) + '|' + (r.trace ? String(r.trace.at) : '-')).join('~');
  if (sig === lastSig) return;
  lastSig = sig;

  box.innerHTML = '';
  list.forEach((rec, i) => {
    if (i) {
      const sep = document.createElement('div');
      sep.className = 'flow-sep';
      box.appendChild(sep);
    }
    drawOne(box, rec);
  });
}

// 一条对话的五步。包一层是为了让「这条的最后一步」不画往下连的竖线——
// 不包的话 .step:last-child 只认整个列表的最后一个，前面的链路会拖一根悬空的线。
function drawOne(box, rec) {
  const wrap = document.createElement('div');
  wrap.className = 'flow-one';
  box.appendChild(wrap);

  const devName = (rec.device && rec.device.name) || '';
  wrap.appendChild(flowStep({
    kind: 'me', mark: 'ok', label: '听到', who: devName, when: clockOf(rec.t),
    body: rec.query,
  }));

  wrap.appendChild(flowStep({
    kind: 'mine', mark: rec.answer ? 'ok' : 'skip', label: '小爱回复',
    body: rec.answer || '没有回复（可能被直接打断了）',
  }));

  const tr = rec.trace;
  if (!tr) {
    // 回执没到 / 没配：只画到第二步，别硬编一段假的
    // 重启前留下来的记录（采集器从 jsonl 回填的）如果没有回执，就别再提示去配地址了
    wrap.appendChild(flowStep({
      kind: 'skip', mark: 'skip', label: '执行结果',
      body: rec.restored ? '这条是重启前留下的，没有回执' : '还没有收到回传',
      note: rec.restored ? '回执只留最近几十条，升级时更早的就过期了'
        : '回执由 HA 集成发回；一直空着就在集成设置里填「采集器地址」',
    }));
    return;
  }

  wrap.appendChild(renderTakeover(tr));
  if (tr.action) {
    wrap.appendChild(renderAction(tr.action));
    wrap.appendChild(renderResult(tr));
  } else if (tr.kind === 'confirm') {
    wrap.appendChild(flowStep({
      mark: 'skip', label: '控制设备', body: '等你确认，还没有动',
    }));
  }
  // 没接管也没动作时，结论就在「没有接管」那步，不用硬凑两步出来
}

// 第三步：有没有压掉小爱、有没有补话
// 没接管也要说清是哪一类。以前全归成「没听出说的是哪台设备」，可实际上
// 大部分是「本来就不该我们管」（放歌、米家设备、没勾进清单），用户分不清
// 是漏配了还是正常跳过，所以每种原因都带一个分类标签。
const WHY = {
  chat: { tag: '闲聊', body: '没有要做的动作，不用插手' },
  media: { tag: '播放类', body: '放歌、暂停、切歌、调音量，小爱自己来' },
  mi_device: { tag: '米家设备', body: '小爱自己会执行，我们不动' },
  not_included: {
    tag: '未纳入接管', body: '「%s」没勾进接管清单',
    note: '想让我们管它：设置 → 设备与音箱，把它勾上',
  },
  no_device: { tag: '没听出设备', body: '听懂了要做什么，但家里没找到这台设备' },
  no_verb: { tag: '没听出动作', body: '认出了设备，但没听出要做什么' },
  no_entities: {
    tag: '还没配置', body: '设置里还没勾选要接管的设备',
    note: '设置 → 设备与音箱，先勾几台',
  },
  ambiguous: { tag: '在反问', body: '有几台一样像，问了要哪一台' },
  choice_unclear: { tag: '没听清', body: '反问之后没听出是哪台，这次没动', tone: 'warn' },
  duplicate: { tag: '重复', body: '这句刚被另一台音箱处理过，这台只停嘴' },
  duplicate_rid: { tag: '重复', body: '同一条记录重复上报，跳过' },
  disabled: { tag: '已关闭', body: '接管开关是关的' },
  unsupported: { tag: '不支持', body: '这台设备不支持这个动作', tone: 'warn' },
  entity_missing: { tag: '找不到实体', body: '设备在 HA 里被删了或改名了', tone: 'warn' },
};

function renderTakeover(tr) {
  const h = tr.hush || {};

  if (tr.action || tr.kind === 'confirm') {
    // 真插了手：重点说「压没压住、说了什么」
    // 执行路径是先做后说，回查没回来之前 text 还是空的 —— 别写成「没有补话」
    const pending = !h.text && tr.action && !tr.verify && tr.kind !== 'confirm';
    const said = h.text || (pending ? '先打断小爱，等回查完再开口'
                                    : '打断了小爱，没有补话');
    const mode = h.mode === 'duck'
      ? (h.duck ? '闪避：先压音量再停' : '闪避：这台没有音量控制，退回只暂停')
      : (h.mode === 'pause' ? '温和：只暂停' : '');
    return flowStep({
      mark: 'ok', label: 'EchoRosetta 接手',
      body: h.ok ? said : '没配到这台音箱，只执行、没吭声',
      note: h.ok ? (mode || '先按停小爱那句，再用这台音箱补一句') : '',
    });
  }

  const row = WHY[tr.why];
  if (!row) {
    return flowStep({ mark: 'skip', label: '没有接管', body: '这句话没有触发动作' });
  }
  // 「未纳入接管」要说清是哪一台，不然用户不知道该去勾哪个
  const body = row.body.indexOf('%s') >= 0
    ? row.body.replace('%s', tr.why_name || '这台设备')
    : row.body;
  return flowStep({
    mark: 'skip',
    label: '没有接管', tag: row.tag, tagTone: row.tone,
    body, note: row.note || '',
  });
}

// 第四步：动的是哪台、做什么
function renderAction(a) {
  const name = a.name || a.entity_id || '未知设备';
  const verb = VERB_CN[a.verb] || a.verb || '操作';
  const bits = [];
  if (a.service) bits.push(a.service);
  if (a.power) bits.push('同时打开了电源');
  if (a.value != null && a.value !== '') bits.push('参数 ' + a.value);
  return flowStep({
    mark: a.ok === false ? 'bad' : 'ok',
    label: '控制设备',
    body: name + ' · ' + verb,
    note: bits.join(' · '),
  });
}

// 第五步：成没成
function renderResult(tr) {
  const v = tr.verify;
  if (tr.error) {
    return flowStep({ mark: 'bad', label: '结果', body: '执行失败', note: tr.error, noteBad: true });
  }
  if (!v) {
    return flowStep({
      mark: 'skip', label: '结果', body: '已下发，没有回查',
      note: '回查秒数填了 0 就看不到设备到底动没动',
    });
  }
  const ms = v.ms ? (v.ms / 1000).toFixed(1) + ' 秒' : '';
  if (v.ok === true) {
    return flowStep({ mark: 'ok', label: '结果', body: '设备有反应了',
                      note: ms ? ms + '确认，说完才开口' : '' });
  }
  if (v.ok === null) {
    // 判不了的设备（button / L05C 那种状态永远 on 的 media_player）：
    // 别写成失败，用户会以为没执行
    return flowStep({
      mark: 'skip', label: '结果', body: '已下发，这台看不出结果',
      note: '它没有能回查的状态，只能按「发出去了」算',
    });
  }
  return flowStep({
    mark: 'bad', label: '结果', body: '设备没动',
    note: (ms ? '等了 ' + ms + '，' : '') + '状态没变成期望的样子，可能离线或卡住了',
    noteBad: true,
  });
}

// 一步：左边圆点 + 竖线，右边标题 / 内容 / 小注
function flowStep(o) {
  const el = document.createElement('div');
  el.className = 'step ' + [o.kind || '', o.mark || ''].join(' ').trim();

  const dot = document.createElement('span');
  dot.className = 'step-dot';

  const body = document.createElement('div');
  body.className = 'step-body';

  const head = document.createElement('div');
  head.className = 'step-head';
  const b = document.createElement('b');
  b.textContent = o.label;
  head.appendChild(b);
  if (o.tag) {
    const t = document.createElement('span');
    t.className = 'step-tag' + (o.tagTone === 'warn' ? ' warn' : '');
    t.textContent = o.tag;
    head.appendChild(t);
  }
  if (o.who) head.appendChild(muted(o.who, 'step-who'));
  if (o.when) head.appendChild(muted(o.when, 'step-when'));

  body.appendChild(head);
  if (o.body) {
    const p = document.createElement('p');
    p.className = 'step-text';
    p.textContent = o.body;        // 一律 textContent：原话里什么字符都可能有
    body.appendChild(p);
  }
  if (o.note) {
    const n = document.createElement('p');
    n.className = 'step-note' + (o.noteBad ? ' bad' : '');
    n.textContent = o.note;
    body.appendChild(n);
  }

  el.append(dot, body);
  return el;
}

function muted(words, cls) {
  const s = document.createElement('span');
  s.className = cls;
  s.textContent = words;
  return s;
}

// t 是采集器写的本地时间（YYYY-MM-DDTHH:MM:SS）

// 步骤里给绝对时刻，:17 这种相对时间放在标题旁边容易看错是哪句
function clockOf(t) {
  const d = parseT(t);
  return d ? hmOf(d) : '';
}

function parseT(t) {
  if (!t) return null;
  const d = new Date(String(t).replace(' ', 'T'));
  return isNaN(d.getTime()) ? null : d;
}

function hmOf(d) {
  const p = (n) => (n < 10 ? '0' + n : '' + n);
  return p(d.getHours()) + ':' + p(d.getMinutes());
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
    text('lg-user', '已登录' + (s.user_id ? ' · ' + s.user_id : ''));
    text('lg-token', p.token_age == null ? ''
      : ('令牌约 ' + Math.max(1, Math.round(p.token_age / 60)) + ' 分钟前刷新'));
  }
  if (!panel) return;

  text('qr-state', QR_TEXT[q.state] || q.state || '—');
  if (q.state === 'waiting') {
    text('qr-msg', '剩余 ' + q.expires_in + ' 秒 · 用米家 App 扫一下');
  } else if (q.message) {
    text('qr-msg', q.message);
  } else if (q.state === 'done') {
    text('qr-msg', '账号 ' + (q.user_id || ''));
  } else if (q.state === 'idle') {
    text('qr-msg', '正在申请二维码…');
  }

  // 过期自动换一张；没登录但还没有码（首屏、刚退出登录）也自动来一张
  const need = q.state === 'expired' ||
    (!loggedIn && (q.state === 'idle' || q.state === 'done'));
  if (need && !qrBusy && (q.state === 'expired' || Date.now() - qrTriedAt > 5000)) requestQr();
}

async function requestQr() {
  qrBusy = true;
  qrTriedAt = Date.now();
  text('qr-msg', '正在申请二维码…');
  text('qr-state', QR_TEXT.idle);
  try {
    const r = await post('/api/login/qr');
    const box = $('qr');
    box.innerHTML = '';
    const img = document.createElement('img');
    img.src = '/api/login/qr.png?ts=' + Date.now();
    img.alt = '小米登录二维码';
    img.onerror = () => { box.innerHTML = '<span class="muted">图片加载失败</span>'; };
    box.appendChild(img);
    text('qr-state', QR_TEXT.waiting);
    text('qr-msg', '二维码 ' + r.expires_in + ' 秒内有效');
  } catch (e) {
    text('qr-state', QR_TEXT.error);
    text('qr-msg', e.message);
  } finally {
    qrBusy = false;
  }
  // 不再主动 refreshStatus：让 2 秒一次的状态轮询去对齐，避免反复申请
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

/* ---------- 音箱 ---------- */
// 列表缓存：勾选时本地先改、再整体提交，不必每点一下就重拉一次小米接口
let devCache = [];

async function loadDevices() {
  const ul = $('dev-list');
  ul.innerHTML = '<li class="empty">加载中…</li>';
  try {
    const r = await api('/api/devices');
    devCache = r.devices || [];
    if (!devCache.length) { ul.innerHTML = '<li class="empty">这个账号下没有找到音箱</li>'; return; }
    renderDevices();
  } catch (e) {
    ul.innerHTML = '<li class="empty">' + e.message + '</li>';
  }
}

function renderDevices() {
  const ul = $('dev-list');
  const chosen = devCache.filter((d) => d.selected);
  text('dev-sum', chosen.length
    ? '已选 ' + chosen.length + ' 台'
    : '还没选音箱');

  ul.innerHTML = '';
  devCache.forEach((d) => {
    const li = document.createElement('li');
    li.className = 'dev' + (d.selected ? ' sel' : '');

    const ico = document.createElement('span');
    ico.className = 'dev-ico';
    ico.innerHTML = '<svg viewBox="0 0 24 24"><rect x="6" y="3" width="12" height="18" rx="3.4"/>'
      + '<path d="M9.5 8.5h5M9.5 12h5"/><circle cx="12" cy="16.6" r="1.1"/></svg>';

    const body = document.createElement('div');
    body.className = 'dev-body';
    const name = document.createElement('div');
    name.className = 'dev-name';
    name.textContent = d.name || d.miot_did;      // 用 textContent：设备名可能带特殊字符
    const meta = document.createElement('div');
    meta.className = 'dev-meta';
    meta.textContent = [d.hardware, d.online === false ? '离线' : '']
      .filter(Boolean).join(' · ') || '状态未知';
    body.append(name, meta);

    const side = document.createElement('div');
    side.className = 'dev-side';
    if (d.last_error) {
      side.textContent = '出错';
      side.title = d.last_error;
      side.classList.add('bad');
    } else if (d.selected) {
      side.textContent = (d.ok ? '正常' : '等待') + ' · ' + (d.records || 0) + ' 句';
    }

    // 开关：点整行也能切换
    const sw = document.createElement('label');
    sw.className = 'switch';
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.className = 'sw';
    box.checked = !!d.selected;
    box.setAttribute('aria-label', d.name || d.miot_did);
    box.onchange = () => toggleDevice(d, box.checked);
    sw.appendChild(box);

    li.append(ico, body, side, sw);
    li.onclick = (ev) => {
      if (sw.contains(ev.target)) return;      // 开关自己会触发 change
      box.checked = !box.checked;
      toggleDevice(d, box.checked);
    };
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
// 设置项：点标题展开/收起。开关在标题行里，点它不该连带展开
document.querySelectorAll('.set-head').forEach((head) => {
  head.onclick = (ev) => {
    if (ev.target.closest('.switch')) return;
    head.parentElement.classList.toggle('open');
  };
});

// 上次载入/保存后的表单快照，用来判断有没有改动
let cfgSig = '';

function readCfgForm() {
  return {
    poller: {
      interval: parseFloat($('cf-interval').value) || 1.0,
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
  syncCfgView();
}

// 收起时也要能看出当前值，不用点开
function syncCfgView() {
  const iv = $('cf-interval').value.trim();
  const lm = $('cf-limit').value.trim();
  text('cf-interval-val', (iv || '—') + ' 秒');
  text('cf-limit-val', (lm || '—') + ' 条');
  text('cf-jsonl-val', $('cf-jsonl').checked ? '已开' : '已关');
  const on = $('cf-wh').checked;
  const url = $('cf-wh-url').value.trim();
  let host = '';
  try { host = url ? new URL(url).host : ''; } catch (e) { host = ''; }
  text('cf-wh-val', on ? (host || '已开') : '已关');
}

function listenCfg() {
  ['cf-interval', 'cf-limit', 'cf-wh-url'].forEach((id) => {
    $(id).addEventListener('input', () => { text('save-msg', ''); syncSaveBtn(); });
  });
  ['cf-jsonl', 'cf-wh'].forEach((id) => {
    $(id).addEventListener('change', () => { text('save-msg', ''); syncSaveBtn(); });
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
    syncAuthRow(!!(c.auth && c.auth.has_password));
    cfgSig = cfgSigNow();
    syncSaveBtn();
  } catch (e) { /* ignore */ }
}

/* ---------- 管理密码（设置页那一项） ---------- */
let authHas = false;

function syncAuthRow(has) {
  authHas = !!has;
  text('cf-auth-val', authHas ? '已设置' : '未设置');
  $('cf-auth-old-wrap').hidden = !authHas;
  $('btn-auth-off').hidden = !authHas;
  text('cf-auth-new-label', authHas ? '新密码' : '设一个密码');
}

// 密码单独走自己的接口：不跟「保存设置」一起发，改了也不会丢别的设置
$('btn-auth-save').onclick = async () => {
  const old = $('cf-auth-old').value;
  const a = $('cf-auth-new').value;
  const b = $('cf-auth-new2').value;
  if (authHas && !old) return text('auth-msg', '先填当前密码');
  if (!a) return text('auth-msg', '先填一个新密码');
  if (a.length < 4) return text('auth-msg', '至少 4 位');
  if (a !== b) return text('auth-msg', '两次输入不一致');
  text('auth-msg', '正在保存…');
  try {
    await post('/api/auth/password', { old, new: a });
    $('cf-auth-old').value = '';
    $('cf-auth-new').value = '';
    $('cf-auth-new2').value = '';
    syncAuthRow(true);
    text('auth-msg', '已保存，下次打开就要输它了');
  } catch (e) {
    text('auth-msg', e.message);
  }
};

$('btn-auth-off').onclick = async () => {
  const old = $('cf-auth-old').value;
  if (!old) return text('auth-msg', '先填当前密码');
  if (!confirm('关掉之后，谁打开这个网页都能看记录、改设置、退出登录，确定？')) return;
  text('auth-msg', '正在关闭…');
  try {
    await post('/api/auth/password', { old, new: '' });
    $('cf-auth-old').value = '';
    $('cf-auth-new').value = '';
    $('cf-auth-new2').value = '';
    syncAuthRow(false);
    text('auth-msg', '已关闭');
  } catch (e) {
    text('auth-msg', e.message);
  }
};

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
    text('save-msg', '已保存 ' + new Date().toLocaleTimeString());
  } catch (e) {
    text('save-msg', e.message);
  }
};

$('btn-test').onclick = async () => {
  text('test-msg', '发送中…');
  try {
    await post('/api/test-push', {
      webhook: { enabled: true, url: $('cf-wh-url').value.trim() },
    });
    text('test-msg', '推送成功');
  } catch (e) {
    text('test-msg', '失败：' + e.message);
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
let upStop = false;         // 停止进度轮询（装完了 / 失败了）

async function loadAbout() {
  try {
    const v = await api('/api/version');
    text('ab-ver', 'EchoRosetta v' + v.version);
    text('ab-meta', v.docker ? 'Docker 容器' : '本机运行');
    text('ab-run', v.docker ? 'Docker 容器' : '本机直接运行');
    text('ab-dir', v.app_root || '—');
    text('ab-repo', 'github.com/' + (v.update_repo || ''));
    paintIntegration(v.integration || {}, v.version);
    const l = v.last || {};
    if (l.to) {
      $('ab-last-card').hidden = false;
      text('ab-last', 'v' + l.from + ' → v' + l.to + ' · ' +
        new Date(l.at * 1000).toLocaleDateString());
      $('btn-rollback').hidden = !l.backup;     // 回滚过一次就没备份了
    } else {
      $('ab-last-card').hidden = true;
    }
  } catch (e) {
    text('ab-ver', '拿不到版本信息');
    text('ab-meta', e.message);
  }
}

/* 版本比较：只按数字段比（0.10 > 0.9，字符串比会反过来） */
function cmpVer(a, b) {
  const pa = String(a || '').split('.').map((x) => parseInt(x, 10) || 0);
  const pb = String(b || '').split('.').map((x) => parseInt(x, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const x = pa[i] || 0;
    const y = pb[i] || 0;
    if (x !== y) return x > y ? 1 : -1;
  }
  return 0;
}

/* HA 集成版本：集成每次回执都自报版本（0.6.0 起），拿它和采集器版本比。
   两边同号发布 —— 集成落后就直接告诉用户去 HA 更新，而不是让人自己猜。
   三种情况要分开说：
     - 没有回执也没有版本 → 没装集成（或装了但从没接管过），整块不显示；
     - 有回执但没版本 → 集成比 0.6.0 旧，那之前不带这个字段；
     - 有版本 → 比大小。 */
function paintIntegration(it, cur) {
  const card = $('ab-ha-card');
  const ver = it.version || '';
  if (!ver && !it.traces) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const bv = $('ab-ha-ver');
  const bs = $('ab-ha-state');
  const msg = $('ab-ha-msg');
  text('ab-ha-when', it.at ? '最近回执 ' + new Date(it.at * 1000).toLocaleString() : '');
  msg.hidden = true;
  msg.textContent = '';

  if (!ver) {
    text('ab-ha-ver', '未知（0.6.0 及更早）');
    bv.className = 'warn';
    text('ab-ha-state', '该更新了');
    bs.className = 'warn';
    msg.textContent = '检测到 HA 集成在回传执行结果，但它没上报版本 —— 0.6.0 及更早的集成'
      + '不带这个字段。去 HA 的应用市场（HACS）点更新、重启 HA，这里就能显示版本了。';
    msg.hidden = false;
    return;
  }

  text('ab-ha-ver', 'v' + ver);
  bv.className = '';
  const d = cmpVer(ver, cur);
  if (d < 0) {
    text('ab-ha-state', '可更新到 v' + cur);
    bs.className = 'warn';
    msg.textContent = 'HA 集成比采集器旧（两边同号发布）。去 HA 的应用市场（HACS）点更新，'
      + '再重启 HA；手动装的就把 custom_components/echorosetta 整个覆盖过去。';
    msg.hidden = false;
  } else if (d > 0) {
    text('ab-ha-state', '比采集器新');
    bs.className = 'warn';
    msg.textContent = 'HA 集成比这个采集器新 —— 采集器也该升一下，两边版本一致才不会有行为差异。';
    msg.hidden = false;
  } else {
    text('ab-ha-state', '已是最新');
    bs.className = 'good';
  }
}

$('btn-check').onclick = async () => {
  text('ab-msg', '检查中…');
  $('btn-upgrade').hidden = true;
  $('ab-notes').hidden = true;
  $('up-wrap').hidden = true;
  upManifest = null;
  try {
    const r = await post('/api/update/check', {});
    if (r.has_update) {
      upManifest = r;
      text('ab-msg', '有新版 v' + r.version + '，当前 v' + r.current);
      text('ab-new', 'v' + r.version);
      $('btn-upgrade').hidden = false;
      if (r.notes) {
        $('ab-notes').hidden = false;
        $('ab-notes').textContent = r.notes;
      }
    } else {
      text('ab-msg', '已经是最新的 v' + r.current);
    }
  } catch (e) {
    text('ab-msg', '检查失败：' + e.message);
  }
};

/* 升级进度：后端按阶段 + 下载字节数算百分比 */
function setUp(pct, stage, showBar = true) {
  if (showBar) $('up-wrap').hidden = false;
  text('up-pct', Math.max(0, Math.min(100, Math.round(pct))) + '%');
  text('up-stage', stage || '');
  $('up-bar').style.width = Math.max(0, Math.min(100, pct)) + '%';
}

async function pollProgress() {
  let lastPct = 0;
  for (let i = 0; i < 600; i++) {
    if (upStop) return true;
    let p = null;
    try {
      p = await api('/api/update/progress');
    } catch (e) {
      // 服务正在重启：接口断了很正常，保持当前进度继续等
      await sleep(700);
      continue;
    }
    if (p && p.active) {
      lastPct = p.percent || lastPct;
      setUp(lastPct, p.stage);
    }
    if (p && p.error) {
      text('ab-msg', '升级失败：' + p.error);
      $('btn-upgrade').disabled = false;
      return false;
    }
    await sleep(600);
  }
  return true;
}

// 重启期间接口会断，轮询到新版本号就自动刷新页面
function waitRestart(target) {
  let n = 0;
  const timer = setInterval(async () => {
    n += 1;
    try {
      const v = await api('/api/version');
      if (!target || v.version === target) {
        clearInterval(timer);
        setUp(100, '已更新，正在重新加载…');
        setTimeout(() => { if (typeof location !== 'undefined') location.reload(); }, 700);
        return;
      }
    } catch (e) { /* 正在重启，正常 */ }
    if (n > 60) {
      clearInterval(timer);
      text('ab-msg', '等太久了，请手动刷新页面');
    }
  }, 1500);
}

$('btn-upgrade').onclick = async () => {
  if (!upManifest) return;
  if (!confirm('会用新版本替换程序并重启采集器（约 5 秒），确定升级？')) return;
  $('btn-upgrade').disabled = true;
  text('ab-msg', '');
  setUp(2, '准备下载');
  upStop = false;
  pollProgress();
  try {
    await post('/api/update/apply', upManifest);
  } catch (e) {
    upStop = true;
    text('ab-msg', '升级失败：' + e.message);
    $('btn-upgrade').disabled = false;
    return;
  }
  upStop = true;
  setUp(100, '正在重启…');
  waitRestart(upManifest.version);
};

$('btn-rollback').onclick = async () => {
  if (!confirm('回滚会用上次的备份覆盖当前程序并重启，确定？')) return;
  text('ab-rb-msg', '正在回滚…');
  try {
    await post('/api/update/rollback');
  } catch (e) {
    text('ab-rb-msg', '回滚失败：' + e.message);
    return;
  }
  text('ab-rb-msg', '已回滚，正在重启…');
  waitRestart(null);
};

/* ---------- 日志 ---------- */
// 默认「新的在前」：来这儿多半是刚出了事，最新那行在第一屏才找得到。
// 选择记在本地，刷新页面、换设备不强求同步。
let logDesc = (localStorage.getItem('er.logDesc') || '1') !== '0';
let logSig = '';

function paintOrder() {
  document.querySelectorAll('#log-order button').forEach((b) => {
    const on = (b.dataset.order === 'desc') === logDesc;
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}
paintOrder();

$('log-order').onclick = (e) => {
  const b = e.target.closest('button[data-order]');
  if (!b) return;
  const want = b.dataset.order === 'desc';
  if (want === logDesc) return;
  logDesc = want;
  localStorage.setItem('er.logDesc', logDesc ? '1' : '0');
  paintOrder();
  logSig = '';
  loadLogs();
};

async function loadLogs() {
  if (!$('tab-logs').classList.contains('active') && !$('log-auto').checked) return;
  try {
    const r = await api('/api/logs?n=120');
    let rows = r.logs || [];
    if (logDesc) rows = rows.slice().reverse();   // 后端给的是旧→新
    // 内容没变就别重建：自动刷新每 3 秒一次，重建会打断选中文字
    const sig = logDesc + '|' + rows.map((l) => l.t + l.msg).join('\u0001');
    if (sig === logSig) return;
    logSig = sig;

    const box = $('logs');
    box.innerHTML = '';
    if (!rows.length) {
      box.innerHTML = '<p class="empty">还没有日志。</p>';
      return;
    }
    const frag = document.createDocumentFragment();
    rows.forEach((l) => {
      const line = document.createElement('div');
      line.className = 'log-line' + (l.level === 'error' ? ' error'
        : l.level === 'warn' ? ' warn' : '');
      const t = document.createElement('span');
      t.className = 'lt';
      t.textContent = l.t || '';
      const m = document.createElement('span');
      m.className = 'lm';
      m.textContent = l.msg || '';
      line.append(t, m);
      frag.appendChild(line);
    });
    box.appendChild(frag);
  } catch (e) { /* ignore */ }
}
$('log-auto').onchange = () => { if ($('log-auto').checked) loadLogs(); };

/* ---------- 管理密码 ---------- */
// 进门之前什么都不轮询：没密码的实例行为和以前一样，直接 startUI()
let uiStarted = false;
function startUI() {
  if (uiStarted) return;
  uiStarted = true;
  showTab((location.hash || '').replace('#', ''), false);
  refreshStatus();
  setInterval(refreshStatus, 2000);
  setInterval(() => { if ($('log-auto').checked) loadLogs(); }, 3000);
}

$('gate-form').onsubmit = async (e) => {
  e.preventDefault();
  const pw = $('gate-pw').value;
  if (!pw) return;
  const btn = $('gate-btn');
  btn.disabled = true;
  text('gate-msg', '正在验证…');
  try {
    await post('/api/auth/login', { password: pw });
    $('gate').hidden = true;
    $('gate-pw').value = '';
    text('gate-msg', '');
    startUI();
    refreshStatus();
    loadConfig();
  } catch (err) {
    text('gate-msg', err.message);     // 「密码不对（还可以试 4 次）」来自后端
    $('gate-pw').select();
  } finally {
    btn.disabled = false;
  }
};

/* ---------- 启动 ---------- */
(async () => {
  try {
    const s = await api('/api/auth/state');
    if (s.enabled && !s.authed) {
      showGate('');
      return;                      // 验证通过后由 gate 表单接着 startUI()
    }
  } catch (e) {
    // 接口本身不通时不拦人：页面自己会出现「拿不到」之类的提示，比干等着强
  }
  startUI();
})();
