/* cdp-fleet-manager · operator console (vanilla JS, no dependencies)
   Structure: constants → state → utilities → API layer → renderers →
   actions → dialogs/toast → boot. */
'use strict';

/* ---------- constants ---------- */

const TOKEN_KEY = 'cdp_fleet_token';
const REFRESH_MS = 3000;
const STALE_PROBE_S = 60;
const ALERTS_LIMIT = 50;

const STATE_META = {
  running:  { label: '运行中', cls: 'st-running' },
  starting: { label: '启动中', cls: 'st-starting' },
  stopping: { label: '停止中', cls: 'st-stopping' },
  stopped:  { label: '已停止', cls: '' },
  error:    { label: '异常',   cls: 'st-error' },
};

const LOGIN_META = {
  logged_in:     { label: '已登录',   cls: 'lg-ok' },
  expired:       { label: '已过期',   cls: 'lg-err' },
  wrong_account: { label: '账号不符', cls: 'lg-err' },
  unknown:       { label: '未知',     cls: 'lg-warn' },
  offline:       { label: '离线',     cls: 'lg-off' },
};

const MODE_META = { persistent: '常驻', ondemand: '按需' };

const STOPPED_BY_META = { user: '手动停止', idle: '闲置停止', guard: '内存守护', system: '系统', crash: '崩溃' };

const ALERT_KIND_META = {
  login_expired:       '登录过期',
  login_unknown:       '登录未知',
  wrong_account:       '账号不符',
  login_recovered:     '登录恢复',
  crash_loop:          '崩溃循环',
  start_failed:        '启动失败',
  port_conflict:       '端口冲突',
  memory_guard_stop:   '内存守护停止',
  memory_guard_resume: '内存守护恢复',
};

const LEVEL_META = {
  info:     { label: '信息', cls: 'lv-info' },
  warning:  { label: '警告', cls: 'lv-warning' },
  critical: { label: '严重', cls: 'lv-critical' },
};

const ACTION_LABEL = { start: '启动', stop: '停止', restart: '重启', probe: '巡检' };
const ACTION_BUSY = { start: '启动中…', stop: '停止中…', restart: '重启中…', probe: '巡检中…' };
const BULK_BUSY = { 'start-all': '全部启动中…', 'stop-all': '全部停止中…' };

const ICONS = {
  caret: '<svg class="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"/></svg>',
  copy:  '<svg class="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5.2" y="5.2" width="8.2" height="8.2" rx="1.2"/><path d="M10.8 5.2V4a1.2 1.2 0 0 0-1.2-1.2H4A1.2 1.2 0 0 0 2.8 4v5.6A1.2 1.2 0 0 0 4 10.8h1.2"/></svg>',
  check: '<svg class="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8.6l3.4 3.4L13 4.6"/></svg>',
  cross: '<svg class="ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>',
};

/* ---------- state ---------- */

const state = {
  instances: [],
  sys: null,
  alerts: [],
  skew: 0,                 // local_clock - server_clock, seconds
  auto: true,
  timer: null,
  busy: new Map(),         // store -> action (per-row pending action)
  busyAll: null,           // 'start-all' | 'stop-all' | null
  expanded: new Set(),     // stores whose detail row is open
  connError: null,
  lastOkAt: null,
  memMax: 0,               // largest instance memory_mb, for the relative bar
};

let loading = false;
let pendingRender = false;
let confirmSettle = null;
let tokenDialogOpen = false;

const $ = (sel) => document.querySelector(sel);
const fleetBody = $('#fleet-body');
const fleetTable = $('#fleet-table');

/* ---------- utilities ---------- */

function esc(v) {
  return String(v).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

function isNum(v) { return typeof v === 'number' && Number.isFinite(v); }

function fmtNum(v, digits = 1) { return isNum(v) ? v.toFixed(digits) : '–'; }
function fmtInt(v) { return isNum(v) ? String(Math.round(v)) : '–'; }
function fmtGb(mb) { return isNum(mb) ? `${(mb / 1024).toFixed(1)} GB` : '–'; }

function nowSkewed() { return Date.now() / 1000 - state.skew; }

function fmtTime(ts) {
  if (!isNum(ts)) return '–';
  return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false });
}

function fmtFull(ts) {
  if (!isNum(ts)) return '–';
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtRel(ts) {
  if (!isNum(ts)) return '–';
  const d = Math.max(0, nowSkewed() - ts);
  if (d < 5) return '刚刚';
  if (d < 60) return `${Math.floor(d)} 秒前`;
  if (d < 3600) return `${Math.floor(d / 60)} 分钟前`;
  if (d < 86400) return `${Math.floor(d / 3600)} 小时前`;
  return `${Math.floor(d / 86400)} 天前`;
}

function fmtUptime(sec) {
  if (!isNum(sec) || sec < 0) return '–';
  const s = Math.floor(sec);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

function liveUptime(inst) {
  if (isNum(inst.started_at) && (inst.state === 'running' || inst.state === 'starting')) {
    return Math.max(0, nowSkewed() - inst.started_at);
  }
  return inst.uptime_s;
}

function getToken() {
  try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
}

function saveToken(t) {
  try { localStorage.setItem(TOKEN_KEY, t); } catch (e) { /* 私有模式等场景下静默失败 */ }
}

function escAttr(v) { return esc(v); }

/* ---------- API layer ---------- */

async function api(path, { method = 'GET' } = {}) {
  const headers = {};
  const token = getToken();
  if (token) headers['X-Api-Token'] = token;
  let res;
  try {
    res = await fetch(path, { method, headers, cache: 'no-store' });
  } catch (e) {
    const err = new Error('无法连接服务');
    err.kind = 'network';
    throw err;
  }
  if (res.status === 401) {
    const err = new Error('需要访问令牌');
    err.kind = 'auth';
    throw err;
  }
  let body = null;
  try { body = await res.json(); } catch (e) { /* 空响应体 */ }
  if (!res.ok) {
    const err = new Error(body && body.detail ? String(body.detail) : `请求失败（HTTP ${res.status}）`);
    err.kind = 'http';
    err.status = res.status;
    throw err;
  }
  return body;
}

function applyInstances(data) {
  state.instances = Array.isArray(data && data.instances) ? data.instances : [];
  if (data && isNum(data.server_time)) state.skew = Date.now() / 1000 - data.server_time;
  state.sys = (data && data.system) || null;
  recomputeMemMax();
}

function applyAlerts(data) {
  state.alerts = Array.isArray(data && data.alerts) ? data.alerts : [];
}

function applyInstance(inst) {
  if (!inst || inst.store == null) return;
  const key = String(inst.store);
  const i = state.instances.findIndex((it) => String(it.store) === key);
  if (i >= 0) state.instances[i] = inst; else state.instances.push(inst);
  recomputeMemMax();
}

function recomputeMemMax() {
  state.memMax = 0;
  for (const it of state.instances) {
    if (isNum(it.memory_mb) && it.memory_mb > state.memMax) state.memMax = it.memory_mb;
  }
}

async function refresh() {
  if (loading) return;
  loading = true;
  setRefreshing(true);
  const [rInst, rAlerts] = await Promise.allSettled([
    api('/api/instances'),
    api(`/api/alerts?limit=${ALERTS_LIMIT}`),
  ]);
  let netFail = false;
  for (const r of [rInst, rAlerts]) {
    if (r.status === 'fulfilled') continue;
    const err = r.reason;
    if (err && err.kind === 'network') netFail = true;
    else if (err && err.kind === 'auth') openTokenDialog();
    else if (err && err.kind === 'http') toast(err.message, 'error');
  }
  if (rInst.status === 'fulfilled') applyInstances(rInst.value);
  if (rAlerts.status === 'fulfilled') applyAlerts(rAlerts.value);
  state.connError = netFail ? '无法连接服务' : null;
  if (!netFail) state.lastOkAt = Date.now() / 1000;
  loading = false;
  setRefreshing(false);
  scheduleRender();
}

/* ---------- renderers ---------- */

function scheduleRender() {
  if (dialogOpen() || tableHasFocus()) { pendingRender = true; return; }
  pendingRender = false;
  renderAll();
}

function dialogOpen() { return !!document.querySelector('dialog[open]'); }

function tableHasFocus() {
  return !!(document.activeElement && fleetBody.contains(document.activeElement));
}

function renderAll() {
  renderStats();
  renderSystem();
  renderTable();
  renderAlerts();
  renderConn();
}

function renderStats() {
  const running = state.instances.filter((it) => it.state === 'running').length;
  $('#stat-running').textContent = String(running);
  $('#stat-total').textContent = String(state.instances.length);
  const n = state.alerts.length;
  $('#stat-alerts').textContent = n >= ALERTS_LIMIT ? `${ALERTS_LIMIT}+` : String(n);
  const wrap = $('#stat-alerts-wrap');
  const hasCrit = state.alerts.some((a) => a.level === 'critical');
  const hasWarn = state.alerts.some((a) => a.level === 'warning');
  wrap.classList.toggle('alert-crit', hasCrit);
  wrap.classList.toggle('alert-hot', !hasCrit && hasWarn);
}

function renderSystem() {
  const card = $('#syscard');
  const s = state.sys;
  if (!s) {
    $('#sys-text').textContent = '正在获取系统内存数据…';
    return;
  }
  const pct = Math.min(100, Math.max(0, isNum(s.mem_usage_pct) ? s.mem_usage_pct : 0));
  const resume = Math.min(100, Math.max(0, isNum(s.resume_pct) ? s.resume_pct : 70));
  const threshold = Math.min(100, Math.max(0, isNum(s.threshold_pct) ? s.threshold_pct : 80));

  $('#sys-fill').style.width = `${pct}%`;
  $('#sys-mark-resume').style.left = `${resume}%`;
  $('#sys-mark-threshold').style.left = `${threshold}%`;
  $('#sys-mark-resume-label').textContent = `恢复 ${resume}%`;
  $('#sys-mark-threshold-label').textContent = `停止 ${threshold}%`;

  card.classList.toggle('sys-crit', pct >= threshold);
  card.classList.toggle('sys-warn', pct < threshold && pct >= resume);
  $('#sys-guard').hidden = !s.guard_active;
  $('#sys-sim').hidden = !s.simulated;

  const text = $('#sys-text');
  text.textContent = '';
  const used = document.createElement('b');
  used.textContent = `已用 ${fmtGb(s.mem_used_mb)} / ${fmtGb(s.mem_total_mb)}（${fmtNum(s.mem_usage_pct, 0)}%）`;
  text.appendChild(used);
  text.appendChild(document.createTextNode(
    ` · 可用 ${fmtGb(s.mem_available_mb)} · 停止阈值 ${fmtNum(threshold, 0)}% / 恢复阈值 ${fmtNum(resume, 0)}%`
  ));
  $('#sys-time').textContent = `采样 ${fmtTime(s.checked_at)}`;
}

function renderConn() {
  const banner = $('#conn-banner');
  banner.hidden = !state.connError;
  if (state.connError) {
    $('#conn-banner-text').textContent = state.lastOkAt
      ? `${state.connError}（上次成功 ${fmtTime(state.lastOkAt)}，每 ${REFRESH_MS / 1000} 秒自动重试）`
      : `${state.connError}，每 ${REFRESH_MS / 1000} 秒自动重试`;
  }
}

function renderTable() {
  // 数据未变化时跳过重建，避免轮询打断正在进行的点击或选择。
  const sig = JSON.stringify(state.instances) + JSON.stringify([...state.expanded]) +
    JSON.stringify([...state.busy]) + String(state.busyAll);
  if (sig === renderTable.lastSig) return;
  renderTable.lastSig = sig;
  if (!state.instances.length) {
    fleetBody.innerHTML = '<tr class="placeholder-row"><td colspan="10" class="placeholder">暂无实例</td></tr>';
    return;
  }
  const html = state.instances.map((inst) => {
    const store = String(inst.store);
    let out = rowHtml(inst, store);
    if (state.expanded.has(store)) out += detailHtml(inst, store);
    return out;
  }).join('');
  fleetBody.innerHTML = html;
}

function rowHtml(inst, store) {
  const open = state.expanded.has(store);
  const busyHere = state.busy.get(store);
  const busyLabel = busyHere ? ACTION_BUSY[busyHere] : (state.busyAll ? BULK_BUSY[state.busyAll] : null);

  const sm = STATE_META[inst.state] || { label: inst.state ? String(inst.state) : '–', cls: '' };
  const login = inst.login_state || {};
  const lm = LOGIN_META[login.status] || { label: login.status ? String(login.status) : '未知', cls: 'lg-off' };
  const mode = MODE_META[inst.mode] || (inst.mode ? String(inst.mode) : '–');

  const tags = [];
  if (inst.guard_hold) tags.push('<span class="tag tag-guard">内存守护暂停</span>');
  if (inst.adopted) tags.push('<span class="tag tag-adopt">接管</span>');

  const probeTs = isNum(login.checked_at) ? login.checked_at : null;
  const stale = inst.state === 'running' && probeTs != null && (nowSkewed() - probeTs) > STALE_PROBE_S;
  const probeCell = probeTs != null
    ? `<span class="probe-abs">${fmtTime(probeTs)}</span><span class="probe-rel" data-rel="${probeTs}">${fmtRel(probeTs)}</span>`
    : '<span class="dim">–</span>';

  const upt = liveUptime(inst);
  const uptCell = isNum(inst.started_at) && (inst.state === 'running' || inst.state === 'starting')
    ? `<span data-upt-start="${inst.started_at}">${fmtUptime(upt)}</span>`
    : `<span>${fmtUptime(upt)}</span>`;

  const memPct = isNum(inst.memory_mb) && state.memMax > 0
    ? Math.max(3, Math.round((inst.memory_mb / state.memMax) * 100))
    : 0;
  const memHot = isNum(inst.memory_mb) && inst.memory_mb >= 1024;

  const shopName = login.shop_name ? esc(String(login.shop_name)) : '<span class="dim">–</span>';
  const loginErr = login.error ? ` title="${escAttr(String(login.error))}"` : '';
  const simTag = login.simulated != null ? '<span class="tag tag-sim">模拟</span>' : '';

  const portCell = inst.port != null
    ? `<button type="button" class="port-btn" data-copy-port="${escAttr(String(inst.port))}" title="点击复制端口${inst.cdp_url ? ' · ' + escAttr(String(inst.cdp_url)) : ''}">${escAttr(String(inst.port))}${ICONS.copy}</button>`
    : '<span class="dim">–</span>';

  const actionsCell = busyLabel
    ? `<span class="busy-chip"><i class="spinner" aria-hidden="true"></i>${busyLabel}</span>`
    : `<div class="act-group">`
      + ['start', 'stop', 'restart', 'probe'].map((act) =>
        `<button type="button" class="btn btn-mini${act === 'stop' ? ' act-stop' : ''}" data-act="${act}" data-store="${escAttr(store)}">${ACTION_LABEL[act]}</button>`
      ).join('')
      + `</div>`;

  const restartsHtml = isNum(inst.restarts) && inst.restarts > 0
    ? `<span class="warn-text">${fmtInt(inst.restarts)}</span>`
    : fmtInt(inst.restarts);

  return `<tr class="instance-row${open ? ' is-open' : ''}${busyHere ? ' is-busy' : ''}" data-store="${escAttr(store)}">
<td class="td-store">
  <button type="button" class="row-toggle" aria-expanded="${open}" aria-controls="detail-${escAttr(store)}" aria-label="展开店 ${escAttr(store)} 详情">${ICONS.caret}</button><span class="store-cell"><span class="store-id">${escAttr(store)}</span><span class="store-sub"><span class="chip chip-mode">${escAttr(mode)}</span>${inst.label ? `<span class="store-label" title="${escAttr(String(inst.label))}">${escAttr(String(inst.label))}</span>` : ''}</span></span>
</td>
<td class="td-state"><span class="state-line"><i class="dot ${sm.cls}" aria-hidden="true"></i>${escAttr(sm.label)}</span>${tags.length ? `<span class="state-tags">${tags.join('')}</span>` : ''}</td>
<td class="td-port mono">${portCell}</td>
<td class="td-login"><span class="login-line"><span class="chip chip-login ${lm.cls}"${loginErr}>${escAttr(lm.label)}</span><span class="shop-name" title="${escAttr(String(login.shop_name || ''))}">${shopName}</span>${simTag}</span></td>
<td class="td-tabs mono" data-label="页签">${fmtInt(inst.tabs)}</td>
<td class="td-mem" data-label="内存"><span class="mono mem-num">${fmtNum(inst.memory_mb, 1)}${isNum(inst.memory_mb) ? '<small> MB</small>' : ''}</span>${isNum(inst.memory_mb) ? `<span class="mem-bar" aria-hidden="true"><i class="${memHot ? 'hot' : ''}" style="width:${memPct}%"></i></span>` : ''}</td>
<td class="td-probe mono${stale ? ' stale' : ''}" data-label="最后探活">${probeCell}</td>
<td class="td-uptime mono" data-label="运行时长">${uptCell}</td>
<td class="td-restarts mono" data-label="重启次数">${restartsHtml}</td>
<td class="td-actions">${actionsCell}</td>
</tr>`;
}

function lockStateText(lock) {
  if (!lock || (typeof lock !== 'object')) return '未知';
  if (lock.held_by_us) return '本服务持有';
  if (lock.held_by_other) return `其他进程持有${isNum(lock.other_pid) ? `（PID ${lock.other_pid}）` : ''}`;
  return '未被持有';
}

function detailHtml(inst, store) {
  const lock = inst.lock || {};
  const login = inst.login_state || {};
  const dItem = (k, v) => `<div class="d-item"><span class="d-k">${k}</span><span class="d-v">${v}</span></div>`;

  const lastAct = isNum(inst.last_activity_at)
    ? `${fmtFull(inst.last_activity_at)} <span class="d-sub">（<span data-rel="${inst.last_activity_at}">${fmtRel(inst.last_activity_at)}</span>）</span>`
    : '–';

  const items = [
    dItem('PID', fmtInt(inst.pid)),
    dItem('进程数', fmtInt(inst.process_count)),
    dItem('RSS / PSS', isNum(inst.rss_mb) ? `${fmtNum(inst.rss_mb, 1)} / ${fmtNum(inst.pss_mb, 1)} MB` : '–'),
    dItem('实例目录', inst.profile_dir ? esc(inst.profile_dir) : '–'),
    dItem('锁文件', inst.lock_file ? esc(inst.lock_file) : '–'),
    dItem('锁状态', `${esc(lockStateText(lock))}${lock.mode ? ` <span class="d-sub">· ${esc(String(lock.mode))}</span>` : ''}${lock.detail ? ` <span class="d-sub">（${esc(String(lock.detail))}）</span>` : ''}`),
    dItem('WS 端点', inst.ws_url ? esc(inst.ws_url) : '–'),
    dItem('启动时间', fmtFull(inst.started_at)),
    dItem('最近活动', lastAct),
    dItem('最近 CDP 心跳', fmtFull(inst.last_seen_at)),
    dItem('停止原因', inst.stopped_by ? esc(STOPPED_BY_META[inst.stopped_by] || String(inst.stopped_by)) : '–'),
    dItem('重启次数', fmtInt(inst.restarts)),
    dItem('窗口', inst.headless ? '无头（headless）' : '有头窗口'),
    dItem('期望店铺', login.expected_shop_name ? esc(String(login.expected_shop_name)) : '–'),
    dItem('探活页面', login.url ? esc(login.url) : '–'),
  ];

  const errActive = inst.state === 'error';
  const errBlock = `<div class="d-error"><span class="d-k">最近错误</span><pre class="err-block${errActive ? ' err-active' : ''}">${inst.last_error ? esc(String(inst.last_error)) : '无'}</pre></div>`;

  return `<tr class="detail-row" id="detail-${escAttr(store)}"><td colspan="10"><div class="detail-grid">${items.join('')}</div>${errBlock}</td></tr>`;
}

function renderAlerts() {
  const list = $('#alert-list');
  const empty = $('#alert-empty');
  const sig = JSON.stringify(state.alerts);
  if (sig === renderAlerts.lastSig) return;
  renderAlerts.lastSig = sig;
  if (!state.alerts.length) {
    list.innerHTML = '';
    empty.hidden = false;
    return;
  }
  empty.hidden = true;
  list.innerHTML = state.alerts.map((a) => {
    const lv = LEVEL_META[a.level] || { label: a.level ? String(a.level) : '信息', cls: 'lv-info' };
    const kindLabel = ALERT_KIND_META[a.kind] || (a.kind ? String(a.kind) : '');
    const deliveries = Array.isArray(a.deliveries) ? a.deliveries : [];
    const dlvTitle = deliveries.length
      ? deliveries.map((d) => `${d && d.channel ? d.channel : '?'}：${d && d.ok ? '成功' : '失败'}${d && d.detail ? `（${d.detail}）` : ''}`).join('；')
      : '无投递记录';
    let dlvIcon;
    if (deliveries.length) dlvIcon = a.delivered ? ICONS.check : ICONS.cross;
    else dlvIcon = ICONS.cross;
    const dlvCls = deliveries.length ? (a.delivered ? 'ok' : 'fail') : 'none';

    const storeChip = a.store != null && a.store !== '' ? `<span class="al-store mono">店 ${escAttr(String(a.store))}</span>` : '';
    const simTag = a.simulated ? '<span class="tag tag-sim">模拟</span>' : '';
    const text = `${kindLabel ? `<span class="dim">[${escAttr(kindLabel)}]</span> ` : ''}${esc(String(a.text == null ? '' : a.text))}`;

    return `<li class="alert-item lv-${escAttr((a.level || 'info').toLowerCase())}">
<span class="al-time mono" title="${escAttr(fmtFull(a.created_at))}">${fmtTime(a.created_at)}</span>
<span class="chip lv-chip ${lv.cls}">${escAttr(lv.label)}</span>
${storeChip}
<span class="al-text">${text}</span>
${simTag}
<span class="al-dlv ${dlvCls}" title="${escAttr(dlvTitle)}">${dlvIcon}</span>
</li>`;
  }).join('');
}

/* ---------- per-second tick ---------- */

function tick() {
  document.querySelectorAll('[data-rel]').forEach((el) => {
    const ts = parseFloat(el.dataset.rel);
    if (Number.isFinite(ts)) el.textContent = fmtRel(ts);
  });
  document.querySelectorAll('[data-upt-start]').forEach((el) => {
    const ts = parseFloat(el.dataset.uptStart);
    if (Number.isFinite(ts)) el.textContent = fmtUptime(Math.max(0, nowSkewed() - ts));
  });
}

/* ---------- actions ---------- */

/* 契约中 ok:false 表示“实例最终没有处于运行状态”。对 start/restart 这是失败；
   对 stop 这是预期结果；对 probe（仅检查登录状态）不视为失败。 */
function actionDisappointed(action, inst) {
  const st = inst && inst.state;
  const up = st === 'running' || st === 'starting';
  if (action === 'stop') return up;
  if (action === 'probe') return false;
  return !up;
}

async function runAction(store, action) {
  if (state.busy.has(store) || state.busyAll) return;
  state.busy.set(store, action);
  renderTable();
  try {
    const res = await api(`/api/instances/${encodeURIComponent(store)}/${action}`, { method: 'POST' });
    if (res && Array.isArray(res.instances)) {
      res.instances.forEach(applyInstance);
    } else if (res && res.instance) {
      applyInstance(res.instance);
    }
    if (res && res.ok === false && actionDisappointed(action, res.instance)) {
      const inst = res.instance || {};
      toast(`店 ${store} ${ACTION_LABEL[action] || action}未成功${inst.last_error ? `：${inst.last_error}` : ''}`, 'warn');
    } else {
      toast(`店 ${store} ${ACTION_LABEL[action] || action}完成`, 'ok');
    }
  } catch (err) {
    if (err && err.kind === 'auth') openTokenDialog();
    else toast(err && err.message ? err.message : '操作失败', 'error');
  } finally {
    state.busy.delete(store);
    renderTable();
    refresh();
  }
}

async function runBulk(kind) {
  if (state.busyAll || state.busy.size) return;
  state.busyAll = kind;
  renderTable();
  setBulkButtons();
  try {
    const res = await api(`/api/instances/${kind}`, { method: 'POST' });
    if (res && Array.isArray(res.instances)) res.instances.forEach(applyInstance);
    toast(kind === 'start-all' ? '全部启动已执行' : '全部停止已执行', 'ok');
  } catch (err) {
    if (err && err.kind === 'auth') openTokenDialog();
    else toast(err && err.message ? err.message : '操作失败', 'error');
  } finally {
    state.busyAll = null;
    setBulkButtons();
    renderTable();
    refresh();
  }
}

function setBulkButtons() {
  const off = !!state.busyAll;
  $('#btn-start-all').disabled = off;
  $('#btn-stop-all').disabled = off;
}

async function handleAction(store, action) {
  if (state.busy.has(store) || state.busyAll) return;
  if (action === 'stop' || action === 'restart') {
    const detail = action === 'stop'
      ? '停止期间该店铺依赖此浏览器的任务会中断。'
      : '重启会短暂断开该店铺的页面会话。';
    const ok = await askConfirm(`确认${ACTION_LABEL[action]}店 ${store} 的 Chrome 实例？${detail}`, {
      okText: `确认${ACTION_LABEL[action]}`,
      danger: action === 'stop',
    });
    if (!ok) return;
  }
  runAction(store, action);
}

function toggleExpand(store) {
  if (state.expanded.has(store)) state.expanded.delete(store);
  else state.expanded.add(store);
  renderTable();
}

/* ---------- clipboard ---------- */

async function copyPort(btn) {
  const port = btn.dataset.copyPort || '';
  if (!port) return;
  let ok = false;
  try {
    await navigator.clipboard.writeText(port);
    ok = true;
  } catch (e) {
    try {
      const ta = document.createElement('textarea');
      ta.value = port;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand('copy');
      ta.remove();
    } catch (e2) { ok = false; }
  }
  toast(ok ? `已复制端口 ${port}` : '复制失败，请手动复制', ok ? 'ok' : 'error');
}

/* ---------- dialogs ---------- */

function settleConfirm(value) {
  const settle = confirmSettle;
  confirmSettle = null;
  if (settle) settle(value);
  if (pendingRender && !tableHasFocus() && !dialogOpen()) { pendingRender = false; renderAll(); }
}

function askConfirm(text, { okText = '确认', danger = false } = {}) {
  return new Promise((resolve) => {
    confirmSettle = resolve;
    $('#confirm-text').textContent = text;
    $('#confirm-ok').textContent = okText;
    $('#confirm-ok').classList.toggle('btn-danger', danger);
    $('#confirm-dialog').showModal();
    $('#confirm-ok').focus();
  });
}

function openTokenDialog() {
  const dlg = $('#token-dialog');
  if (dlg.open || tokenDialogOpen) return;
  tokenDialogOpen = true;
  $('#token-input').value = getToken();
  dlg.showModal();
  $('#token-input').focus();
}

/* ---------- toast ---------- */

function toast(msg, kind = 'info') {
  const region = $('#toast-region');
  while (region.children.length >= 4) region.firstElementChild.remove();
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = msg;
  region.appendChild(el);
  requestAnimationFrame(() => el.classList.add('show'));
  window.setTimeout(() => {
    el.classList.remove('show');
    window.setTimeout(() => el.remove(), 220);
  }, 4200);
}

/* ---------- auto refresh ---------- */

function startTimer() {
  if (state.timer) return;
  state.timer = window.setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
}

function stopTimer() {
  if (state.timer) { window.clearInterval(state.timer); state.timer = null; }
}

function setAuto(on) {
  state.auto = !!on;
  $('#auto-toggle').checked = state.auto;
  if (state.auto) startTimer(); else stopTimer();
}

function setRefreshing(on) {
  $('#btn-refresh').classList.toggle('loading', on);
}

/* ---------- boot ---------- */

function consumeUrlToken() {
  const url = new URL(location.href);
  const t = url.searchParams.get('token');
  if (t) {
    saveToken(t);
    url.searchParams.delete('token');
    try { history.replaceState(null, '', url.toString()); } catch (e) { /* 忽略 */ }
  }
}

function bindEvents() {
  $('#btn-refresh').addEventListener('click', () => refresh());
  $('#btn-retry').addEventListener('click', () => refresh());
  $('#auto-toggle').addEventListener('change', (e) => setAuto(e.target.checked));

  $('#btn-start-all').addEventListener('click', () => runBulk('start-all'));
  $('#btn-stop-all').addEventListener('click', async () => {
    const ok = await askConfirm('确认停止全部店铺的 Chrome 实例？所有店铺的自动化任务都会中断。', {
      okText: '确认全部停止',
      danger: true,
    });
    if (ok) runBulk('stop-all');
  });

  fleetBody.addEventListener('click', (e) => {
    const actBtn = e.target.closest('[data-act]');
    if (actBtn) { handleAction(String(actBtn.dataset.store), actBtn.dataset.act); return; }
    const copyBtn = e.target.closest('[data-copy-port]');
    if (copyBtn) { copyPort(copyBtn); return; }
    const toggleBtn = e.target.closest('.row-toggle');
    if (toggleBtn) { toggleExpand(String(toggleBtn.closest('tr').dataset.store)); return; }
    const row = e.target.closest('tr.instance-row');
    if (row && row.dataset.store != null) toggleExpand(String(row.dataset.store));
  });

  // 轮询重绘会重建行内元素；焦点在表格内时推迟，避免打断键盘操作。
  fleetBody.addEventListener('focusout', () => {
    window.setTimeout(() => {
      if (pendingRender && !tableHasFocus() && !dialogOpen()) { pendingRender = false; renderAll(); }
    }, 10);
  });

  $('#btn-clear-alerts').addEventListener('click', () => {
    state.alerts = [];
    renderAlerts();
    renderStats();
    toast('已清空本地告警显示', 'info');
  });

  // confirm dialog（按钮内直接结算，close 事件仅作 Esc 兜底）
  $('#confirm-ok').addEventListener('click', () => { settleConfirm(true); $('#confirm-dialog').close('ok'); });
  $('#confirm-cancel').addEventListener('click', () => { settleConfirm(false); $('#confirm-dialog').close(); });
  $('#confirm-dialog').addEventListener('close', () => {
    settleConfirm($('#confirm-dialog').returnValue === 'ok');
  });
  $('#confirm-dialog').addEventListener('cancel', () => settleConfirm(false));
  $('#confirm-dialog').addEventListener('click', (e) => {
    if (e.target === $('#confirm-dialog')) { settleConfirm(false); $('#confirm-dialog').close(); }
  });

  // token dialog
  $('#token-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const v = $('#token-input').value.trim();
    if (!v) { $('#token-input').focus(); return; }
    saveToken(v);
    tokenDialogOpen = false;
    $('#token-dialog').close('saved');
    toast('令牌已保存，正在刷新数据…', 'info');
    if (pendingRender && !tableHasFocus()) { pendingRender = false; renderAll(); }
    refresh();
  });
  $('#token-cancel').addEventListener('click', () => {
    tokenDialogOpen = false;
    $('#token-dialog').close();
    if (pendingRender && !tableHasFocus()) { pendingRender = false; renderAll(); }
  });
  $('#token-dialog').addEventListener('close', () => {
    tokenDialogOpen = false;
    if (pendingRender && !tableHasFocus()) { pendingRender = false; renderAll(); }
  });
  $('#token-dialog').addEventListener('click', (e) => {
    if (e.target === $('#token-dialog')) $('#token-dialog').close();
  });

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stopTimer();
    else if (state.auto) { refresh(); startTimer(); }
  });
}

function init() {
  consumeUrlToken();
  $('#api-base').textContent = location.origin || location.href;
  bindEvents();
  setAuto(true);
  refresh();
  window.setInterval(tick, 1000);
}

init();
