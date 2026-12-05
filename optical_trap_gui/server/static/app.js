import { showProcessing, showTrace, traceLink, wireProcessing, wireTrace } from "./runs.js";
import { showAnalysis, wireAnalysis } from "./analysis.js";
// Front end for the local experiment-database app. Every action calls a JSON route that calls the library
// (StagingImport, Session, Database); no import or calibration rule is decided here.
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v, d = 4) => (v === null || v === undefined || v === "") ? "" : (typeof v === "number" ? (Math.abs(v) >= 1e4 || (Math.abs(v) < 1e-2 && v !== 0) ? v.toExponential(d - 1) : +v.toPrecision(d)) : v);

async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error((data && data.error) || `${r.status} ${r.statusText}`);
  return data;
}
function say(id, msg, kind = "info") { const el = $(id); el.textContent = msg || ""; el.className = "status " + kind; }

function route() {
  const h = location.hash.replace(/^#\/?/, "") || "import";
  const [view, q] = h.split("?");
  return { view, params: new URLSearchParams(q || "") };
}
function setHash(view, params) {
  const q = new URLSearchParams(params).toString();
  history.replaceState(null, "", `#/${view}${q ? "?" + q : ""}`);
}

// ------------------------------------------------------------------ shell
let status = null;
async function loadStatus() {
  status = await api("GET", "/api/status");
  $("dbline").textContent = status.configured
    ? `database: ${status.db_root} · ${status.exists ? "schema v" + status.schema_version : "not created yet"} · code ${status.code_version}`
    : "database: not configured (see Settings)";
  return status;
}

// ------------------------------------------------------------------ settings
async function showSettings() {
  const st = await loadStatus();
  $("suggested").textContent = `Suggested location: ${st.suggested_db_root} (as its local path on this machine). ${st.suggested_note}`;
  $("dbroot").value = st.db_root || "";
  if (!st.configured) say("settings-status", st.error, "err");
  else say("settings-status", st.exists ? "Database found." : "No database at this folder yet. Press Create to make one.", st.exists ? "ok" : "info");
  if (st.exists) {
    const ss = await api("GET", "/api/sessions");
    $("sessions-table").innerHTML = "<tr><th>session</th><th>raw root (this machine)</th><th>beads</th><th>files</th><th>processing</th></tr>" +
      ss.map((s) => `<tr><td>${esc(s.session)}</td><td>${esc(s.raw_root)}</td><td>${esc(s.beads.join(", "))}</td><td>${s.n_files}</td><td>${esc(s.active_version || "")}</td></tr>`).join("");
    $("remap-session").innerHTML = ss.map((s) => `<option>${esc(s.session)}</option>`).join("");
  } else { $("sessions-table").innerHTML = ""; $("remap-session").innerHTML = ""; }
}
$("save-root").onclick = async () => {
  try { const r = await api("POST", "/api/settings", { db_root: $("dbroot").value.trim(), save: true });
    say("settings-status", `Using ${r.db_root}; saved to ${r.config_written}. ${r.exists ? "Database found." : "No database there yet; press Create to make one."}`, "ok"); await loadStatus();
  } catch (e) { say("settings-status", e.message, "err"); }
};
$("create-db").onclick = async () => {
  try { const r = await api("POST", "/api/database/create"); say("settings-status", `Created database at ${r.db_root}.`, "ok"); await showSettings(); }
  catch (e) { say("settings-status", e.message, "err"); }
};
$("remap").onclick = async () => {
  try { const r = await api("POST", `/api/sessions/${encodeURIComponent($("remap-session").value)}/remap`, { raw_root: $("remap-root").value.trim() });
    say("sessions-status", `${r.session} now resolves raw files under ${r.raw_root} on this machine.`, "ok"); await showSettings();
  } catch (e) { say("sessions-status", e.message, "err"); }
};

// ------------------------------------------------------------------ import
let cur = { importId: null, item: null, items: [] };
function typeLabel(it) {
  if (it.run_type) return it.run_type + (it.run_subtype ? "/" + it.run_subtype : "");
  return (it.suggested_type || "?") + (it.suggested_subtype ? "/" + it.suggested_subtype : "") + (it.type_uncertain ? " (uncertain: label it)" : "");
}
async function showImport(params) {
  await loadStatus();
  if (!status.exists) { say("import-status", "Open or create a database in Settings first.", "err"); return; }
  const list = await api("GET", "/api/imports");
  $("import-select").innerHTML = `<option value="">(choose)</option>` + list.map((i) => `<option value="${esc(i.import_id)}">${esc(i.import_id)} · ${esc(i.session)}</option>`).join("");
  const iid = params.get("import") || cur.importId;
  if (iid) { $("import-select").value = iid; await openImport(iid, params.get("item")); }
}
async function openImport(iid, itemId) {
  cur.importId = iid;
  const d = await api("GET", `/api/imports/${encodeURIComponent(iid)}`);
  cur.items = d.items;
  $("import-body").hidden = false;
  say("import-status", `Import ${iid} for session ${d.session}, raw folder ${d.raw_dir}. Nothing is in the master store until you commit approved items.`, "info");
  renderCounts(d.counts); renderItems();
  if (itemId) await openItem(itemId); else setHash("import", { import: iid });
}
function renderCounts(c) { $("counts").innerHTML = Object.entries(c).map(([k, v]) => `<span class="st st-${k}">${k}: ${v}</span>`).join(" "); }
function renderItems() {
  $("items-table").innerHTML = "<thead><tr><th>item</th><th>kind</th><th>status</th><th>type</th><th>rate</th><th>flags</th><th>committed</th></tr></thead><tbody>" +
    cur.items.map((it) => `<tr data-id="${esc(it.id)}" class="${it.id === cur.item ? "sel" : ""}"><td>${esc(it.id)}</td><td>${esc(it.kind)}</td>` +
      `<td><span class="st st-${esc(it.status)}">${esc(it.status)}</span>${it.reason ? " <i>" + esc(it.reason) + "</i>" : ""}</td><td>${esc(typeLabel(it))}</td>` +
      `<td>${esc(it.commanded_rate ?? "")}</td><td class="${it.flags.length ? "flag" : ""}">${esc(it.flags.join("; "))}</td><td>${it.committed ? "yes" : ""}</td></tr>`).join("") + "</tbody>";
  for (const tr of $("items-table").querySelectorAll("tbody tr")) tr.onclick = () => openItem(tr.dataset.id);
}
function upsert(it) { const i = cur.items.findIndex((x) => x.id === it.id); if (i >= 0) cur.items[i] = it; renderItems(); }
async function refreshCounts() { const d = await api("GET", `/api/imports/${encodeURIComponent(cur.importId)}`); cur.items = d.items; renderCounts(d.counts); renderItems(); }

async function openItem(id) {
  cur.item = id; setHash("import", { import: cur.importId, item: id });
  $("item-pane").hidden = false; $("item-title").textContent = id; say("item-status", "");
  try { const it = await api("POST", `/api/imports/${encodeURIComponent(cur.importId)}/items/preview`, { item: id }); // view-before-approve: preview marks it viewed
    renderItem(it); upsert(it); await refreshCounts(); }
  catch (e) { say("item-status", e.message, "err"); }
  await drawTrace(id);
}
function renderItem(it) {
  const s = it.summary || {}, dat = s.dat || {};
  const rows = [["status", `<span class="st st-${esc(it.status)}">${esc(it.status)}</span>`], ["kind", esc(it.kind)], ["bead / tether / run", esc([it.bead, it.tether, it.run].filter(Boolean).join(" / "))],
    ["type", esc(typeLabel(it))], ["files", esc(Object.values(it.files || {}).join(", "))],
    ["frames", esc(dat.n_rows ?? "")], ["duration", dat.t_end != null ? esc(fmt(dat.t_end - dat.t_start)) + " s" : ""], ["sample rate", dat.sample_rate_hz ? esc(fmt(dat.sample_rate_hz)) + " Hz" : ""],
    ["flags", `<span class="${it.flags.length ? "flag" : ""}">${esc(it.flags.join("; ") || "none")}</span>`]];
  if (it.reason) rows.push(["reason", esc(it.reason)]);
  $("item-kv").innerHTML = rows.map(([k, v]) => `<b>${k}</b><span>${v}</span>`).join("");
  renderProposal(it);
}
async function drawTrace(id) {
  say("trace-status", "Loading raw trace…", "info");
  try {
    const t = await api("GET", `/api/imports/${encodeURIComponent(cur.importId)}/trace?item=${encodeURIComponent(id)}`);
    const data = [{ x: t.time_s, y: t.track1_nm, name: "track-1 position (nm)", type: "scatter", mode: "lines", line: { width: 1, color: "#23395b" } }];
    const layout = { margin: { t: 30, r: 60, l: 60, b: 40 }, title: { text: `${t.file}: raw trace`, font: { size: 13 } }, xaxis: { title: "time (s)" },
      yaxis: { title: "track-1 position (nm)" }, legend: { orientation: "h", y: -0.2 } };
    if (t.power_mw) { data.push({ x: t.time_s, y: t.power_mw, name: "trap power (mW)", yaxis: "y2", type: "scatter", mode: "lines", line: { width: 1, color: "#c0392b" } });
      layout.yaxis2 = { title: "power (mW)", overlaying: "y", side: "right" }; }
    await Plotly.newPlot("trace-plot", data, layout, { responsive: true, displaylogo: false });
    say("trace-status", `${t.n_samples} frames${t.decimated ? `, shown as ${t.n_points} points (min/max per bucket)` : ""}${t.power_note ? "; " + t.power_note : ""}.`, "ok");
  } catch (e) { Plotly.purge("trace-plot"); say("trace-status", e.message, "err"); }
}
function renderProposal(it) {
  const p = it.payload; const el = $("proposal");
  const link = $("item-trace-link");
  link.hidden = !(p && p.kind === "raw_run");
  if (!link.hidden) link.href = traceLink({ import: cur.importId, item: it.id });
  if (!p) { el.innerHTML = `<p class="status info">Not processed yet.</p>`; return; }
  let html = `<h4>Proposal (${esc(p.kind)})</h4><p>${esc(p.detail || p.error || "")}</p>`;
  if (p.fit) { const f = p.fit;
    html += `<div class="kv"><b>fc</b><span>${fmt(f.fc_clean_hz)} Hz</span><b>k</b><span>${fmt(f.k_pn_nm_clean, 5)} pN/nm</span><b>k/mW</b><span>${fmt(f.k_per_mw_clean)} pN/nm/mW</span>` +
      `<b>power</b><span>${fmt(f.power_mw)} mW</span><b>equipartition/PSD</b><span>${fmt(f.equipartition_over_psd)}</span><b>residual rms log10</b><span>${fmt(f.rms_log10_clean)}</span>` +
      `<b>sentinel frames</b><span>${f.n_sentinel_frames}</span><b>flags</b><span class="${f.cal_flag ? "flag" : ""}">${esc(f.cal_flag || "none")}</span></div>`; }
  if (it.has_figure) html += `<div id="staged-psd" class="plot"></div><img class="fig" alt="PSD-fit figure" src="/api/imports/${encodeURIComponent(cur.importId)}/figure?item=${encodeURIComponent(it.id)}&t=${Date.now()}">`;
  el.innerHTML = html;
  if (it.has_figure) drawPsd(`/api/imports/${encodeURIComponent(cur.importId)}/psd?item=${encodeURIComponent(it.id)}`, "staged-psd", `${it.id}: PSD and fit`);
}
async function drawPsd(url, div, title) {
  try { const d = await api("GET", url); const win = d.in_fit_window || d.freq_hz.map(() => true);
    const xs = d.freq_hz.filter((_, i) => win[i]);
    const tr = [{ x: xs, y: d.psd_clean.filter((_, i) => win[i]), name: "averaged PSD (track 1)", mode: "markers", type: "scatter", marker: { size: 3, color: "#555" } },
      { x: xs, y: d.fit_clean.filter((_, i) => win[i]), name: "aliased Lorentzian fit", mode: "lines", type: "scatter", line: { color: "#c0392b", width: 2 } }];
    await Plotly.newPlot(div, tr, { title: { text: title, font: { size: 13 } }, margin: { t: 30, r: 20, l: 70, b: 40 }, xaxis: { type: "log", title: "frequency (Hz)", exponentformat: "power" },
      yaxis: { type: "log", title: "PSD (nm²/Hz)", exponentformat: "power" }, legend: { orientation: "h", y: -0.2 } }, { responsive: true, displaylogo: false });
  } catch (e) { const el = $(div); if (el) el.textContent = e.message; }
}
async function act(action, extra = {}) {
  say("item-status", `${action}…`, "info");
  try { const it = await api("POST", `/api/imports/${encodeURIComponent(cur.importId)}/items/${action}`, { item: cur.item, ...extra });
    renderItem(it); upsert(it); await refreshCounts(); say("item-status", `${action}: ${it.status}`, "ok"); }
  catch (e) { say("item-status", e.message, "err"); }
}
$("act-process").onclick = () => act("process");
$("act-approve").onclick = () => act("approve");
$("act-reject").onclick = () => act("reject", { reason: $("act-reason").value });
$("act-skip").onclick = () => act("skip", { reason: $("act-reason").value });
$("act-label-type").onclick = () => act("label-type", { run_type: $("lab-type").value, subtype: $("lab-sub").value, commanded_rate: $("lab-rate").value });
$("act-label-keys").onclick = () => act("label-keys", { bead: $("lab-bead").value, tether: $("lab-tether").value });
$("scan").onclick = async () => {
  say("import-status", "Scanning…", "info");
  try { const r = await api("POST", "/api/imports", { raw_dir: $("scan-raw").value.trim(), session: $("scan-session").value.trim(), notes: $("scan-notes").value,
      legacy_root: $("scan-legacy").value.trim(), legacy_cal_csv: $("scan-legacy-cal").value.trim(),
      cal_settings: { fit_model: $("scan-fit-model").value } });
    await showImport(new URLSearchParams({ import: r.import_id })); }
  catch (e) { say("import-status", e.message, "err"); }
};
$("import-select").onchange = (e) => e.target.value && openImport(e.target.value);
$("commit").onclick = async () => {
  try { const r = await api("POST", `/api/imports/${encodeURIComponent(cur.importId)}/commit`, {});
    say("commit-status", `Committed ${r.committed.length} approved item(s) to session ${r.session}${r.version ? ", processing version " + r.version : ""}.`, "ok"); await refreshCounts(); }
  catch (e) { say("commit-status", e.message, "err"); }
};

// ------------------------------------------------------------------ calibration
async function showCalibration(params) {
  await loadStatus();
  if (!status.exists) { say("cal-status", "Open or create a database in Settings first.", "err"); return; }
  const ss = status.sessions || [];
  $("cal-session").innerHTML = ss.map((s) => `<option>${esc(s)}</option>`).join("");
  const s = params.get("session") || ss[0];
  if (!s) { say("cal-status", "No sessions in the store yet. Import and commit a calibration first.", "info"); return; }
  $("cal-session").value = s;
  await openCalSession(s, params.get("bead"));
}
async function openCalSession(s, bead) {
  const rows = await api("GET", `/api/sessions/${encodeURIComponent(s)}/calibration`);
  $("cal-table").innerHTML = "<thead><tr><th>bead</th><th>active</th><th>fc (Hz)</th><th>k (pN/nm)</th><th>k/mW</th><th>flags</th><th>versions</th></tr></thead><tbody>" +
    rows.map((r) => r.active ? `<tr data-b="${esc(r.bead)}"><td>${esc(r.bead)}</td><td>${esc(r.active)}</td><td>${fmt(r.fc_clean_hz)}</td><td>${fmt(r.k_pn_nm_clean, 5)}</td><td>${fmt(r.k_per_mw_clean)}</td>` +
      `<td class="${r.cal_flag ? "flag" : ""}">${esc(r.cal_flag || "none")}</td><td>${esc(r.versions.join(", "))}</td></tr>`
      : `<tr data-b="${esc(r.bead)}"><td>${esc(r.bead)}</td><td colspan="6" class="flag">no accepted calibration: ${esc(r.missing)}</td></tr>`).join("") + "</tbody>";
  for (const tr of $("cal-table").querySelectorAll("tbody tr")) tr.onclick = () => openCalBead(s, tr.dataset.b);
  say("cal-status", "Each bead uses only its own calibration. A flag is shown, never replaced by another bead's or session's calibration.", "info");
  if (bead) await openCalBead(s, bead); else setHash("calibration", { session: s });
}
async function openCalBead(s, bead) {
  setHash("calibration", { session: s, bead });
  try { const d = await api("GET", `/api/sessions/${encodeURIComponent(s)}/calibration/${encodeURIComponent(bead)}`);
    const a = d.active; $("cal-detail").hidden = false; $("cal-title").textContent = `${s} ${bead} · active ${a.cal_version}`;
    $("cal-kv").innerHTML = [["fc", `${fmt(a.fc_clean_hz)} Hz`], ["k", `${fmt(a.k_pn_nm_clean, 5)} pN/nm`], ["k/mW", `${fmt(a.k_per_mw_clean)} pN/nm/mW`], ["power", `${fmt(a.power_mw)} mW`],
      ["equipartition/PSD", fmt(a.equipartition_over_psd)], ["residual rms log10", fmt(a.rms_log10_clean)], ["sentinel frames", a.n_sentinel_frames ?? ""], ["source", esc(a.source || "")], ["file", esc(a.file || "")],
      ["flags", `<span class="${a.cal_flag ? "flag" : ""}">${esc(a.cal_flag || "none")}</span>`]].map(([k, v]) => `<b>${k}</b><span>${v}</span>`).join("");
    $("cal-fig").src = d.has_figure ? `/api/sessions/${encodeURIComponent(s)}/calibration/${encodeURIComponent(bead)}/figure?t=${Date.now()}` : "";
    $("cal-fig").hidden = !d.has_figure;
    if (d.has_psd) await drawPsd(`/api/sessions/${encodeURIComponent(s)}/calibration/${encodeURIComponent(bead)}/psd`, "cal-psd", `${s} ${bead} ${a.cal_version}: PSD and fit`);
    else { Plotly.purge("cal-psd"); $("cal-psd").textContent = "No PSD arrays stored for this version (a legacy CSV row); the figure on the right is the refit for viewing."; }
    const h = d.history || []; const cols = h.length ? Object.keys(h[0]) : [];
    $("cal-history").innerHTML = `<thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>` +
      h.map((r) => `<tr>${cols.map((c) => `<td>${esc(typeof r[c] === "number" ? fmt(r[c]) : r[c])}</td>`).join("")}</tr>`).join("") + "</tbody>";
  } catch (e) { $("cal-detail").hidden = true; say("cal-status", e.message, "err"); }
}
$("cal-session").onchange = (e) => openCalSession(e.target.value);

// ------------------------------------------------------------------ folder browser dialog
let _browseTarget = null;  // id of the input to fill
let _browseCSV = false;    // true when browsing for a CSV file (legacy calibration CSV)

async function _browseLoad(path) {
  say("browse-status", "Loading…", "info");
  try {
    const qs = new URLSearchParams();
    if (path) qs.set("path", path);
    if (_browseCSV) qs.set("files", "csv");
    const d = await api("GET", "/api/fs/list?" + qs.toString());
    $("browse-path").textContent = d.path;
    $("browse-up").disabled = !d.parent;
    $("browse-up").dataset.path = d.parent || "";

    // Drive roots (Windows only)
    if (d.drives) {
      $("browse-drives").hidden = false;
      $("browse-drives").innerHTML = d.drives.map((dr) =>
        `<button class="browse-drive" data-path="${esc(dr)}">${esc(dr)}</button>`).join("");
      for (const b of $("browse-drives").querySelectorAll(".browse-drive")) b.onclick = () => _browseLoad(b.dataset.path);
    } else { $("browse-drives").hidden = true; }

    // Subfolders
    $("browse-list").innerHTML = d.subfolders.length
      ? d.subfolders.map((f) =>
          `<li><button class="browse-item${f.is_database ? " browse-db" : ""}" data-path="${esc(f.path)}">${esc(f.name)}/</button></li>`
        ).join("")
      : "<li><i style='padding:4px 14px;font-size:12px;color:#888'>no subfolders</i></li>";
    for (const b of $("browse-list").querySelectorAll(".browse-item")) b.onclick = () => _browseLoad(b.dataset.path);

    // CSV files (only shown when browsing for a CSV file)
    if (d.csv_files !== undefined) {
      $("browse-csv-section").hidden = false;
      $("browse-csv-list").innerHTML = d.csv_files.length
        ? d.csv_files.map((f) =>
            `<li><button class="browse-csv-item" data-path="${esc(f.path)}">${esc(f.name)}</button></li>`
          ).join("")
        : "<li><i style='padding:4px 14px;font-size:12px;color:#888'>no CSV files here</i></li>";
      for (const b of $("browse-csv-list").querySelectorAll(".browse-csv-item")) b.onclick = () => {
        if (_browseTarget) $(_browseTarget).value = b.dataset.path;
        $("browse-dialog").close();
      };
    } else { $("browse-csv-section").hidden = true; }

    say("browse-status", "");
  } catch (e) { say("browse-status", e.message, "err"); }
}

function openBrowse(inputId, csv = false) {
  _browseTarget = inputId;
  _browseCSV = csv;
  $("browse-choose").hidden = csv;
  $("browse-dialog").showModal();
  _browseLoad($(inputId).value.trim() || null);
}

$("browse-up").onclick = () => _browseLoad($("browse-up").dataset.path || null);
$("browse-cancel").onclick = () => $("browse-dialog").close();
$("browse-choose").onclick = () => {
  if (_browseTarget) $(_browseTarget).value = $("browse-path").textContent;
  $("browse-dialog").close();
};
$("browse-dbroot").onclick = () => openBrowse("dbroot");
$("browse-remap-root").onclick = () => openBrowse("remap-root");
$("browse-scan-raw").onclick = () => openBrowse("scan-raw");
$("browse-scan-legacy").onclick = () => openBrowse("scan-legacy");
$("browse-scan-legacy-cal").onclick = () => openBrowse("scan-legacy-cal", true);
$("browse-an-export-dest").onclick = () => openBrowse("an-export-dest");

// ------------------------------------------------------------------ router
async function render() {
  const { view, params } = route();
  for (const v of ["settings", "import", "calibration", "processing", "trace", "analysis"]) $("view-" + v).hidden = v !== view;
  for (const a of document.querySelectorAll("nav a")) a.classList.toggle("active", a.dataset.view === view);
  try {
    if (view === "settings") await showSettings();
    else if (view === "calibration") await showCalibration(params);
    else if (view === "processing") await showProcessing(params, await loadStatus());
    else if (view === "trace") await showTrace(params);
    else if (view === "analysis") await showAnalysis(params, await loadStatus());
    else await showImport(params);
  } catch (e) { say({ settings: "settings-status", calibration: "cal-status", processing: "pr-status", trace: "tv-status", analysis: "an-status" }[view] || "import-status", e.message, "err"); }
  document.body.dataset.ready = "1";
}
wireProcessing(); wireTrace(); wireAnalysis();
window.addEventListener("hashchange", render);
render();
