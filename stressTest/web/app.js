// InoHub Stress Test UI — vanilla JS + Chart.js.

const $ = (id) => document.getElementById(id);
const wsStatus = $('ws-status');
const banner = $('mode-banner');
const rowsEl = $('log-rows');
const logEl = $('log');
const countEl = $('count');
const filterEl = $('filter');
const statsEl = $('stats');

let entries = [];          // newest-first mirror of the on-screen rows
const CAP = 100;           // rows kept on screen; full history via Download log
let filterText = '';
let lastStatus = null;

const ROLES = ['uplink', 'aux', 'downlink'];
const rowEls = {};
ROLES.forEach((r) => {
  const row = document.querySelector(`.port-row[data-role="${r}"]`);
  rowEls[r] = { row, sel: row.querySelector('select'), btn: row.querySelector('.toggle'), dot: row.querySelector('.dot') };
});

// ----- log table --------------------------------------------------------

filterEl.addEventListener('input', () => { filterText = filterEl.value.trim().toLowerCase(); rerender(); });
$('clear-log').addEventListener('click', () => { entries = []; rerender(); });

function copyLogEntry(e) {
  const dir = (e.level === 'warn') ? 'WARN' : e.dir;
  let line = `${fmtTime(e.ts)} ${e.port} ${dir}`;
  if (e.guid) line += ` ${e.guid}`;
  line += ` | ${e.summary}`;
  if (e.raw) line += ` | ${e.raw}`;
  copyText(line);
}
// Delegated: one listener on the tbody handles every row's copy button.
rowsEl.addEventListener('click', (ev) => {
  const btn = ev.target.closest('button.logcopy');
  if (!btn) return;
  const id = Number(btn.dataset.id);
  const e = entries.find((x) => x.id === id);
  if (e) copyLogEntry(e);
});

function matchesFilter(e, f) {
  return ((e.port && e.port.toLowerCase().includes(f)) || (e.guid && e.guid.toLowerCase().includes(f)) ||
          (e.summary && e.summary.toLowerCase().includes(f)) || (e.raw && e.raw.toLowerCase().includes(f)));
}
function shortGuid(g) { if (!g) return ''; if (g === '*') return '*';
  return g.length > 8 ? g.slice(0, 4) + '…' + g.slice(-4) : g; }
function fmtTime(ts) { const d = new Date(ts * 1000); const p = (n, l = 2) => String(n).padStart(l, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`; }
function escapeHtml(s) { return String(s).replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
function renderRow(e) {
  const level = e.level || 'info';
  const dirLabel = level === 'warn' ? 'WARN' : e.dir;
  return `<tr class="${e.dir} level-${level}">` +
    `<td><button class="logcopy" data-id="${e.id}" title="Copy this log line">⧉</button></td>` +
    `<td>${e.id}</td><td>${fmtTime(e.ts)}</td>
    <td>${escapeHtml(e.port)}</td><td class="dir">${dirLabel}</td>
    <td class="guid" title="${escapeHtml(e.guid)}">${escapeHtml(shortGuid(e.guid))}</td>
    <td class="summary">${escapeHtml(e.summary)}</td>
    <td class="raw" title="${escapeHtml(e.raw)}">${escapeHtml(e.raw)}</td></tr>`;
}
function rerender() {
  // entries are newest-first; render in order so newest sits at the top.
  const out = [];
  for (const e of entries) { if (filterText && !matchesFilter(e, filterText)) continue; out.push(renderRow(e)); }
  rowsEl.innerHTML = out.join('');
  countEl.textContent = `${entries.length} shown`;
}
function prependEntry(e) {
  entries.unshift(e);
  if (entries.length > CAP) entries.pop();
  if (filterText && !matchesFilter(e, filterText)) { countEl.textContent = `${entries.length} shown`; return; }
  // Newest on top. Preserve reading position if the user has scrolled down.
  const atTop = logEl.scrollTop <= 2;
  rowsEl.insertAdjacentHTML('afterbegin', renderRow(e));
  if (!atTop && rowsEl.firstChild) logEl.scrollTop += rowsEl.firstChild.offsetHeight;
  while (rowsEl.children.length > CAP) rowsEl.removeChild(rowsEl.lastChild);
  countEl.textContent = `${entries.length} shown`;
}
function connectLog() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/log`);
  ws.onopen = () => { wsStatus.textContent = 'live'; };
  ws.onclose = () => { wsStatus.textContent = 'disconnected — retrying'; setTimeout(connectLog, 2000); };
  ws.onerror = () => ws.close();
  ws.onmessage = (ev) => { const msg = JSON.parse(ev.data);
    if (msg.type === 'snapshot') { entries = (msg.entries || []).slice(-CAP).reverse(); rerender(); }
    else if (msg.type === 'entry') { prependEntry(msg.entry); } };
}

// ----- stats + memory chart ---------------------------------------------

const STAT_FIELDS = [
  ['req_per_sec', 'req/s'], ['requests_sent', 'requests'], ['responses_ok', 'responses'],
  ['routing_ok', 'routed ok'], ['routing_mismatch', 'misrouted'], ['routing_unrouted', 'unrouted'],
  ['routing_pass_rate', 'pass-rate %'], ['bad_crc', 'bad CRC'],
  ['passthru_sent', '0x15 sent'], ['passthru_ok', '0x15 intact'],
  ['passthru_corrupt', '0x15 corrupt'], ['passthru_lost', '0x15 lost'],
  ['oom_count', 'OOM crashes'], ['panic_count', 'panics'],
  ['free_last', 'RAM free'], ['free_min', 'RAM min'], ['elapsed_s', 'elapsed s'],
];
function utilCls(pct) { return pct > 90 ? 'u-bad' : pct > 70 ? 'u-warn' : 'u-ok'; }

function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
  } else { fallbackCopy(text); }
}
let lastCrashStatus = null;
function copyCrash() {
  if (lastCrashStatus) copyText(JSON.stringify(lastCrashStatus, null, 2));
}
function fallbackCopy(text) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); } catch (e) { /* ignore */ }
  document.body.removeChild(ta);
}

function renderStats(s) {
  if (!s) return;
  let html = STAT_FIELDS.map(([k, label]) => {
    let cls = '';
    if (k === 'routing_mismatch' || k === 'bad_crc') cls = s[k] > 0 ? 'bad' : 'ok';
    if (k === 'routing_unrouted') cls = s[k] > 0 ? 'warn' : 'ok';
    if (k === 'routing_pass_rate') cls = s[k] >= 100 ? 'ok' : 'bad';
    if (k === 'routing_ok' || k === 'passthru_ok') cls = 'ok';
    if (k === 'passthru_corrupt') cls = s[k] > 0 ? 'bad' : 'ok';
    if (k === 'passthru_lost') cls = s[k] > 0 ? 'warn' : 'ok';
    if (k === 'oom_count' || k === 'panic_count') cls = s[k] > 0 ? 'bad' : 'ok';
    return `<div class="k">${label}</div><div class="v ${cls}">${s[k]}</div>`;
  }).join('');
  // Last-crash detail + clipboard copy (when the hub has reported a crash).
  if (s.crash_last && Object.keys(s.crash_last).length) {
    lastCrashStatus = s.crash_last;
    const last = s.crash_last.last || {};
    const desc = [last.type, last.reason].filter(Boolean).join(' ') || 'crash';
    html += `<div class="k">last crash</div><div class="v bad">${escapeHtml(desc)} ` +
            `<button class="mini" onclick="copyCrash()">copy</button></div>`;
  }
  // Detailed RAM from ram.debug (shown once telemetry arrives).
  if (s.ram_int_free > 0) {
    for (const [k, label] of [['ram_int_max', 'int max-block'],
                              ['ram_ext_free', 'psram free'], ['ram_ext_max', 'psram max-block']]) {
      html += `<div class="k">${label}</div><div class="v">${s[k]}</div>`;
    }
  }
  // Per-port utilization (% of baud used, running average).
  const pu = s.port_util || {};
  for (const role of ROLES) {
    if (!pu[role]) continue;
    const tx = pu[role].tx, rx = pu[role].rx;
    html += `<div class="k">${role} port</div>` +
      `<div class="v"><span class="${utilCls(tx)}">${tx}%</span> tx · ` +
      `<span class="${utilCls(rx)}">${rx}%</span> rx</div>`;
  }
  statsEl.innerHTML = html;
}

let chart;
function initChart() {
  const ctx = $('mem-chart').getContext('2d');
  chart = new Chart(ctx, {
    type: 'line',
    data: { datasets: [{ label: 'internal free RAM', data: [], borderColor: '#5aa0ff',
      backgroundColor: 'rgba(90,160,255,.15)', borderWidth: 1.5, pointRadius: 2, tension: .2, fill: true }] },
    options: { animation: false, responsive: true, maintainAspectRatio: false, parsing: false,
      scales: { x: { type: 'linear', ticks: { color: '#999', maxTicksLimit: 6, callback: (v) => fmtClock(v) }, grid: { color: '#333' } },
                y: { ticks: { color: '#999' }, grid: { color: '#333' }, beginAtZero: false } },
      plugins: { legend: { display: false }, tooltip: { callbacks: { title: (it) => it.length ? fmtClock(it[0].parsed.x) : '' } } } },
  });
}
function fmtClock(secs) { const d = new Date(secs * 1000); const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; }
function addMemPoint(ts, free) { if (!chart) return;
  chart.data.datasets[0].data.push({ x: ts, y: free });
  if (chart.data.datasets[0].data.length > 1800) chart.data.datasets[0].data.shift();
  chart.update('none'); }
function setMemSeries(points) { if (!chart) return;
  chart.data.datasets[0].data = points.map((p) => ({ x: p.ts, y: p.free })); chart.update('none'); }

function connectTelemetry() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/telemetry`);
  ws.onclose = () => setTimeout(connectTelemetry, 2000);
  ws.onerror = () => ws.close();
  ws.onmessage = (ev) => { const msg = JSON.parse(ev.data);
    if (msg.type === 'snapshot') { renderStats(msg.stats); setMemSeries(msg.mem || []); }
    else if (msg.type === 'stats') { renderStats(msg.stats); if (lastStatus && lastStatus.stress) renderMode(lastStatus, msg.stats); }
    else if (msg.type === 'mem') { addMemPoint(msg.ts, msg.free); } };
}

// ----- mode banner: states exactly what is running ----------------------

function renderMode(st, stats) {
  const open = ROLES.filter((r) => st.ports[r]);
  if (st.stress) {
    const rps = (stats || st.stats || {}).req_per_sec ?? 0;
    banner.className = 'mode-stress';
    banner.textContent = `STRESS TEST — running · ${rps} req/s · ${open.join('+') || 'no ports'}`;
  } else if (st.ports.aux || st.ports.downlink) {
    const dev = (st.ports.aux ? st.device_counts.aux : 0) + (st.ports.downlink ? st.device_counts.downlink : 0);
    banner.className = 'mode-racks';
    banner.textContent = `VIRTUAL RACKS — ${open.join('+')} open · ${dev} devices simulating (no stress traffic)`;
  } else if (st.ports.uplink) {
    banner.className = 'mode-racks';
    banner.textContent = 'CONNECTED — uplink master open · start the stress test to drive traffic';
  } else {
    banner.className = 'mode-idle';
    banner.textContent = 'IDLE — no ports open';
  }
}

// ----- port lifecycle + controls ----------------------------------------

// Command-kind checkboxes (built once from /api/status available_kinds).
// Each kind is tagged binary vs JSON so the binary packets are easy to spot.
const KIND_META = {
  'inventory':     { tag: 'bin',  op: '0xE1 INVREQ' },
  'passthrough':   { tag: 'bin',  op: '0x15 pass-through (aux/downlink→uplink)' },
  'read-status':   { tag: 'bin',  op: '0x81 ReadStationStatus' },
  'write-status':  { tag: 'bin',  op: '0x82 WriteStationStatusR2' },
  'ver':           { tag: 'json', op: 'record:ver' },
  'record-save':   { tag: 'json', op: 'save' },
  'record-load':   { tag: 'json', op: 'load' },
  'record-delete': { tag: 'json', op: 'delete' },
};
const isBin = (k) => (KIND_META[k] || {}).tag === 'bin';
let kindsBuilt = false;
function buildKinds(st) {
  if (kindsBuilt || !st.available_kinds) return;
  const active = new Set(st.kinds || st.available_kinds);
  // Binary commands first, then JSON.
  const ordered = st.available_kinds.slice().sort((a, b) => (isBin(b) - isBin(a)));
  $('kinds').innerHTML = ordered.map((k) => {
    const m = KIND_META[k] || { tag: '?', op: '' };
    return `<label title="${m.tag} · ${m.op}"><input type="checkbox" class="kind" value="${k}"` +
      `${active.has(k) ? ' checked' : ''}> <span class="ktag k-${m.tag}">${m.tag}</span> ${k}</label>`;
  }).join('');
  $('kinds').querySelectorAll('.kind').forEach((cb) => cb.addEventListener('change', onKindsChange));
  kindsBuilt = true;
}
function selectedKinds() {
  return Array.from(document.querySelectorAll('.kind:checked')).map((cb) => cb.value);
}
function onKindsChange() {
  if (!(lastStatus && lastStatus.stress)) return;  // live-apply only during a run
  const kinds = selectedKinds();
  if (!kinds.length) return;  // ignore "all unchecked" while running
  fetch('/api/stress/kinds', { method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ kinds }) });
}

function applyStatus(st) {
  lastStatus = st;
  buildKinds(st);
  const anyOpen = ROLES.some((r) => st.ports[r]);
  // Lock connection params while anything is open.
  ['baud', 'aux_devices', 'downlink_devices'].forEach((id) => { $(id).disabled = anyOpen; });
  $('lock-hint').textContent = anyOpen ? 'Close all ports to change baud / device counts.' : '';

  ROLES.forEach((r) => {
    const open = !!st.ports[r];
    const { btn, sel, dot } = rowEls[r];
    btn.textContent = open ? 'Close' : 'Open';
    btn.classList.toggle('primary', !open);
    btn.classList.toggle('danger', open);
    sel.disabled = open;
    if (!open) { dot.className = 'dot closed'; dot.textContent = 'closed'; }
    else if (r === 'uplink') { dot.className = 'dot master'; dot.textContent = 'master'; }
    else { dot.className = 'dot sim'; dot.textContent = `simulating ${st.device_counts[r]}`; }
  });

  const uplinkOpen = !!st.ports.uplink;
  $('probe-free').disabled = !uplinkOpen;
  $('probe-inv').disabled = !uplinkOpen;
  $('stress-start').disabled = !uplinkOpen || st.stress;
  $('stress-stop').disabled = !st.stress;
  // messages/second stays editable during a run (live-tunable).
  $('rate_hz').disabled = false;

  renderStats(st.stats);
  renderMode(st);
}

async function post(url, body) {
  const r = await fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) { alert(`${url} failed: ${data.detail || r.statusText}`); return null; }
  return data;
}

ROLES.forEach((r) => {
  rowEls[r].btn.addEventListener('click', async () => {
    const open = lastStatus && lastStatus.ports[r];
    if (open) {
      const st = await post('/api/port/close', { role: r });
      if (st) applyStatus(st);
    } else {
      const device = rowEls[r].sel.value;
      if (!device) { alert('Pick a serial device first.'); return; }
      const st = await post('/api/port/open', { role: r, device,
        baud: Number($('baud').value), aux_devices: Number($('aux_devices').value),
        downlink_devices: Number($('downlink_devices').value) });
      if (st) applyStatus(st);
    }
  });
});

$('probe-free').addEventListener('click', () => post('/api/probe', { action: 'free' }));
$('probe-inv').addEventListener('click', () => post('/api/probe', { action: 'inv' }));

$('stress-start').addEventListener('click', async () => {
  const kinds = selectedKinds();
  const st = await post('/api/stress/start', {
    rate_hz: Number($('rate_hz').value), kinds: kinds.length ? kinds : null });
  if (st) applyStatus(st);
});
$('stress-stop').addEventListener('click', async () => {
  const st = await post('/api/stress/stop');
  if (st) applyStatus(st);
});

// Live messages/second tuning while a run is active (debounced).
let rateTimer = null;
$('rate_hz').addEventListener('input', () => {
  if (!(lastStatus && lastStatus.stress)) return;  // only live-apply during a run
  const v = Number($('rate_hz').value);
  if (!(v > 0)) return;
  clearTimeout(rateTimer);
  rateTimer = setTimeout(() => { fetch('/api/stress/rate', { method: 'POST',
    headers: { 'content-type': 'application/json' }, body: JSON.stringify({ rate_hz: v }) }); }, 300);
});

// ----- serial discovery -------------------------------------------------

async function refreshSerial() {
  try {
    const r = await fetch('/api/serial-ports');
    const data = await r.json();
    const devs = data.devices || [];
    ROLES.forEach((role) => {
      const sel = rowEls[role].sel;
      const prev = sel.value;
      sel.innerHTML = '<option value="">— select port —</option>' + devs.map((d) =>
        `<option value="${escapeHtml(d.device)}" title="${escapeHtml(d.description || '')}">${escapeHtml(d.device)}</option>`).join('');
      if (prev) sel.value = prev;
    });
    $('serial-hint').textContent = devs.length
      ? `${devs.length} device(s). Pick the cable wired to each InoHub UART.`
      : 'No serial devices detected. Connect the three USB-serial adapters to the InoHub UARTs.';
  } catch (e) { $('serial-hint').textContent = `Serial scan failed: ${e}`; }
}
$('rescan').addEventListener('click', refreshSerial);

async function refreshStatus() {
  try { const r = await fetch('/api/status'); applyStatus(await r.json()); } catch (e) { /* ignore */ }
}

initChart();
connectLog();
connectTelemetry();
refreshSerial().then(refreshStatus);
