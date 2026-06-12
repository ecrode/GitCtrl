// Virtual Racks UI — vanilla JS.

const statusEl = document.getElementById('status');
const countEl  = document.getElementById('count');
const rowsEl   = document.getElementById('log-rows');
const logEl    = document.getElementById('log');
const portList = document.getElementById('port-list');
const filterEl = document.getElementById('filter');
const autoEl   = document.getElementById('autoscroll');

let entries = [];           // local mirror (capped at 5000 like server)
const CAP = 5000;
let filterText = '';

filterEl.addEventListener('input', () => {
  filterText = filterEl.value.trim().toLowerCase();
  rerender();
});

document.getElementById('clear-log').addEventListener('click', () => {
  entries = [];
  rerender();
});

function rerender() {
  const filt = filterText;
  const out = [];
  for (const e of entries) {
    if (filt && !matchesFilter(e, filt)) continue;
    out.push(renderRow(e));
  }
  rowsEl.innerHTML = out.join('');
  countEl.textContent = `${entries.length} entries`;
  if (autoEl.checked) logEl.scrollTop = logEl.scrollHeight;
}

function matchesFilter(e, f) {
  return (
    (e.port && e.port.toLowerCase().includes(f)) ||
    (e.guid && e.guid.toLowerCase().includes(f)) ||
    (e.summary && e.summary.toLowerCase().includes(f)) ||
    (e.raw && e.raw.toLowerCase().includes(f))
  );
}

function shortGuid(g) {
  if (!g) return '';
  if (g === '*') return '*';
  return g.length > 8 ? g.slice(0, 4) + '…' + g.slice(-4) : g;
}

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const h = String(d.getHours()).padStart(2, '0');
  const m = String(d.getMinutes()).padStart(2, '0');
  const s = String(d.getSeconds()).padStart(2, '0');
  const ms = String(d.getMilliseconds()).padStart(3, '0');
  return `${h}:${m}:${s}.${ms}`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function renderRow(e) {
  const level = e.level || 'info';
  const dirLabel = level === 'warn' ? 'WARN' : e.dir;
  return `<tr class="${e.dir} level-${level}">
    <td>${e.id}</td>
    <td>${fmtTime(e.ts)}</td>
    <td>${escapeHtml(e.port)}</td>
    <td class="dir">${dirLabel}</td>
    <td class="guid" title="${escapeHtml(e.guid)}">${escapeHtml(shortGuid(e.guid))}</td>
    <td class="summary">${escapeHtml(e.summary)}</td>
    <td class="raw" title="${escapeHtml(e.raw)}">${escapeHtml(e.raw)}</td>
  </tr>`;
}

function appendEntry(e) {
  entries.push(e);
  if (entries.length > CAP) entries.splice(0, entries.length - CAP);
  if (filterText && !matchesFilter(e, filterText)) {
    countEl.textContent = `${entries.length} entries`;
    return;
  }
  rowsEl.insertAdjacentHTML('beforeend', renderRow(e));
  while (rowsEl.children.length > CAP) rowsEl.removeChild(rowsEl.firstChild);
  countEl.textContent = `${entries.length} entries`;
  if (autoEl.checked) logEl.scrollTop = logEl.scrollHeight;
}

// ----- WebSocket --------------------------------------------------------

function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/log`);
  ws.onopen = () => { statusEl.textContent = 'live'; };
  ws.onclose = () => {
    statusEl.textContent = 'disconnected — retrying';
    setTimeout(connect, 2000);
  };
  ws.onerror = () => { ws.close(); };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === 'snapshot') {
      entries = msg.entries.slice(-CAP);
      rerender();
    } else if (msg.type === 'entry') {
      appendEntry(msg.entry);
    }
  };
}
connect();

// ----- Ports panel ------------------------------------------------------

async function refreshPorts() {
  const r = await fetch('/api/ports');
  const data = await r.json();
  renderPorts(data.ports);
}

function renderPorts(ports) {
  if (!ports.length) {
    portList.innerHTML = '<div style="color:#777">No ports open.</div>';
    return;
  }
  portList.innerHTML = ports.map((p) => `
    <div class="port-card">
      <h2>${escapeHtml(p.port)}</h2>
      <div class="meta">${p.tray_count} trays · ${p.baud} baud</div>
      <div class="actions">
        <button data-action="clear" data-port="${encodeURIComponent(p.port)}">Clear GUIDs</button>
        <button data-action="close" data-port="${encodeURIComponent(p.port)}" class="danger">Close</button>
      </div>
      <div class="tray-list">${p.trays.map((t) =>
        `#${String(t.index).padStart(2,'0')} ${t.guid}`).join('<br>')}</div>
    </div>
  `).join('');
}

portList.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('button[data-action]');
  if (!btn) return;
  const action = btn.dataset.action;
  const port = decodeURIComponent(btn.dataset.port);
  if (action === 'close') {
    if (!confirm(`Close ${port}?`)) return;
    await fetch(`/api/ports/${encodeURIComponent(port)}`, { method: 'DELETE' });
  } else if (action === 'clear') {
    if (!confirm(`Clear GUIDs on ${port}? Trays will get fresh random GUIDs.`)) return;
    await fetch(`/api/ports/${encodeURIComponent(port)}/clear`, { method: 'POST' });
  }
  await refreshPorts();
});

document.getElementById('add-port').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  const body = {
    port: fd.get('port'),
    tray_count: Number(fd.get('tray_count')),
    baud: Number(fd.get('baud')),
  };
  const r = await fetch('/api/ports', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    alert(`Add port failed: ${err.detail || r.statusText}`);
    return;
  }
  ev.target.reset();
  ev.target.querySelector('input[name=tray_count]').value = 22;
  ev.target.querySelector('input[name=baud]').value = 230400;
  await refreshPorts();
});

// ----- Serial device discovery -----------------------------------------

const serialList = document.getElementById('serial-ports');
const serialHint = document.getElementById('serial-hint');

async function refreshSerial() {
  try {
    const r = await fetch('/api/serial-ports');
    const data = await r.json();
    const devs = data.devices || [];
    serialList.innerHTML = devs.map((d) => {
      const label = [d.description, d.manufacturer].filter(Boolean).join(' · ');
      const tag = d.in_use ? ' (in use)' : '';
      return `<option value="${escapeHtml(d.device)}">${escapeHtml(label + tag)}</option>`;
    }).join('');
    if (!devs.length) {
      serialHint.textContent = 'No serial devices detected. Type a path manually (e.g. /dev/ttys005 for a socat pty).';
    } else {
      serialHint.textContent = `${devs.length} device(s) detected — pick from the dropdown or type a custom path.`;
    }
  } catch (e) {
    serialHint.textContent = `Serial scan failed: ${e}`;
  }
}

document.getElementById('refresh-serial').addEventListener('click', refreshSerial);

refreshPorts();
refreshSerial();
setInterval(refreshPorts, 5000);
setInterval(refreshSerial, 10000);
