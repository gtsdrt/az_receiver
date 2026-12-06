'use strict';

/* NetTool 云端汇总 · 纯前端仪表盘
 * 直接调用接收端的 /api/health、/api/stats、/api/reset。
 * 访问密钥（如有）只保存在浏览器本地存储，不会出现在页面源码或仓库里。
 */

const STORAGE = {
  endpoint: 'nettool.dashboard.endpoint',
  key: 'nettool.dashboard.key',
  remember: 'nettool.dashboard.remember',
  interval: 'nettool.dashboard.interval',
};

const HISTORY_LIMIT = 90;

const bi = (zh, en) => `${zh} / ${en}`;

const state = {
  base: '',
  key: '',
  sessions: [],
  selected: null,
  detail: null,
  interval: 5000,
  timer: null,
  history: new Map(),
  loading: false,
  lastUpdated: 0,
};

const $ = (id) => document.getElementById(id);

const fmt = {
  int: (n) => (Number.isFinite(n) ? n.toLocaleString('zh-CN') : '–'),
  bytes(value) {
    if (!Number.isFinite(value) || value < 0) return '–';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let v = value;
    let i = 0;
    while (v >= 1000 && i < units.length - 1) { v /= 1000; i += 1; }
    return i === 0 ? `${Math.round(v)} B` : `${v.toFixed(v >= 100 ? 0 : v >= 10 ? 1 : 2)} ${units[i]}`;
  },
  mbps(bytesPerSecond) {
    if (!Number.isFinite(bytesPerSecond)) return '–';
    const bits = bytesPerSecond * 8;
    if (bits < 1e6) return `${(bits / 1e3).toFixed(1)} kbps`;
    return `${(bits / 1e6).toFixed(1)} Mbps`;
  },
  pct(fraction) {
    if (!Number.isFinite(fraction)) return '–';
    return `${(fraction * 100).toFixed(2)}%`;
  },
  ms(value) {
    if (!Number.isFinite(value)) return '–';
    return value >= 10 ? `${value.toFixed(1)} ms` : `${value.toFixed(3)} ms`;
  },
  ago(epochSeconds) {
    if (!epochSeconds) return '–';
    const diff = Math.max(0, Date.now() / 1000 - epochSeconds);
    if (diff < 2) return bi('刚刚', 'just now');
    if (diff < 60) return bi(`${Math.floor(diff)} 秒前`, `${Math.floor(diff)} sec ago`);
    if (diff < 3600) return bi(`${Math.floor(diff / 60)} 分钟前`, `${Math.floor(diff / 60)} min ago`);
    if (diff < 86400) return bi(`${Math.floor(diff / 3600)} 小时前`, `${Math.floor(diff / 3600)} hr ago`);
    return bi(`${Math.floor(diff / 86400)} 天前`, `${Math.floor(diff / 86400)} day${Math.floor(diff / 86400) === 1 ? '' : 's'} ago`);
  },
  clock(ts) {
    const d = new Date(ts);
    return d.toLocaleTimeString('zh-CN', { hour12: false });
  },
};

function normalizeBase(input) {
  const raw = String(input || '').trim();
  if (!raw) return '';
  try {
    const url = new URL(raw);
    if (url.protocol !== 'https:' && url.protocol !== 'http:') return '';
    return url.origin;
  } catch {
    return '';
  }
}

async function api(path, { method = 'GET', params = {} } = {}) {
  const url = new URL(path, `${state.base}/`);
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      url.searchParams.set(key, String(value));
    }
  }
  const headers = {};
  if (state.key) headers['x-functions-key'] = state.key;

  const response = await fetch(url.toString(), {
    method,
    headers,
    cache: 'no-store',
    redirect: 'follow',
  });
  const text = await response.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { /* 非 JSON 响应 */ }
  }
  if (!response.ok) {
    const error = new Error((data && (data.message || data.error)) || `HTTP ${response.status}`);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

/* ---------- 连接信息 ---------- */

function loadConnection() {
  try {
    state.base = normalizeBase(localStorage.getItem(STORAGE.endpoint) || '');
    const remember = localStorage.getItem(STORAGE.remember) !== '0';
    const savedKey = remember
      ? localStorage.getItem(STORAGE.key)
      : sessionStorage.getItem(STORAGE.key);
    state.key = savedKey || '';
    $('input-remember').checked = remember;
    $('input-endpoint').value = state.base;
    $('input-key').value = state.key;
  } catch {
    /* 隐私模式下存储不可用，忽略 */
  }
}

function saveConnection(base, key, remember) {
  state.base = base;
  state.key = key;
  try {
    localStorage.setItem(STORAGE.endpoint, base);
    localStorage.setItem(STORAGE.remember, remember ? '1' : '0');
    if (remember) {
      localStorage.setItem(STORAGE.key, key);
      sessionStorage.removeItem(STORAGE.key);
    } else {
      sessionStorage.setItem(STORAGE.key, key);
      localStorage.removeItem(STORAGE.key);
    }
  } catch { /* 忽略存储失败 */ }
}

function clearConnection() {
  state.base = '';
  state.key = '';
  state.selected = null;
  state.detail = null;
  state.sessions = [];
  state.history.clear();
  stopTimer();
  try {
    localStorage.removeItem(STORAGE.endpoint);
    localStorage.removeItem(STORAGE.key);
    localStorage.removeItem(STORAGE.remember);
    sessionStorage.removeItem(STORAGE.key);
  } catch { /* 忽略 */ }
  renderSessions();
  renderDetail();
  renderKpis();
  setStatus('idle', bi('未连接', 'Disconnected'));
  showError('');
  $('connect-panel').hidden = false;
}

/* ---------- 状态与错误 ---------- */

function setStatus(kind, text) {
  const pill = $('status');
  pill.dataset.state = kind;
  pill.textContent = text;
}

function showError(message) {
  const banner = $('error');
  if (!message) {
    banner.hidden = true;
    banner.textContent = '';
    return;
  }
  banner.hidden = false;
  banner.textContent = message;
}

function explainError(error) {
  if (error && error.status === 401) {
    return bi(
      '密钥无效（401）。请在「连接设置」中更新访问密钥，或改用直连模式。',
      'Invalid key (401). Update the access key in Connection settings, or use direct mode.',
    );
  }
  if (error && error.status === 404) {
    return bi(
      '地址或路由不对（404）。请填写接收端根地址，并确认已部署 /api/stats。',
      'Wrong endpoint or route (404). Enter the receiver root URL and confirm /api/stats is deployed.',
    );
  }
  if (error && error.name === 'TypeError') {
    return bi(
      '无法连接：可能是地址错误、网络不通，或接收端未允许当前站点跨域（CORS）。',
      'Connection failed: check the endpoint, network access, and CORS settings on the receiver.',
    );
  }
  return error && error.message ? `${bi('请求失败', 'Request failed')} · ${error.message}` : bi('请求失败', 'Request failed');
}

/* ---------- 数据刷新 ---------- */

function sessionListSummary() {
  if (!state.base) return bi('尚未连接', 'Not connected');
  const count = state.sessions.length;
  if (!count) return bi('暂无会话', 'No sessions');
  const refresh = state.interval
    ? bi(`每 ${state.interval / 1000} 秒刷新`, `refreshes every ${state.interval / 1000}s`)
    : bi('手动刷新', 'manual refresh');
  return `${count} 个会话 / ${count} ${count === 1 ? 'session' : 'sessions'} · ${refresh}`;
}

async function refresh({ silent = false } = {}) {
  if (!state.base || state.loading) return;
  state.loading = true;
  $('btn-refresh').disabled = true;
  try {
    const list = await api('/api/stats', { params: { full: 1 } });
    state.sessions = Array.isArray(list && list.sessions) ? list.sessions : [];
    state.lastUpdated = Date.now();
    showError('');

    const selectedStillExists = state.selected
      && state.sessions.some((item) => item.session === state.selected);
    if (!selectedStillExists) {
      state.selected = state.sessions.length ? state.sessions[0].session : null;
    }
    state.detail = state.selected
      ? state.sessions.find((item) => item.session === state.selected) || null
      : null;

    if (state.detail) pushHistory(state.detail);
    renderKpis();
    renderSessions();
    renderDetail();
    setStatus('ok', `${bi('已连接', 'Connected')} · ${fmt.clock(state.lastUpdated)}`);
    $('list-sub').textContent = sessionListSummary();
  } catch (error) {
    setStatus('error', bi('连接失败', 'Connection failed'));
    if (!silent) showError(explainError(error));
    if (error && (error.status === 401 || error.status === 404)) showError(explainError(error));
  } finally {
    state.loading = false;
    $('btn-refresh').disabled = false;
  }
}

function pushHistory(detail) {
  if (!detail || !detail.session) return;
  const points = state.history.get(detail.session) || [];
  points.push({
    t: Date.now(),
    pps: Number(detail.pps) || 0,
    loss: Number(detail.loss_rate) || 0,
    packets: Number(detail.packets) || 0,
  });
  while (points.length > HISTORY_LIMIT) points.shift();
  state.history.set(detail.session, points);
}

/* ---------- 渲染 ---------- */

function renderKpis() {
  const totals = state.sessions.reduce(
    (acc, item) => {
      acc.packets += item.packets || 0;
      acc.bytes += item.bytes || 0;
      return acc;
    },
    { packets: 0, bytes: 0 },
  );
  const expected = state.detail ? state.detail.expected : 0;
  const lost = state.detail ? state.detail.lost : 0;

  $('kpi-sessions').textContent = state.base ? fmt.int(state.sessions.length) : '–';
  $('kpi-packets').textContent = state.base ? fmt.int(totals.packets) : '–';
  $('kpi-bytes').textContent = state.base ? fmt.bytes(totals.bytes) : '–';
  $('kpi-loss').textContent = expected > 0 ? fmt.pct(lost / expected) : '–';
  $('kpi-updated').textContent = state.lastUpdated ? fmt.clock(state.lastUpdated) : '–';
}

function lossClass(rate) {
  if (!Number.isFinite(rate) || rate <= 0.0001) return 'loss-ok';
  return rate < 0.02 ? 'loss-warn' : 'loss-bad';
}

function renderSessions() {
  const body = $('session-body');
  body.replaceChildren();
  const sorted = [...state.sessions].sort(
    (a, b) => (b.last_seen || 0) - (a.last_seen || 0),
  );

  for (const item of sorted) {
    const tr = document.createElement('tr');
    tr.setAttribute('aria-selected', item.session === state.selected ? 'true' : 'false');
    tr.tabIndex = 0;

    const cells = [
      ['session', item.session, item.session],
      ['proto', item.proto ? item.proto.toUpperCase() : '–', ''],
      ['num', item.port ? String(item.port) : '–', ''],
      ['num', fmt.int(item.packets), ''],
      ['num', fmt.bytes(item.bytes), ''],
      ['num', fmt.int(item.pps), ''],
      ['num', fmt.pct(item.loss_rate), lossClass(item.loss_rate)],
      ['num', fmt.ago(item.last_seen), ''],
    ];

    for (const [cls, text, extra] of cells) {
      const td = document.createElement('td');
      if (cls !== 'session') td.className = cls;
      else td.className = 'session';
      if (extra) td.classList.add(extra);
      td.textContent = text;
      tr.append(td);
    }

    const select = () => selectSession(item.session);
    tr.addEventListener('click', select);
    tr.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        select();
      }
    });
    body.append(tr);
  }

  $('empty').hidden = sorted.length > 0;
}

function selectSession(session) {
  if (state.selected === session) return;
  state.selected = session;
  state.detail = state.sessions.find((item) => item.session === session) || null;
  renderSessions();
  renderDetail();
}

function addBadge(container, text, kind) {
  const span = document.createElement('span');
  span.className = `badge${kind ? ` ${kind}` : ''}`;
  span.textContent = text;
  container.append(span);
}

function metric(list, label, value, hint) {
  const wrapper = document.createElement('dl');
  wrapper.className = 'metric';
  const dt = document.createElement('dt');
  dt.textContent = label;
  const dd = document.createElement('dd');
  dd.textContent = value;
  if (hint) {
    const small = document.createElement('small');
    small.textContent = ` ${hint}`;
    dd.append(small);
  }
  wrapper.append(dt, dd);
  list.append(wrapper);
}

function renderDetail() {
  const detail = state.detail;
  const title = $('detail-title');
  const sub = $('detail-sub');
  const body = $('detail-body');
  const empty = $('detail-empty');
  const actions = $('detail-actions');

  if (!detail) {
    title.textContent = bi('会话详情', 'Session details');
    sub.textContent = state.selected
      ? bi('加载中…', 'Loading…')
      : bi('从左侧选择一个会话', 'Select a session from the list');
    body.hidden = true;
    empty.hidden = false;
    empty.textContent = state.selected
      ? bi('加载中…', 'Loading…')
      : bi('暂无可展示的数据。', 'No data to display yet.');
    actions.hidden = true;
    $('detail-badges').replaceChildren();
    $('detail-metrics').replaceChildren();
    $('detail-meta').replaceChildren();
    drawSpark([]);
    return;
  }

  body.hidden = false;
  empty.hidden = true;
  actions.hidden = false;
  title.textContent = detail.session;
  const batches = detail.batches || 0;
  sub.textContent = bi(`${batches} 批`, `${batches} ${batches === 1 ? 'batch' : 'batches'}`)
    + ` · ${bi('最近活动', 'last seen')} ${fmt.ago(detail.last_seen)}`;
  $('list-sub').textContent = sessionListSummary();

  const badges = $('detail-badges');
  badges.replaceChildren();
  addBadge(badges, detail.proto ? detail.proto.toUpperCase() : bi('未知协议', 'Unknown protocol'));
  addBadge(badges, detail.header ? bi('带测试头', 'Test header') : bi('无测试头', 'No test header'));
  addBadge(
    badges,
    detail.approx ? bi('近似统计', 'Approximate') : bi('精确统计', 'Exact'),
    detail.approx ? 'warn' : 'good',
  );
  if (detail.instance) addBadge(badges, `${bi('实例', 'Instance')} ${detail.instance}`);

  const metrics = $('detail-metrics');
  metrics.replaceChildren();
  metric(metrics, bi('包数', 'Packets'), fmt.int(detail.packets));
  metric(metrics, bi('字节', 'Bytes'), fmt.bytes(detail.bytes));
  metric(metrics, bi('去重序号', 'Unique seq'), fmt.int(detail.unique));
  metric(metrics, bi('重复', 'Duplicates'), fmt.int(detail.duplicates));
  metric(metrics, bi('乱序', 'Out of order'), fmt.int(detail.out_of_order));
  metric(metrics, bi('丢包', 'Lost'), fmt.int(detail.lost), `${bi('期望', 'expected')} ${fmt.int(detail.expected)}`);
  metric(metrics, bi('丢包率', 'Loss rate'), fmt.pct(detail.loss_rate));
  metric(metrics, bi('包/秒', 'Packets/sec'), fmt.int(detail.pps));
  metric(metrics, bi('带宽', 'Bandwidth'), fmt.mbps(detail.bytes_per_second));
  if (detail.latency_ms) {
    metric(metrics, bi('延迟 min/avg/max', 'Latency min/avg/max'),
      `${fmt.ms(detail.latency_ms.min_ms)} / ${fmt.ms(detail.latency_ms.avg_ms)} / ${fmt.ms(detail.latency_ms.max_ms)}`);
    metric(metrics, bi('抖动', 'Jitter'), fmt.ms(detail.jitter_ms));
  } else {
    metric(metrics, bi('延迟', 'Latency'), '–', bi('需带测试头且两端时钟同步', 'requires test header and clock sync'));
    metric(metrics, bi('抖动', 'Jitter'), '–');
  }
  metric(metrics, bi('平均包/秒', 'Avg packets/sec'), fmt.int(detail.avg_pps));
  metric(metrics, bi('平均带宽', 'Avg bandwidth'), fmt.mbps(detail.avg_bytes_per_second));
  metric(metrics, bi('批次', 'Batches'), fmt.int(detail.batches));

  const meta = $('detail-meta');
  meta.replaceChildren();
  const rows = [
    [bi('序号范围', 'Seq range'), detail.seq_min === null || detail.seq_max === null
      ? '–' : `${fmt.int(detail.seq_min)} – ${fmt.int(detail.seq_max)}`],
    [bi('接收端口', 'Listening ports'), (detail.ports && detail.ports.length) ? detail.ports.join(', ') : '–'],
    [bi('最近批次号', 'Last batch'), detail.last_batch === null ? '–' : fmt.int(detail.last_batch)],
    [bi('来源', 'Peers'), (detail.peers && detail.peers.length) ? detail.peers.join('  ') : '–'],
    [bi('创建时间', 'Created'), detail.created_at ? new Date(detail.created_at * 1000).toLocaleString('zh-CN') : '–'],
    [bi('运行时长', 'Uptime'), detail.elapsed ? `${detail.elapsed.toFixed(1)} 秒 / ${detail.elapsed.toFixed(1)}s` : '–'],
  ];
  for (const [label, value] of rows) {
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.textContent = value;
    meta.append(dt, dd);
  }

  const points = state.history.get(detail.session) || [];
  $('chart-legend').textContent = `最近 ${points.length} 个采样 / Last ${points.length} samples`;
  drawSpark(points);
}

/* ---------- 走势图 ---------- */

function drawSpark(points) {
  const canvas = $('spark');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const cssWidth = canvas.clientWidth || 300;
  const cssHeight = canvas.clientHeight || 90;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(cssWidth * dpr);
  canvas.height = Math.round(cssHeight * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssWidth, cssHeight);

  const padding = { top: 8, right: 6, bottom: 6, left: 6 };
  const width = Math.max(1, cssWidth - padding.left - padding.right);
  const height = Math.max(1, cssHeight - padding.top - padding.bottom);

  ctx.strokeStyle = 'rgba(77, 163, 255, .1)';
  ctx.lineWidth = 1;
  for (let i = 1; i < 4; i += 1) {
    const y = padding.top + (height / 4) * i;
    ctx.beginPath();
    ctx.moveTo(padding.left, y);
    ctx.lineTo(padding.left + width, y);
    ctx.stroke();
  }

  if (points.length < 2) {
    ctx.fillStyle = 'rgba(138, 162, 196, .55)';
    ctx.font = '12px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(bi('等待采样…', 'Waiting…'), padding.left, padding.top + height / 2);
    return;
  }

  const max = Math.max(...points.map((p) => p.pps), 1);
  const stepX = width / (points.length - 1);
  const coords = points.map((point, index) => ({
    x: padding.left + index * stepX,
    y: padding.top + height - (point.pps / max) * height,
  }));

  const gradient = ctx.createLinearGradient(0, padding.top, 0, padding.top + height);
  gradient.addColorStop(0, 'rgba(77, 163, 255, .32)');
  gradient.addColorStop(1, 'rgba(77, 163, 255, 0)');

  ctx.beginPath();
  ctx.moveTo(coords[0].x, padding.top + height);
  for (const point of coords) ctx.lineTo(point.x, point.y);
  ctx.lineTo(coords[coords.length - 1].x, padding.top + height);
  ctx.closePath();
  ctx.fillStyle = gradient;
  ctx.fill();

  ctx.beginPath();
  coords.forEach((point, index) => {
    if (index === 0) ctx.moveTo(point.x, point.y);
    else ctx.lineTo(point.x, point.y);
  });
  ctx.strokeStyle = '#4da3ff';
  ctx.lineWidth = 2;
  ctx.lineJoin = 'round';
  ctx.stroke();

  const last = coords[coords.length - 1];
  ctx.beginPath();
  ctx.arc(last.x, last.y, 3, 0, Math.PI * 2);
  ctx.fillStyle = '#38d39f';
  ctx.fill();
}

/* ---------- 操作 ---------- */

async function resetSession() {
  if (!state.selected) return;
  if (!window.confirm(bi(
    `重置会话「${state.selected}」的统计？数据会归零，但会话保留。`,
    `Reset stats for "${state.selected}"? Data will be cleared, but the session will remain.`,
  ))) return;
  try {
    await api('/api/reset', { method: 'POST', params: { session: state.selected } });
    state.history.delete(state.selected);
    await refresh({ silent: true });
  } catch (error) {
    showError(explainError(error));
  }
}

async function deleteSession() {
  if (!state.selected) return;
  if (!window.confirm(bi(
    `删除会话「${state.selected}」？该会话的统计将无法恢复。`,
    `Delete session "${state.selected}"? Its statistics cannot be recovered.`,
  ))) return;
  try {
    await api('/api/stats', { method: 'DELETE', params: { session: state.selected } });
    state.history.delete(state.selected);
    state.selected = null;
    state.detail = null;
    await refresh({ silent: true });
  } catch (error) {
    showError(explainError(error));
  }
}

function downloadJson() {
  if (!state.detail) return;
  const blob = new Blob([JSON.stringify(state.detail, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `nettool-${state.detail.session}.json`;
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/* ---------- 定时刷新 ---------- */

function stopTimer() {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
}

function restartTimer() {
  stopTimer();
  if (!state.interval) return;
  state.timer = setInterval(() => {
    if (!document.hidden) refresh({ silent: true });
  }, state.interval);
}

/* ---------- 事件绑定与初始化 ---------- */

async function detectEmbedded() {
  try {
    const response = await fetch('/api/health', { cache: 'no-store' });
    if (!response.ok) return false;
    const data = await response.json();
    return Boolean(data && data.ok && data.mode === 'direct');
  } catch {
    return false;
  }
}

function connect() {
  const base = normalizeBase($('input-endpoint').value);
  const key = $('input-key').value.trim();
  const remember = $('input-remember').checked;

  if (!base) {
    showError(bi(
      '接收端地址无效。请填形如 https://xxxx.azurecontainerapps.io 的地址。',
      'Invalid receiver endpoint. Enter a URL such as https://xxxx.azurecontainerapps.io.',
    ));
    return;
  }
  if (!key && base !== window.location.origin) {
    showError(bi('请填写访问密钥，或改用直连模式。', 'Enter an access key, or use direct mode.'));
    return;
  }

  saveConnection(base, key, remember);
  $('connect-panel').hidden = true;
  showError('');
  state.selected = null;
  state.detail = null;
  state.history.clear();
  setStatus('idle', bi('连接中…', 'Connecting…'));

  // 先用匿名 /api/health 区分「地址/宿主问题」和「密钥问题」
  api('/api/health')
    .then(() => refresh())
    .catch((error) => {
      setStatus('error', bi('连接失败', 'Connection failed'));
      showError(explainError(error));
    });
}

async function init() {
  loadConnection();

  const savedInterval = localStorage.getItem(STORAGE.interval);
  if (savedInterval !== null) {
    const value = Number(savedInterval);
    if ([0, 2000, 5000, 10000].includes(value)) state.interval = value;
  }
  $('select-interval').value = String(state.interval);

  $('btn-connect').addEventListener('click', connect);
  $('btn-connect-toggle').addEventListener('click', () => {
    const panel = $('connect-panel');
    panel.hidden = !panel.hidden;
    if (!panel.hidden) $('input-endpoint').focus();
  });
  $('btn-disconnect').addEventListener('click', clearConnection);
  $('btn-refresh').addEventListener('click', () => refresh());
  $('btn-reset').addEventListener('click', resetSession);
  $('btn-delete').addEventListener('click', deleteSession);
  $('btn-json').addEventListener('click', downloadJson);

  $('select-interval').addEventListener('change', (event) => {
    state.interval = Number(event.target.value) || 0;
    try { localStorage.setItem(STORAGE.interval, String(state.interval)); } catch { /* ignore */ }
    restartTimer();
    renderDetail();
  });

  $('input-endpoint').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') connect();
  });
  $('input-key').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') connect();
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && state.base) refresh({ silent: true });
  });

  window.addEventListener('resize', () => {
    const points = state.detail ? state.history.get(state.detail.session) || [] : [];
    drawSpark(points);
  });

  if (state.base && state.key) {
    refresh();
  } else if (await detectEmbedded()) {
    // 由接收端容器直接提供页面：同源、无需密钥
    state.base = window.location.origin;
    state.key = '';
    $('connect-panel').hidden = true;
    $('input-endpoint').value = state.base;
    setStatus('idle', bi('连接中…', 'Connecting…'));
    refresh();
  } else {
    $('connect-panel').hidden = false;
    setStatus('idle', bi('未连接', 'Disconnected'));
  }
  restartTimer();
}

init();
