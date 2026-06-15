"use strict";

// --- state ----------------------------------------------------------------
const repos = new Map();          // id -> payload
const selections = new Map();     // id -> chosen branch (preserved across re-render)
const checked = new Set();        // ids checked for bulk sync
let sortMode = "name";            // "name" | "recent" for the repo list

// --- helpers --------------------------------------------------------------
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(path, opts);
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (_) { data = text; }
  if (!r.ok) {
    const detail = (data && data.detail) ? data.detail : (text || r.statusText);
    throw new Error(detail);
  }
  return data;
}

function fmtTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString();
}

// --- repo card rendering --------------------------------------------------
function branchBadge(r) {
  if (!r.is_git) return el("span", "pill bad", "not a git repo / path missing");
  if (r.detached) return el("span", "pill warn", "detached HEAD");
  if (!r.has_commits) return el("span", "pill warn", "no commits yet");
  return el("span", "pill info", r.current_branch || "(unknown)");
}

function renderRepo(r) {
  const card = el("div", "repo" + (r.out_of_sync ? " oos" : ""));
  card.dataset.id = r.id;

  // top row: checkbox + label + path
  const top = el("div", "top");
  const cb = el("input"); cb.type = "checkbox"; cb.checked = checked.has(r.id);
  cb.onchange = () => { cb.checked ? checked.add(r.id) : checked.delete(r.id); };
  top.appendChild(cb);
  top.appendChild(el("span", "label", r.label || r.path));
  card.appendChild(top);
  card.appendChild(el("div", "path", r.path));

  // meta: origin + branch + fetch info
  const meta = el("div", "meta");
  meta.appendChild(branchBadge(r));
  if (r.origin_url) {
    meta.appendChild(el("span", "origin", r.origin_url));
  } else {
    meta.appendChild(el("span", "pill warn", "no origin"));
  }
  if (r.version_txt) meta.appendChild(el("span", "pill", "version.txt: " + r.version_txt));
  card.appendChild(meta);

  // badges: sync state, counts
  const badges = el("div", "badges");
  if (r.is_git) {
    if (r.out_of_sync) badges.appendChild(el("span", "pill warn", "out of sync"));
    else badges.appendChild(el("span", "pill ok", "in sync"));
    if (r.ahead) badges.appendChild(el("span", "pill warn", "↑ " + r.ahead + " ahead"));
    if (r.behind) badges.appendChild(el("span", "pill warn", "↓ " + r.behind + " behind"));

    const dirtyN = r.untracked_count + r.modified_count + r.staged_count;
    const uc = el("span", "pill" + (dirtyN ? " warn" : ""),
      "uncommitted: " + dirtyN + " (" + r.staged_count + " staged / " +
      r.modified_count + " modified / " + r.untracked_count + " untracked)");
    if (dirtyN) {
      const lnk = el("button", "linkish", "details");
      lnk.style.marginLeft = "6px";
      lnk.onclick = () => showUncommitted(r);
      uc.appendChild(lnk);
    }
    badges.appendChild(uc);

    const ig = el("span", "pill", "ignored files: " + r.ignored_count);
    const iglnk = el("button", "linkish", "details");
    iglnk.style.marginLeft = "6px";
    iglnk.onclick = () => showTree(r);
    ig.appendChild(iglnk);
    badges.appendChild(ig);

    if (r.has_remote_updates) badges.appendChild(el("span", "pill info", "remote updates available"));
  }
  if (r.last_fetch_error) badges.appendChild(el("span", "pill bad", "fetch error: " + r.last_fetch_error));
  card.appendChild(badges);

  // sync row: branch dropdown + sync button
  if (r.is_git && r.remote_branches.length) {
    const row = el("div", "sync-row");
    row.appendChild(el("span", "muted", "Sync to:"));
    const sel = el("select");
    const want = selections.get(r.id) || r.latest_branch;
    r.remote_branches.forEach(b => {
      const o = el("option", null,
        b.name + (b.name === r.latest_branch ? " (latest)" : "") +
        (b.ahead_of_head ? "  +" + b.ahead_of_head : ""));
      o.value = b.name;
      if (b.name === want) o.selected = true;
      sel.appendChild(o);
    });
    sel.onchange = () => selections.set(r.id, sel.value);
    row.appendChild(sel);
    const syncBtn = el("button", "primary", "Sync");
    syncBtn.onclick = () => doSync(r.id, sel.value, syncBtn);
    row.appendChild(syncBtn);
    card.appendChild(row);
  }

  // actions
  const actions = el("div", "actions");
  const pushBtn = el("button", "go", "Push…");
  pushBtn.disabled = !r.is_git;
  pushBtn.onclick = () => openPush(r);
  actions.appendChild(pushBtn);

  const refreshBtn = el("button", "", "Refresh");
  refreshBtn.onclick = () => api("POST", `/api/repos/${r.id}/refresh`).catch(showToast);
  actions.appendChild(refreshBtn);

  const fetchBtn = el("button", "", "Fetch");
  fetchBtn.disabled = !r.origin_url;
  fetchBtn.onclick = () => { fetchBtn.disabled = true; api("POST", `/api/repos/${r.id}/fetch`).catch(showToast).finally(() => fetchBtn.disabled = false); };
  actions.appendChild(fetchBtn);

  const originBtn = el("button", "", r.origin_url ? "Edit origin" : "Set origin");
  originBtn.onclick = () => openOrigin(r);
  actions.appendChild(originBtn);

  const notesBtn = el("button", "", "Notes");
  actions.appendChild(notesBtn);

  const rmBtn = el("button", "danger", "Remove");
  rmBtn.onclick = async () => {
    if (!confirm("Stop tracking this directory? (the directory itself is not touched)")) return;
    await api("DELETE", `/api/repos/${r.id}`).catch(showToast);
  };
  actions.appendChild(rmBtn);
  card.appendChild(actions);

  // notes editor
  const notes = el("div", "notes-area");
  const ta = el("textarea"); ta.rows = 2; ta.value = r.notes || "";
  ta.placeholder = "Notes about this directory…";
  notes.appendChild(ta);
  const saveBtn = el("button", "mini primary", "Save notes");
  saveBtn.style.marginTop = "4px";
  saveBtn.onclick = async () => {
    await api("PATCH", `/api/repos/${r.id}`, { notes: ta.value }).catch(showToast);
    notes.classList.remove("show");
  };
  notes.appendChild(saveBtn);
  card.appendChild(notes);
  notesBtn.onclick = () => notes.classList.toggle("show");
  if (r.notes) notesBtn.classList.add("primary");

  return card;
}

function repoSorter(a, b) {
  if (sortMode === "recent") {
    return (b.modified_at || b.last_status_at || 0) - (a.modified_at || a.last_status_at || 0);
  }
  return (a.label || a.path).toLowerCase().localeCompare((b.label || b.path).toLowerCase());
}

function renderAll() {
  const host = document.getElementById("repos");
  host.innerHTML = "";
  const sorted = [...repos.values()].sort(repoSorter);
  document.getElementById("empty").style.display = sorted.length ? "none" : "block";
  sorted.forEach(r => host.appendChild(renderRepo(r)));
}

document.getElementById("sort-mode").onchange = (ev) => {
  sortMode = ev.target.value;
  renderAll();
};

// --- actions --------------------------------------------------------------
async function doSync(id, branch, btn) {
  btn.disabled = true;
  try {
    await api("POST", `/api/repos/${id}/sync`, { branch });
    showToast("Synced to " + branch);
  } catch (e) {
    alert("Sync failed: " + e.message);
  } finally {
    btn.disabled = false;
  }
}

document.getElementById("btn-fetch-all").onclick = async (ev) => {
  ev.target.disabled = true;
  try { await api("POST", "/api/fetch-all"); } catch (e) { showToast(e); }
  ev.target.disabled = false;
};

document.getElementById("btn-sync-selected").onclick = async () => {
  const items = [...checked].map(id => {
    const r = repos.get(id);
    const branch = selections.get(id) || (r && r.latest_branch);
    return branch ? { repo_id: id, branch } : null;
  }).filter(Boolean);
  if (!items.length) { alert("No directories selected (or no remote branches to sync to)."); return; }
  const res = await api("POST", "/api/sync-bulk", { items }).catch(e => { alert(e.message); return null; });
  if (!res) return;
  const fails = res.results.filter(x => !x.ok);
  if (fails.length) {
    alert("Some syncs failed:\n" + fails.map(f => `#${f.repo_id}: ${f.error}`).join("\n"));
  } else {
    showToast("Synced " + res.results.length + " directories");
  }
};

// --- add modal ------------------------------------------------------------
const addModal = document.getElementById("add-modal");
function addMode() { return document.querySelector('input[name="add-mode"]:checked').value; }
function syncAddFields() {
  const mode = addMode();
  document.getElementById("origin-field").style.display = (mode === "existing") ? "none" : "block";
  const pl = document.getElementById("path-label");
  pl.textContent = (mode === "clone") ? "Target directory (empty / new)" : "Directory path (absolute)";
}
document.querySelectorAll('input[name="add-mode"]').forEach(r => r.onchange = syncAddFields);
document.getElementById("btn-add").onclick = () => {
  document.getElementById("add-path").value = "";
  document.getElementById("add-origin").value = "";
  document.getElementById("add-err").textContent = "";
  syncAddFields();
  addModal.classList.add("show");
};
document.getElementById("add-cancel").onclick = () => addModal.classList.remove("show");
document.getElementById("add-submit").onclick = async () => {
  const body = { mode: addMode(), path: document.getElementById("add-path").value.trim() };
  const url = document.getElementById("add-origin").value.trim();
  if (body.mode !== "existing") body.origin_url = url;
  const errEl = document.getElementById("add-err");
  errEl.textContent = "";
  const btn = document.getElementById("add-submit");
  btn.disabled = true;
  try {
    await api("POST", "/api/repos", body);
    addModal.classList.remove("show");
  } catch (e) {
    errEl.textContent = e.message;
  } finally {
    btn.disabled = false;
  }
};

// --- settings modal -------------------------------------------------------
const settingsModal = document.getElementById("settings-modal");
document.getElementById("btn-settings").onclick = async () => {
  document.getElementById("settings-err").textContent = "";
  settingsModal.classList.add("show");
  try {
    const s = await api("GET", "/api/settings");
    document.getElementById("settings-whitelist").value = (s.whitelist_dirs || []).join("\n");
  } catch (e) { document.getElementById("settings-err").textContent = e.message; }
};
document.getElementById("settings-cancel").onclick = () => settingsModal.classList.remove("show");
document.getElementById("settings-save").onclick = async () => {
  const dirs = document.getElementById("settings-whitelist").value
    .split("\n").map(s => s.trim()).filter(Boolean);
  const btn = document.getElementById("settings-save");
  btn.disabled = true;
  try {
    await api("PUT", "/api/settings/whitelist", { dirs });
    settingsModal.classList.remove("show");
    showToast("Settings saved");
  } catch (e) {
    document.getElementById("settings-err").textContent = e.message;
  } finally {
    btn.disabled = false;
  }
};

// --- directory browser modal ----------------------------------------------
const browseModal = document.getElementById("browse-modal");
let browseCur = "";
let browseEntries = [];
let browseSort = "name";
const browseChecked = new Set();   // absolute paths ticked for bulk add (across folders)

function updateBulkBtn() {
  document.getElementById("browse-add-selected").textContent =
    "Add selected (" + browseChecked.size + ")";
}

function renderBrowseList() {
  const list = document.getElementById("browse-list");
  list.innerHTML = "";
  const sorted = [...browseEntries].sort((a, b) =>
    browseSort === "recent"
      ? (b.mtime || 0) - (a.mtime || 0)
      : a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
  if (!sorted.length) { list.appendChild(el("div", "muted", "(no sub-folders)")); return; }
  sorted.forEach(e => {
    const row = el("div", "tnode");
    row.style.display = "flex";
    row.style.alignItems = "center";
    row.style.gap = "8px";
    const cb = el("input"); cb.type = "checkbox"; cb.checked = browseChecked.has(e.path);
    cb.title = "Tick to bulk-add this directory";
    cb.onchange = () => { cb.checked ? browseChecked.add(e.path) : browseChecked.delete(e.path); updateBulkBtn(); };
    row.appendChild(cb);
    const name = el("div", "tname dir st-clean", e.name + "/");
    name.style.cursor = "pointer";
    name.style.flex = "1";
    name.title = "Open " + e.path;
    name.onclick = () => browseLoad(e.path);
    row.appendChild(name);
    if (e.is_git) {
      const tag = el("span", "pill info", "git");
      row.appendChild(tag);
    }
    list.appendChild(row);
  });
}

async function browseLoad(path) {
  const err = document.getElementById("browse-err");
  err.textContent = "";
  try {
    const d = await api("GET", "/api/browse?path=" + encodeURIComponent(path || ""));
    browseCur = d.path;
    browseEntries = d.entries;
    document.getElementById("browse-path").value = d.path;
    const up = document.getElementById("browse-up");
    up.disabled = (d.parent === null);
    up.onclick = () => d.parent && browseLoad(d.parent);
    document.getElementById("browse-home").onclick = () => browseLoad(d.home);
    renderBrowseList();
  } catch (e) {
    err.textContent = e.message;
  }
}

document.getElementById("add-browse").onclick = () => {
  document.getElementById("browse-err").textContent = "";
  browseChecked.clear();
  updateBulkBtn();
  browseModal.classList.add("show");
  browseLoad(document.getElementById("add-path").value.trim());
};

document.getElementById("browse-add-selected").onclick = async () => {
  if (!browseChecked.size) { alert("Tick one or more folders first."); return; }
  const paths = [...browseChecked];
  const btn = document.getElementById("browse-add-selected");
  btn.disabled = true;
  try {
    const res = await api("POST", "/api/repos/bulk", { paths });
    const fails = res.results.filter(x => !x.ok);
    if (fails.length) {
      alert(`Added ${res.results.length - fails.length} of ${res.results.length}.\nFailed:\n` +
        fails.map(f => `${f.path}: ${f.error}`).join("\n"));
    } else {
      showToast("Added " + res.results.length + " directories");
    }
    browseModal.classList.remove("show");
  } catch (e) {
    document.getElementById("browse-err").textContent = e.message;
  } finally {
    btn.disabled = false;
  }
};
document.getElementById("browse-sort").onchange = (ev) => { browseSort = ev.target.value; renderBrowseList(); };
document.getElementById("browse-go").onclick = () => browseLoad(document.getElementById("browse-path").value.trim());
document.getElementById("browse-path").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") browseLoad(ev.target.value.trim());
});
document.getElementById("browse-cancel").onclick = () => browseModal.classList.remove("show");
document.getElementById("browse-select").onclick = () => {
  document.getElementById("add-path").value = browseCur;
  browseModal.classList.remove("show");
};

// --- edit origin modal ----------------------------------------------------
const originModal = document.getElementById("origin-modal");
let originRepoId = null;
function openOrigin(r) {
  originRepoId = r.id;
  document.getElementById("origin-repo-label").textContent = r.label || r.path;
  document.getElementById("origin-url").value = r.origin_url || "";
  document.getElementById("origin-err").textContent = "";
  originModal.classList.add("show");
  document.getElementById("origin-url").focus();
}
document.getElementById("origin-cancel").onclick = () => originModal.classList.remove("show");
document.getElementById("origin-submit").onclick = async () => {
  const url = document.getElementById("origin-url").value.trim();
  const errEl = document.getElementById("origin-err");
  errEl.textContent = "";
  if (!url) { errEl.textContent = "Enter a URL."; return; }
  const btn = document.getElementById("origin-submit");
  btn.disabled = true;
  try {
    await api("POST", `/api/repos/${originRepoId}/origin`, { origin_url: url });
    originModal.classList.remove("show");
    showToast("Origin updated");
  } catch (e) {
    errEl.textContent = e.message;
  } finally {
    btn.disabled = false;
  }
};

// --- push modal -----------------------------------------------------------
const pushModal = document.getElementById("push-modal");
let pushRepoId = null;
const pushNewBranch = document.getElementById("push-newbranch");
pushNewBranch.onchange = () => {
  document.getElementById("push-branch-field").style.display = pushNewBranch.checked ? "block" : "none";
};
async function openPush(r) {
  pushRepoId = r.id;
  document.getElementById("push-repo-label").textContent = r.label || r.path;
  document.getElementById("push-msg").value = "";
  document.getElementById("push-err").textContent = "";
  pushNewBranch.checked = false;
  document.getElementById("push-branch-field").style.display = "none";
  document.getElementById("push-branch").value = "";
  document.getElementById("push-branch-hint").textContent = "";
  pushModal.classList.add("show");
  // Prefetch a suggested branch name from version.txt logic.
  try {
    const s = await api("GET", `/api/repos/${r.id}/suggested-branch`);
    document.getElementById("push-branch").value = s.suggested || "";
    const hints = {
      "version-changed": "(version.txt changed)",
      "version-new": "(new version.txt)",
      "unchanged": "(version.txt unchanged)",
      "no-version-file": "(no version.txt)",
      "detached": "(detached HEAD)",
    };
    document.getElementById("push-branch-hint").textContent = hints[s.reason] || "";
  } catch (_) { /* leave blank */ }
}
document.getElementById("push-cancel").onclick = () => pushModal.classList.remove("show");
document.getElementById("push-submit").onclick = async () => {
  const body = {
    commit_message: document.getElementById("push-msg").value.trim() || null,
    new_branch: pushNewBranch.checked,
    branch_name: pushNewBranch.checked ? document.getElementById("push-branch").value.trim() : null,
  };
  const errEl = document.getElementById("push-err");
  errEl.textContent = "";
  const btn = document.getElementById("push-submit");
  btn.disabled = true;
  try {
    await api("POST", `/api/repos/${pushRepoId}/push`, body);
    pushModal.classList.remove("show");
    showToast("Pushed");
  } catch (e) {
    errEl.textContent = e.message;
  } finally {
    btn.disabled = false;
  }
};

// --- details modal (uncommitted + tree) -----------------------------------
const detailsModal = document.getElementById("details-modal");
document.getElementById("details-close").onclick = () => detailsModal.classList.remove("show");

function renderDiff(text, container) {
  container.innerHTML = "";
  if (!text) { container.appendChild(el("div", "muted", "(no textual diff — binary or whitespace-only)")); return; }
  text.split("\n").forEach(l => {
    let cls = "dl";
    if (l.startsWith("+") && !l.startsWith("+++")) cls = "dl add";
    else if (l.startsWith("-") && !l.startsWith("---")) cls = "dl del";
    else if (l.startsWith("@@")) cls = "dl hunk";
    else if (l.startsWith("diff ") || l.startsWith("index ") || l.startsWith("+++") || l.startsWith("---")) cls = "dl meta";
    container.appendChild(el("div", cls, l || " "));
  });
}

function diffRow(repoId, it, staged) {
  const wrap = el("div");
  const head = el("div", "fhead");
  const caret = el("span", "linkish", "▸ " + it.path);
  head.appendChild(caret);
  if (!staged) {
    if (it.binary) {
      head.appendChild(el("span", "muted", "  (binary)"));
    } else if (typeof it.added === "number" && typeof it.deleted === "number") {
      head.appendChild(document.createTextNode("  "));
      head.appendChild(el("span", "stat-add", "+" + it.added));
      head.appendChild(document.createTextNode(" "));
      head.appendChild(el("span", "stat-del", "-" + it.deleted));
    }
    // else: stats unknown (older server) — show nothing rather than "undefined".
  }
  wrap.appendChild(head);
  const panel = el("div", "diff");
  panel.style.display = "none";
  wrap.appendChild(panel);
  let loaded = false;
  head.onclick = async () => {
    const open = panel.style.display === "none";
    panel.style.display = open ? "block" : "none";
    caret.textContent = (open ? "▾ " : "▸ ") + it.path;
    if (open && !loaded) {
      loaded = true;
      panel.textContent = "loading…";
      try {
        const d = await api("GET", `/api/repos/${repoId}/diff?path=${encodeURIComponent(it.path)}&staged=${staged}`);
        renderDiff(d.diff, panel);
      } catch (e) { panel.textContent = e.message; }
    }
  };
  return wrap;
}

async function showUncommitted(r) {
  document.getElementById("details-title").textContent = "Uncommitted changes — " + (r.label || r.path);
  const body = document.getElementById("details-body");
  body.innerHTML = "Loading…";
  detailsModal.classList.add("show");
  try {
    const d = await api("GET", `/api/repos/${r.id}/uncommitted`);
    body.innerHTML = "";
    const sect = (title, items, fmt) => {
      const s = el("div", "uc-section");
      s.appendChild(el("h3", null, `${title} (${items.length})`));
      if (!items.length) { s.appendChild(el("div", "muted", "none")); return s; }
      const list = el("div", "uc-list");
      items.forEach(it => list.appendChild(fmt(it)));
      s.appendChild(list);
      return s;
    };
    body.appendChild(sect("Staged", d.staged, (it) => diffRow(r.id, it, true)));
    body.appendChild(sect("Modified (unstaged)", d.modified, (it) => diffRow(r.id, it, false)));
    body.appendChild(sect("Untracked", d.untracked, (it) => el("div", null, "  " + it.path)));
    if (d.unmerged && d.unmerged.length) body.appendChild(sect("Conflicts", d.unmerged, (it) => el("div", "u-bad", "  " + it.path)));
    if (d.truncated) body.appendChild(el("div", "muted", "(list truncated)"));
  } catch (e) {
    body.innerHTML = "";
    body.appendChild(el("div", "err", e.message));
  }
}

function treeNode(repoId, entry) {
  const node = el("div", "tnode");
  const name = el("div", "tname " + entry.type + " st-" + entry.state,
    entry.name + (entry.type === "dir" ? "/" : ""));
  node.appendChild(name);
  if (entry.type === "dir") {
    const kids = el("div", "tchildren");
    kids.style.display = "none";
    node.appendChild(kids);
    let loaded = false;
    name.onclick = async () => {
      const opening = !name.classList.contains("open");
      name.classList.toggle("open", opening);
      kids.style.display = opening ? "block" : "none";
      if (opening && !loaded) {
        loaded = true;
        kids.appendChild(el("div", "muted", "loading…"));
        try {
          const r = await api("GET", `/api/repos/${repoId}/tree?subpath=${encodeURIComponent(entry.rel)}`);
          kids.innerHTML = "";
          if (!r.entries.length) kids.appendChild(el("div", "muted", "(empty)"));
          r.entries.forEach(c => kids.appendChild(treeNode(repoId, c)));
        } catch (e) {
          kids.innerHTML = "";
          kids.appendChild(el("div", "err", e.message));
        }
      }
    };
  }
  return node;
}

async function showTree(r) {
  document.getElementById("details-title").textContent = "Git-ignored view — " + (r.label || r.path);
  const body = document.getElementById("details-body");
  body.innerHTML = "";
  const legend = el("div", "legend");
  legend.appendChild(el("span", "st-ignored", "■ ignored"));
  legend.appendChild(el("span", "st-partial", "■ contains ignored"));
  legend.appendChild(el("span", "st-whitelisted", "■ allowed (not counted)"));
  legend.appendChild(el("span", "st-clean", "■ clean"));
  body.appendChild(legend);
  const tree = el("div", "tree", "Loading…");
  body.appendChild(tree);
  detailsModal.classList.add("show");
  try {
    const d = await api("GET", `/api/repos/${r.id}/tree?subpath=`);
    tree.innerHTML = "";
    if (!d.entries.length) tree.appendChild(el("div", "muted", "(empty)"));
    d.entries.forEach(c => tree.appendChild(treeNode(r.id, c)));
  } catch (e) {
    tree.innerHTML = "";
    tree.appendChild(el("div", "err", e.message));
  }
}

// --- toast ----------------------------------------------------------------
let toastTimer = null;
function showToast(msg) {
  const text = (msg && msg.message) ? msg.message : String(msg);
  let t = document.getElementById("toast");
  if (!t) {
    t = el("div"); t.id = "toast";
    t.style.cssText = "position:fixed;bottom:16px;left:50%;transform:translateX(-50%);" +
      "background:#333;border:1px solid #555;border-radius:6px;padding:8px 14px;z-index:20;";
    document.body.appendChild(t);
  }
  t.textContent = text;
  t.style.display = "block";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.style.display = "none", 3000);
}

// --- modal close affordances (× / Esc / backdrop) -------------------------
function setupModalClose() {
  document.querySelectorAll(".modal-bg").forEach(bg => {
    const modal = bg.querySelector(".modal");
    if (modal && !modal.querySelector(".modal-close")) {
      const x = el("button", "modal-close", "×");
      x.title = "Close";
      x.onclick = () => bg.classList.remove("show");
      modal.appendChild(x);
    }
    bg.addEventListener("mousedown", (e) => { if (e.target === bg) bg.classList.remove("show"); });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape")
      document.querySelectorAll(".modal-bg.show").forEach(bg => bg.classList.remove("show"));
  });
}
setupModalClose();

// --- websocket ------------------------------------------------------------
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/status`);
  const status = document.getElementById("ws-status");
  ws.onopen = () => { status.textContent = "live"; status.className = "pill ok"; };
  ws.onclose = () => {
    status.textContent = "reconnecting…"; status.className = "pill warn";
    setTimeout(connectWS, 1500);
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "snapshot") {
      repos.clear();
      msg.repos.forEach(r => repos.set(r.id, r));
      renderAll();
    } else if (msg.type === "repo") {
      repos.set(msg.repo.id, msg.repo);
      renderAll();
    } else if (msg.type === "removed") {
      repos.delete(msg.id);
      selections.delete(msg.id);
      checked.delete(msg.id);
      renderAll();
    }
  };
}

// Initial load (also covers the page-visit refresh) then live updates.
async function init() {
  try {
    const d = await api("GET", "/api/repos");
    d.repos.forEach(r => repos.set(r.id, r));
    renderAll();
  } catch (e) { showToast(e); }
  connectWS();
  // Page-visit remote check.
  api("POST", "/api/fetch-all").catch(() => {});
}
init();
