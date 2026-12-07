'use strict';

/* NetTool Cloud Dashboard · front-end only
 * Calls the receiver's /api/health, /api/stats and /api/reset directly.
 * An access key (if any) is kept only in browser storage; it never appears in
 * the page source or the repository.
 */

const STORAGE = {
  endpoint: 'nettool.dashboard.endpoint',
  key: 'nettool.dashboard.key',
  remember: 'nettool.dashboard.remember',
  interval: 'nettool.dashboard.interval',
};

const HISTORY_LIMIT = 90;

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
  int: (n) => (Number.isFinite(n) ? n.toLocaleString('en-US') : '–'),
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
    if (diff < 2) return 'just now';
    if (diff < 60) return `${Math.floor(diff)} sec ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)} min ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} hr ago`;
    const days = Math.floor(diff / 86400);
    return `${days} day${days === 1 ? '' : 's'} ago`;
  },
  clock(ts) {
    const d = new Date(ts);
    return d.toLocaleTimeString('en-US', { hour12: false });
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
    try { data = JSON.parse(text); } catch { /* not a JSON response */ }
  }
  if (!response.ok) {
    const error = new Error((data && (data.message || data.error)) || `HTTP ${response.status}`);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

/* ---------- connection ---------- */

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
    /* storage unavailable in private mode; ignore */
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
  } catch { /* ignore storage failures */ }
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
  } catch { /* ignore */ }
  renderSessions();
  renderDetail();
  renderKpis();
  setStatus('idle', 'Disconnected');
  showError('');
  $('connect-panel').hidden = false;
}

/* ---------- status and errors ---------- */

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
    return 'Invalid key (401). Update the access key in Connection settings, or use direct mode.';
  }
  if (error && error.status === 404) {
    return 'Wrong endpoint or route (404). Enter the receiver root URL and confirm /api/stats is deployed.';
  }
  if (error && error.name === 'TypeError') {
    return 'Connection failed: check the endpoint, network access, and CORS settings on the receiver.';
  }
  return error && error.message ? `Request failed · ${error.message}` : 'Request failed';
}

/* ---------- data refresh ---------- */

function sessionListSummary() {
  if (!state.base) return 'Not connected';
  const count = state.sessions.length;
  if (!count) return 'No sessions';
  const refresh = state.interval
    ? `refreshes every ${state.interval / 1000}s`
    : 'manual refresh';
  return `${count} ${count === 1 ? 'session' : 'sessions'} · ${refresh}`;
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
    setStatus('ok', `Connected · ${fmt.clock(state.lastUpdated)}`);
    $('list-sub').textContent = sessionListSummary();
  } catch (error) {
    setStatus('error', 'Connection failed');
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

/* ---------- rendering ---------- */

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
    title.textContent = 'Session details';
    sub.textContent = state.selected
      ? 'Loading…'
      : 'Select a session from the list';
    body.hidden = true;
    empty.hidden = false;
    empty.textContent = state.selected
      ? 'Loading…'
      : 'No data to display yet.';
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
  sub.textContent = `${batches} ${batches === 1 ? 'batch' : 'batches'}`
    + ` · last seen ${fmt.ago(detail.last_seen)}`;
  $('list-sub').textContent = sessionListSummary();

  const badges = $('detail-badges');
  badges.replaceChildren();
  addBadge(badges, detail.proto ? detail.proto.toUpperCase() : 'Unknown protocol');
  addBadge(badges, detail.header ? 'Test header' : 'No test header');
  addBadge(
    badges,
    detail.approx ? 'Approximate' : 'Exact',
    detail.approx ? 'warn' : 'good',
  );
  if (detail.instance) addBadge(badges, `Instance ${detail.instance}`);

  const metrics = $('detail-metrics');
  metrics.replaceChildren();
  metric(metrics, 'Packets', fmt.int(detail.packets));
  metric(metrics, 'Bytes', fmt.bytes(detail.bytes));
  metric(metrics, 'Unique seq', fmt.int(detail.unique));
  metric(metrics, 'Duplicates', fmt.int(detail.duplicates));
  metric(metrics, 'Out of order', fmt.int(detail.out_of_order));
  metric(metrics, 'Lost', fmt.int(detail.lost), `expected ${fmt.int(detail.expected)}`);
  metric(metrics, 'Loss rate', fmt.pct(detail.loss_rate));
  metric(metrics, 'Packets/sec', fmt.int(detail.pps));
  metric(metrics, 'Bandwidth', fmt.mbps(detail.bytes_per_second));
  if (detail.latency_ms) {
    metric(metrics, 'Latency min/avg/max',
      `${fmt.ms(detail.latency_ms.min_ms)} / ${fmt.ms(detail.latency_ms.avg_ms)} / ${fmt.ms(detail.latency_ms.max_ms)}`);
    metric(metrics, 'Jitter', fmt.ms(detail.jitter_ms));
  } else {
    metric(metrics, 'Latency', '–', 'requires test header and clock sync');
    metric(metrics, 'Jitter', '–');
  }
  metric(metrics, 'Avg packets/sec', fmt.int(detail.avg_pps));
  metric(metrics, 'Avg bandwidth', fmt.mbps(detail.avg_bytes_per_second));
  metric(metrics, 'Batches', fmt.int(detail.batches));

  const meta = $('detail-meta');
  meta.replaceChildren();
  const rows = [
    ['Seq range', detail.seq_min === null || detail.seq_max === null
      ? '–' : `${fmt.int(detail.seq_min)} – ${fmt.int(detail.seq_max)}`],
    ['Listening ports', (detail.ports && detail.ports.length) ? detail.ports.join(', ') : '–'],
    ['Last batch', detail.last_batch === null ? '–' : fmt.int(detail.last_batch)],
    ['Peers', (detail.peers && detail.peers.length) ? detail.peers.join('  ') : '–'],
    ['Created', detail.created_at ? new Date(detail.created_at * 1000).toLocaleString('en-US') : '–'],
    ['Uptime', detail.elapsed ? `${detail.elapsed.toFixed(1)}s` : '–'],
  ];
  for (const [label, value] of rows) {
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.textContent = value;
    meta.append(dt, dd);
  }

  const points = state.history.get(detail.session) || [];
  $('chart-legend').textContent = `Last ${points.length} samples`;
  drawSpark(points);
}

/* ---------- sparkline ---------- */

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
    ctx.font = '12px -apple-system, "Segoe UI", sans-serif';
    ctx.fillText('Waiting…', padding.left, padding.top + height / 2);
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

/* ---------- actions ---------- */

async function resetSession() {
  if (!state.selected) return;
  if (!window.confirm(
    `Reset stats for "${state.selected}"? Data will be cleared, but the session will remain.`,
  )) return;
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
  if (!window.confirm(
    `Delete session "${state.selected}"? Its statistics cannot be recovered.`,
  )) return;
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

/* ---------- auto refresh ---------- */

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

/* ---------- event wiring and init ---------- */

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
    showError('Invalid receiver endpoint. Enter a URL such as https://xxxx.azurecontainerapps.io.');
    return;
  }
  if (!key && base !== window.location.origin) {
    showError('Enter an access key, or use direct mode.');
    return;
  }

  saveConnection(base, key, remember);
  $('connect-panel').hidden = true;
  showError('');
  state.selected = null;
  state.detail = null;
  state.history.clear();
  setStatus('idle', 'Connecting…');

  // Use the anonymous /api/health first to tell endpoint/host problems apart from key problems.
  api('/api/health')
    .then(() => refresh())
    .catch((error) => {
      setStatus('error', 'Connection failed');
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
    // Page served by the receiver container: same origin, no key needed.
    state.base = window.location.origin;
    state.key = '';
    $('connect-panel').hidden = true;
    $('input-endpoint').value = state.base;
    setStatus('idle', 'Connecting…');
    refresh();
  } else {
    $('connect-panel').hidden = false;
    setStatus('idle', 'Disconnected');
  }
  restartTimer();
}

init();
