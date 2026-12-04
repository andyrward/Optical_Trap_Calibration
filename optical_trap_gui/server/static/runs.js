// Trace viewer, processing screen, versions and per-cycle overrides (PR 8). Every number shown comes from a JSON route
// that calls the library (StagingImport, Session, core.traces, core.refit); nothing is detected or fitted here.
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v, d = 4) => (v === null || v === undefined || v === "") ? "" : (typeof v === "number" ? (Math.abs(v) >= 1e4 || (Math.abs(v) < 1e-2 && v !== 0) ? v.toExponential(d - 1) : +v.toPrecision(d)) : String(v));
const enc = encodeURIComponent;
async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error((data && data.error) || `${r.status} ${r.statusText}`);
  return data;
}
function say(id, msg, kind = "info") { const el = $(id); if (el) { el.textContent = msg || ""; el.className = "status " + kind; } }
function setHash(view, params) {
  const q = new URLSearchParams(Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== ""))).toString();
  history.replaceState(null, "", `#/${view}${q ? "?" + q : ""}`);
}
const PLOT_CFG = { responsive: true, displaylogo: false };
const isEvent = (r) => r.event === true || r.event === "True";
const label = (r) => isEvent(r) ? "event" : (r.already_open === true || r.already_open === "True") ? "already_open" : "no_event";

export function traceLink(p) { return "#/trace?" + new URLSearchParams(Object.fromEntries(Object.entries(p).filter(([, v]) => v !== undefined && v !== null && v !== ""))).toString(); }

// ================================================================== processing screen
const pr = { session: null, importId: null, settings: null, defaults: null, items: [] };

export async function showProcessing(params, status) {
  if (!status.exists) { say("pr-status", "Open or create a database in Settings first.", "err"); return; }
  const ss = status.sessions || [];
  $("pr-session").innerHTML = `<option value="">(none)</option>` + ss.map((s) => `<option>${esc(s)}</option>`).join("");
  const imps = await api("GET", "/api/imports");
  $("pr-import").innerHTML = `<option value="">(choose)</option>` + imps.map((i) => `<option value="${esc(i.import_id)}">${esc(i.import_id)} · ${esc(i.session)}</option>`).join("");
  pr.session = params.get("session") || pr.session || ss[0] || null;
  pr.importId = params.get("import") || pr.importId || null;
  $("pr-session").value = pr.session || "";
  $("pr-import").value = pr.importId || "";
  await renderSession();
  await renderImport();
  say("pr-status", "Choose the runs and the settings yourself; the library only offers defaults. Each bead uses only its own calibration.", "info");
}

async function renderSession() {
  setHash("processing", { session: pr.session, import: pr.importId });
  $("pr-versions").innerHTML = ""; $("pr-runs").innerHTML = ""; $("pr-runs-version").textContent = "";
  if (!pr.session) return;
  const vs = await api("GET", `/api/sessions/${enc(pr.session)}/versions`);
  $("pr-versions").innerHTML = "<thead><tr><th>version</th><th>created (UTC)</th><th>source</th><th>runs added</th><th>runs replaced</th><th>carried from</th><th>verified</th><th></th></tr></thead><tbody>" +
    vs.map((v) => `<tr><td>${esc(v.version)}${v.active ? " <b>(active)</b>" : ""}</td><td>${esc((v.created || "").replace("T", " ").slice(0, 19))}</td><td>${esc(v.source || "")}</td>` +
      `<td>${esc((v.runs_added || []).join(", "))}</td><td>${esc((v.runs_replaced || []).join(", "))}</td><td>${esc(v.carried_forward_from || "")}</td><td>${v.verified ? "yes" : "<span class='flag'>NO</span>"}</td>` +
      `<td>${v.active ? "" : `<button data-v="${esc(v.version)}">make active</button>`}</td></tr>`).join("") + "</tbody>";
  for (const b of $("pr-versions").querySelectorAll("button[data-v]")) b.onclick = async () => {
    try { await api("POST", `/api/sessions/${enc(pr.session)}/versions/active`, { version: b.dataset.v }); say("pr-versions-status", `Active version is now ${b.dataset.v}. Nothing inside any version changed.`, "ok"); await renderSession(); }
    catch (e) { say("pr-versions-status", e.message, "err"); }
  };
  if (!vs.length) { say("pr-versions-status", "No processing version yet. Process and commit runs to create v001.", "info"); return; }
  const rs = await api("GET", `/api/sessions/${enc(pr.session)}/runs`);
  $("pr-runs-version").textContent = rs.version;
  $("pr-runs").innerHTML = "<thead><tr><th>bead</th><th>tether</th><th>run</th><th>type</th><th>cycles</th><th>events</th><th>cal flag</th><th></th></tr></thead><tbody>" +
    rs.runs.map((r) => `<tr><td>${esc(r.bead)}</td><td>${esc(r.tether)}</td><td>${esc(r.run)}</td><td>${esc(r.experiment_type || [r.run_type, r.run_subtype].filter(Boolean).join("/"))}</td>` +
      `<td class="num">${r.n_cycles}</td><td class="num">${r.n_events}</td><td class="${r.cal_flag ? "flag" : ""}">${esc(r.cal_flag || "")}</td>` +
      `<td>${r.has_fe ? `<a href="${traceLink({ session: pr.session, version: rs.version, bead: r.bead, run: r.run })}">open traces</a>` : ""}</td></tr>`).join("") + "</tbody>";
}

function settingsForm(rec, defaults) {
  pr.settings = rec; pr.defaults = defaults;
  $("pr-settings").innerHTML = Object.entries(rec).map(([k, v]) => {
    const json = (v !== null && typeof v === "object");
    const val = json ? JSON.stringify(v) : (v === null ? "" : String(v));
    const def = defaults[k]; const dval = (def !== null && typeof def === "object") ? JSON.stringify(def) : (def === null ? "" : String(def));
    return `<label title="default: ${esc(dval || "none")}">${esc(k)}<input data-k="${esc(k)}" data-json="${json ? 1 : 0}" value="${esc(val)}" class="${val !== dval ? "changed" : ""}"></label>`;
  }).join("");
}
function readSettings() {
  const out = {};
  for (const inp of $("pr-settings").querySelectorAll("input[data-k]")) {
    const k = inp.dataset.k, raw = inp.value.trim();
    if (inp.dataset.json === "1") out[k] = raw ? JSON.parse(raw) : [];
    else if (raw === "") out[k] = null;
    else out[k] = isNaN(Number(raw)) ? raw : Number(raw);
  }
  return out;
}

async function renderImport() {
  setHash("processing", { session: pr.session, import: pr.importId });
  $("pr-import-pane").hidden = !pr.importId;
  if (!pr.importId) return;
  $("pr-import-id").textContent = pr.importId;
  const st = await api("GET", `/api/imports/${enc(pr.importId)}/settings`);
  settingsForm(st.settings, st.defaults);
  const d = await api("GET", `/api/imports/${enc(pr.importId)}`);
  pr.items = d.items.filter((i) => i.kind === "run");
  $("pr-items").innerHTML = "<thead><tr><th></th><th>item</th><th>type</th><th>status</th><th>proposal</th><th></th></tr></thead><tbody>" +
    pr.items.map((i) => { const p = i.payload || {}; const ok = p.kind === "raw_run";
      return `<tr><td><input type="checkbox" data-i="${esc(i.id)}"${i.committed ? " disabled" : ""}></td><td>${esc(i.id)}</td><td>${esc([i.run_type || i.suggested_type, i.run_subtype || i.suggested_subtype].filter(Boolean).join("/"))}</td>` +
        `<td><span class="st st-${esc(i.status)}">${esc(i.status)}</span>${i.committed ? " committed" : ""}</td><td>${esc(p.detail || "")}</td>` +
        `<td>${ok ? `<a href="${traceLink({ import: pr.importId, item: i.id })}">open traces</a>` : ""}</td></tr>`; }).join("") + "</tbody>";
}
const selected = () => [...$("pr-items").querySelectorAll("input[data-i]:checked")].map((x) => x.dataset.i);

export function wireProcessing() {
  $("pr-session").onchange = async (e) => { pr.session = e.target.value || null; await renderSession(); };
  $("pr-import").onchange = async (e) => { pr.importId = e.target.value || null; await renderImport(); };
  $("pr-reprocess").onclick = async () => {
    if (!pr.session) { say("pr-status", "Choose a session first.", "err"); return; }
    try { const r = await api("POST", `/api/sessions/${enc(pr.session)}/reprocess`, {});
      pr.importId = r.import_id; say("pr-status", `New staging import ${r.import_id} of ${pr.session}'s raw folder, starting from the active version's settings. Change settings and choose runs on the right; nothing is written to the session until you commit.`, "ok");
      const imps = await api("GET", "/api/imports");
      $("pr-import").innerHTML = `<option value="">(choose)</option>` + imps.map((i) => `<option value="${esc(i.import_id)}">${esc(i.import_id)} · ${esc(i.session)}</option>`).join("");
      $("pr-import").value = pr.importId; await renderImport();
    } catch (e) { say("pr-status", e.message, "err"); }
  };
  $("pr-defaults").onclick = () => settingsForm(pr.defaults, pr.defaults);
  $("pr-save-settings").onclick = async () => {
    try { const r = await api("POST", `/api/imports/${enc(pr.importId)}/settings`, { settings: readSettings() });
      say("pr-settings-status", "Settings saved for this import. Runs processed with the old settings must be processed again.", "ok"); await renderImport(); }
    catch (e) { say("pr-settings-status", e.message, "err"); }
  };
  const each = async (action, verb) => {
    const ids = selected(); if (!ids.length) { say("pr-items-status", "Tick the runs first.", "err"); return; }
    const msgs = [];
    for (const id of ids) {
      try {
        if (action === "process") await api("POST", `/api/imports/${enc(pr.importId)}/items/preview`, { item: id });
        const it = await api("POST", `/api/imports/${enc(pr.importId)}/items/${action}`, { item: id });
        msgs.push(`${id}: ${it.status}`);
      } catch (e) { msgs.push(`${id}: ${e.message}`); }
    }
    say("pr-items-status", `${verb}: ${msgs.join(" | ")}`, msgs.some((m) => /Missing|refused|not|error|changed/i.test(m)) ? "err" : "ok");
    await renderImport();
  };
  $("pr-process").onclick = () => each("process", "Processed");
  $("pr-approve").onclick = () => each("approve", "Approved");
  $("pr-commit").onclick = async () => {
    try { const r = await api("POST", `/api/imports/${enc(pr.importId)}/commit`, {});
      say("pr-items-status", `Committed ${r.committed.length} item(s) to ${r.session}${r.version ? " as processing version " + r.version : ""}. Earlier versions are unchanged.`, "ok");
      pr.session = r.session; $("pr-session").value = r.session; await renderSession(); await renderImport(); }
    catch (e) { say("pr-items-status", e.message, "err"); }
  };
}

// ================================================================== trace viewer
const tv = { src: null, run: null, cycles: [], cycle: null, refits: {} };
const base = () => tv.src.import ? `/api/imports/${enc(tv.src.import)}` : `/api/sessions/${enc(tv.src.session)}`;
const runQ = () => tv.src.import ? `item=${enc(tv.src.item)}` : `bead=${enc(tv.src.bead)}&run=${enc(tv.src.run)}&version=${enc(tv.run.version)}`;

export async function showTrace(params) {
  const p = Object.fromEntries(params.entries());
  if (!(p.import && p.item) && !(p.session && p.bead && p.run)) {
    $("tv-body").hidden = true;
    say("tv-status", "Open a run from the Processing screen (stored runs) or the Import screen (staged runs).", "info"); return;
  }
  tv.src = p;
  const url = p.import ? `/api/imports/${enc(p.import)}/run?item=${enc(p.item)}`
    : `/api/sessions/${enc(p.session)}/run?bead=${enc(p.bead)}&run=${enc(p.run)}${p.version ? "&version=" + enc(p.version) : ""}`;
  tv.run = await api("GET", url);
  tv.src.version = tv.run.version;
  tv.cycles = tv.run.cycles || [];
  $("tv-body").hidden = false;
  say("tv-status", "", "info");
  renderHead();
  await drawRun();
  $("tv-cycle").innerHTML = tv.cycles.map((r) => `<option value="${r.cycle}">${r.cycle} · ${label(r)}</option>`).join("");
  renderCycleTable();
  renderEdits();
  $("tv-override-form").hidden = !!p.import; $("tv-staged-note").hidden = !p.import;
  const c = p.cycle !== undefined ? +p.cycle : (tv.cycles.find(isEvent) || tv.cycles[0] || {}).cycle;
  if (c !== undefined && c !== null && tv.cycles.length) await openCycle(+c);
  else say("tv-cycle-status", "This run has no puppet cycles (for example a tether-formation run); its full FE trace is shown above.", "info");
}

function renderHead() {
  const r = tv.run, cal = r.calibration || {};
  $("tv-title").textContent = `Trace viewer · ${r.session} ${r.bead} ${r.run}` + (r.source === "staging" ? ` (staged, import ${r.import_id}, ${r.status})` : ` (processing version ${r.version}${r.version === r.active_version ? ", active" : ""})`);
  $("tv-head").innerHTML = [["calibration", `${esc(cal.bead || r.bead)} ${esc(cal.cal_version || "")} · k/mW ${fmt(cal.k_per_mw_clean)}`],
    ["calibration flag", `<span class="${cal.cal_flag ? "flag" : ""}">${esc(cal.cal_flag || "none")}</span>`],
    ["type", esc(r.run_type ? [r.run_type, r.run_subtype].filter(Boolean).join("/") : (tv.cycles[0] || {}).experiment_type || "")],
    ["source", esc(r.source === "staging" ? "staged proposal (not in the store yet)" : (r.processing_source || "store"))]].map(([k, v]) => `<b>${k}</b><span>${v}</span>`).join("");
  const pv = r.provenance || {};
  const files = pv.files || {};
  const sha = pv.sha256 || pv.sources_sha256 || {};
  $("tv-prov").innerHTML = [["raw root", esc(pv.raw_root || pv.raw_dir || "")],
    ...Object.entries(files).map(([k, rel]) => [esc(k), `${esc(rel)}<br><small>sha256 ${esc(sha[rel] || "")}</small>`]),
    ["changed files", esc((pv.changed_files || []).join(", ") || "none found")],
    ["processing version", esc(pv.processing_version || "(staged)")], ["created", esc(pv.processing_created || "")],
    ["FE table", `${esc(pv.fe_table || "")} <small>${esc(pv.fe_table_sha256 || "")}</small>`],
    ["code", esc(pv.code ? JSON.stringify(pv.code) : "")], ["settings", `<small>${esc(r.settings ? JSON.stringify(r.settings) : "none recorded")}</small>`]]
    .map(([k, v]) => `<b>${k}</b><span>${v}</span>`).join("");
}

function runTraces(t) {
  const tr = [{ x: t.time_s, y: t.force_pN, name: "force (pN)", type: "scatter", mode: "lines", line: { width: 1, color: "#1f5fa8" }, yaxis: "y" },
    { x: t.time_s, y: t.extension_nm, name: "extension (nm)", type: "scatter", mode: "lines", line: { width: 1, color: "#2e8b57" }, yaxis: "y2" }];
  if (t.power_mw) tr.push({ x: t.time_s, y: t.power_mw, name: "trap power (mW)", type: "scatter", mode: "lines", line: { width: 1, color: "#c0392b" }, yaxis: "y3" });
  return tr;
}
async function drawRun(t0, t1) {
  const q = `${base()}/fe?${runQ()}&max_points=5000${t0 !== undefined ? `&t0=${t0}&t1=${t1}` : ""}`;
  const t = await api("GET", q);
  const shapes = t.cycles.map((c, i) => ({ type: "rect", xref: "x", yref: "paper", x0: c.t_start, x1: c.t_end, y0: 0, y1: 1, fillcolor: i % 2 ? "#f2f6fc" : "#ffffff", line: { width: 0 }, layer: "below" }));
  const layout = { margin: { t: 30, r: 20, l: 70, b: 40 }, title: { text: `${tv.run.run}: full FE trace${t.decimated ? " (min/max per bucket)" : ""}`, font: { size: 13 } },
    xaxis: { title: "time (s)", ...(t0 !== undefined ? { range: [t0, t1] } : {}) }, shapes, showlegend: true, legend: { orientation: "h", y: -0.12 },
    yaxis: { title: "force (pN)", domain: [0.68, 1] }, yaxis2: { title: "extension (nm)", domain: [0.34, 0.64] }, yaxis3: { title: "power (mW)", domain: [0, 0.3] } };
  await Plotly.react("tv-run", runTraces(t), layout, PLOT_CFG);
  say("tv-run-status", `${t.n_samples} valid frames in view${t.decimated ? `, drawn as ${t.n_points} points` : ""}. Zoom in to load full detail for the window.`, "info");
  const el = $("tv-run");
  if (!el._wired) {
    el._wired = true;
    el.on("plotly_relayout", (ev) => {
      if (ev["xaxis.range[0]"] !== undefined) drawRun(ev["xaxis.range[0]"], ev["xaxis.range[1]"]).catch((e) => say("tv-run-status", e.message, "err"));
      else if (ev["xaxis.autorange"]) drawRun().catch((e) => say("tv-run-status", e.message, "err"));
    });
  }
}

function effectiveRefit(cycle) {
  for (const e of (tv.run.edits || [])) {
    if (e.action === "override_event_time" && e.effective && !e.check && +e.cycle === +cycle && e.refit && e.refit.status === "ok") return e.refit;
  }
  return null;
}

async function openCycle(c) {
  tv.cycle = c; $("tv-cycle").value = String(c);
  setHash("trace", { ...tv.src, cycle: c });
  const row = tv.cycles.find((r) => +r.cycle === +c) || {};
  const lab = label(row); $("tv-label").textContent = lab + (row.experiment_type === "constant" && row.censored === true ? " · survived, no lifetime" : ""); $("tv-label").className = "badge " + lab;
  for (const tr of $("tv-cycles").querySelectorAll("tbody tr")) tr.classList.toggle("sel", +tr.dataset.c === +c);
  try {
    const [t, m] = await Promise.all([api("GET", `${base()}/fe?${runQ()}&cycle=${c}&max_points=6000`), api("GET", `${base()}/marks?${runQ()}&cycle=${c}`)]);
    const rf = effectiveRefit(c);
    drawCycle(t, m, row, rf);
    renderCall(row, m, rf);
    say("tv-cycle-status", m.windows ? (m.reproduces_stored ? "The windows drawn come from the same library code as processing and reproduce the stored rupture force" + (row.experiment_type === "dynamic" ? " and loading rate" : "") + " exactly." : "Warning: the windows drawn do not reproduce the stored values.") : (m.windows_error || (lab === "event" ? "No settings recorded for this version, so only the stored times are marked." : "")), m.windows && !m.reproduces_stored ? "err" : "info");
  } catch (e) { say("tv-cycle-status", e.message, "err"); }
}

function vline(x, color, dash, xref = "x") { return { type: "line", xref, yref: "paper", x0: x, x1: x, y0: 0, y1: 1, line: { color, width: 1.5, dash } }; }
function vrect(x0, x1, color, xref = "x") { return { type: "rect", xref, yref: "paper", x0, x1, y0: 0, y1: 1, fillcolor: color, opacity: 0.18, line: { width: 0 }, layer: "below" }; }

function drawCycle(t, m, row, rf) {
  const w = m.windows || {};
  const shapes = [];
  if (m.search_t0_s !== null) shapes.push(vrect(m.search_t0_s, m.search_t1_s, "#7fa7d9"));
  if (w.rupture_window_t0_s) shapes.push(vrect(w.rupture_window_t0_s, w.rupture_window_t1_s, "#e74c3c"));
  if (w.lr_window_t0_s) shapes.push(vrect(w.lr_window_t0_s, w.lr_window_t1_s, "#27ae60"));
  if (m.hold_start_s !== null && m.hold_start_s !== undefined) shapes.push(vline(m.hold_start_s, "#8e44ad", "dash"));
  if (m.label === "event" && m.event_time_s !== null) shapes.push(vline(m.event_time_s, "#c0392b", "solid"));
  if (rf) shapes.push(vline(rf.outputs.event_time_s, "#e67e22", "dot"));
  const ft = [{ x: t.time_s, y: t.force_pN, type: "scatter", mode: "lines", name: "force", line: { width: 1, color: "#1f5fa8" } }];
  if (w.lr_fit_slope_pn_s !== null && w.lr_fit_slope_pn_s !== undefined) ft.push({ x: [w.lr_window_t0_s, w.lr_window_t1_s], y: [w.lr_fit_intercept_pn + w.lr_fit_slope_pn_s * w.lr_window_t0_s, w.lr_fit_intercept_pn + w.lr_fit_slope_pn_s * w.lr_window_t1_s], type: "scatter", mode: "lines", name: "loading-rate fit (automatic)", line: { width: 2.5, color: "#27ae60" } });
  if (rf && rf.windows && rf.windows.lr_fit_slope_pn_s !== null) { const r = rf.windows; ft.push({ x: [r.lr_window_t0_s, r.lr_window_t1_s], y: [r.lr_fit_intercept_pn + r.lr_fit_slope_pn_s * r.lr_window_t0_s, r.lr_fit_intercept_pn + r.lr_fit_slope_pn_s * r.lr_window_t1_s], type: "scatter", mode: "lines", name: "loading-rate fit (refit)", line: { width: 2.5, color: "#e67e22", dash: "dot" } }); }
  const lay = (title, ytitle) => ({ margin: { t: 30, r: 10, l: 60, b: 40 }, title: { text: title, font: { size: 12 } }, xaxis: { title: "time (s)" }, yaxis: { title: ytitle }, shapes, showlegend: false });
  Plotly.react("tv-ft", ft, lay(`cycle ${row.cycle}: force (click to pick a new event time)`, "force (pN)"), PLOT_CFG);
  Plotly.react("tv-xt", [{ x: t.time_s, y: t.extension_nm, type: "scatter", mode: "lines", line: { width: 1, color: "#2e8b57" } }], lay(`cycle ${row.cycle}: extension`, "extension (nm, bead corrected)"), PLOT_CFG);
  const fx = [{ x: t.extension_nm, y: t.force_pN, type: "scatter", mode: "markers", marker: { size: 2, color: "#555" }, name: "FE" }];
  if (m.label === "event" && m.event_time_s !== null) { const k = nearest(t.time_s, m.event_time_s); fx.push({ x: [t.extension_nm[k]], y: [t.force_pN[k]], mode: "markers", type: "scatter", marker: { size: 11, color: "#c0392b", symbol: "triangle-down" }, name: "event" }); }
  if (rf) { const k = nearest(t.time_s, rf.outputs.event_time_s); fx.push({ x: [t.extension_nm[k]], y: [t.force_pN[k]], mode: "markers", type: "scatter", marker: { size: 11, color: "#e67e22", symbol: "triangle-down-open" }, name: "moved event" }); }
  Plotly.react("tv-fx", fx, { margin: { t: 30, r: 10, l: 60, b: 40 }, title: { text: `cycle ${row.cycle}: force against extension`, font: { size: 12 } }, xaxis: { title: "extension (nm, bead corrected)" }, yaxis: { title: "force (pN)" }, showlegend: false }, PLOT_CFG);
  const el = $("tv-ft");
  if (!el._wired) { el._wired = true; el.on("plotly_click", (ev) => { if (ev.points && ev.points.length) { $("ov-time").value = ev.points[0].x; $("ov-action").value = "override_event_time"; } }); }
}
function nearest(arr, x) { let k = 0, b = Infinity; for (let i = 0; i < arr.length; i++) { const d = Math.abs(arr[i] - x); if (d < b) { b = d; k = i; } } return k; }

function renderCall(row, m, rf) {
  const fields = [["event time (s)", "event_time_s"], ["rupture force (pN)", "rupture_force_pn"], ["loading rate (pN/s)", "loading_rate_pn_s"], ["lr_r2", "lr_r2"], ["lr window (ms)", "lr_window_ms"],
    ["lr n", "lr_n"], ["event extension (nm)", "event_extension_nm"], ["hold start (s)", "hold_start_s"], ["lifetime (s)", "lifetime_s"], ["hold mean force (pN)", "hold_mean_force_pn"], ["QC flags", "qc_flags"]];
  const o = rf ? rf.outputs : {};
  $("tv-call").innerHTML = `<thead><tr><th></th><th>automatic (stored)</th><th>${rf ? "refit (effective override)" : "refit"}</th></tr></thead><tbody>` +
    fields.filter(([, k]) => row[k] !== undefined || (rf && o[k] !== undefined)).map(([n, k]) => `<tr><td>${n}</td><td class="num">${esc(typeof row[k] === "number" ? fmt(row[k], 6) : (row[k] ?? ""))}</td><td class="num">${rf && k in o ? esc(typeof o[k] === "number" ? fmt(o[k], 6) : (o[k] ?? "")) : ""}</td></tr>`).join("") +
    `<tr><td>label</td><td>${esc(m.label)}${row.experiment_type === "constant" && row.censored === true ? " (survived, no lifetime)" : ""}</td><td>${rf ? "event (moved)" : ""}</td></tr></tbody>`;
}

function renderCycleTable() {
  const cols = [["cycle", "cycle"], ["label", null], ["event t (s)", "event_time_s"], ["F rup (pN)", "rupture_force_pn"], ["LR (pN/s)", "loading_rate_pn_s"], ["lr_r2", "lr_r2"],
    ["hold start (s)", "hold_start_s"], ["lifetime (s)", "lifetime_s"], ["cal flag", "cal_flag"], ["QC flags", "qc_flags"]];
  $("tv-cycles").innerHTML = `<thead><tr>${cols.map(([n]) => `<th>${n}</th>`).join("")}<th></th></tr></thead><tbody>` +
    tv.cycles.map((r) => `<tr data-c="${r.cycle}">${cols.map(([n, k]) => k === null ? `<td>${label(r)}${r.experiment_type === "constant" && r.censored === true ? " (survived)" : ""}</td>` : `<td class="${k === "cal_flag" && r[k] ? "flag" : ""}">${esc(typeof r[k] === "number" ? fmt(r[k], 5) : (r[k] ?? ""))}</td>`).join("")}` +
      `<td><a href="#" data-raw="${r.cycle}">show raw trace</a></td></tr>`).join("") + "</tbody>";
  for (const tr of $("tv-cycles").querySelectorAll("tbody tr")) tr.onclick = (e) => { if (e.target.dataset.raw !== undefined) { e.preventDefault(); showRaw(+e.target.dataset.raw); } else openCycle(+tr.dataset.c); };
}

async function showRaw(c) {
  await openCycle(c);
  $("tv-raw-d").open = true;
  say("tv-raw-status", "Loading the raw file…", "info");
  try {
    const t = await api("GET", tv.src.import ? `/api/imports/${enc(tv.src.import)}/trace?item=${enc(tv.src.item)}` : `/api/sessions/${enc(tv.src.session)}/raw-trace?bead=${enc(tv.src.bead)}&run=${enc(tv.src.run)}`);
    const row = tv.cycles.find((r) => +r.cycle === +c) || {};
    const data = [{ x: t.time_s, y: t.track1_nm, name: "track-1 position (nm)", type: "scatter", mode: "lines", line: { width: 1, color: "#23395b" } }];
    const layout = { margin: { t: 30, r: 60, l: 60, b: 40 }, title: { text: `${t.file}: raw trace (cycle ${c} highlighted)`, font: { size: 13 } }, xaxis: { title: "time (s)" }, yaxis: { title: "track-1 position (nm)" }, legend: { orientation: "h", y: -0.2 } };
    if (t.power_mw) { data.push({ x: t.time_s, y: t.power_mw, name: "trap power (mW)", yaxis: "y2", type: "scatter", mode: "lines", line: { width: 1, color: "#c0392b" } }); layout.yaxis2 = { title: "power (mW)", overlaying: "y", side: "right" }; }
    const bounds = (await api("GET", `${base()}/fe?${runQ()}&cycle=${c}&max_points=10`)).cycles.find((b) => +b.cycle === +c);
    if (bounds) { layout.shapes = [vrect(bounds.t_start, bounds.t_end, "#f5b041")]; layout.xaxis.range = [bounds.t_start - 1, bounds.t_end + 1]; }
    await Plotly.react("tv-raw", data, layout, PLOT_CFG);
    say("tv-raw-status", `${t.n_samples} frames in ${t.file}; the raw file was checked against its recorded SHA-256 before reading.${row.event_time_s ? "" : ""}`, "ok");
    $("tv-raw-d").scrollIntoView({ behavior: "smooth" });
  } catch (e) { say("tv-raw-status", e.message, "err"); }
}

function renderEdits() {
  const es = tv.run.edits || [];
  $("tv-edits").innerHTML = es.length ? "<thead><tr><th>id</th><th>action</th><th>cycle</th><th>reason</th><th>version</th><th>state</th><th>refit</th><th></th></tr></thead><tbody>" +
    es.map((e) => { const st = e.undone ? "undone" : e.check ? `check: made on ${e.processing_version}` : "effective";
      const rf = e.refit ? (e.refit.status === "ok" ? `F ${fmt(e.refit.outputs.rupture_force_pn)} pN${e.refit.outputs.loading_rate_pn_s != null ? `, LR ${fmt(e.refit.outputs.loading_rate_pn_s)} pN/s` : ""}${e.refit.outputs.lifetime_s != null ? `, lifetime ${fmt(e.refit.outputs.lifetime_s)} s` : ""}` : `unavailable: ${e.refit.reason}`) : "";
      return `<tr class="${e.undone ? "undone" : e.check ? "check" : ""}"><td>${e.edit_id}</td><td>${esc(e.action)}</td><td>${esc(e.cycle ?? "")}</td><td>${esc(e.reason)}</td><td>${esc(e.processing_version || "")}</td><td>${esc(st)}</td><td>${esc(rf)}</td>` +
        `<td>${e.undone ? "" : `<button data-u="${e.edit_id}">undo</button>`}</td></tr>`; }).join("") + "</tbody>" : "";
  for (const b of $("tv-edits").querySelectorAll("button[data-u]")) b.onclick = async () => {
    try { await api("POST", `/api/sessions/${enc(tv.src.session)}/edits/${b.dataset.u}/undo`, { reason: $("ov-reason").value });
      say("ov-status", `Edit ${b.dataset.u} undone. The history keeps both records.`, "ok"); await reloadRun(); }
    catch (e) { say("ov-status", e.message, "err"); }
  };
}
async function reloadRun() {
  tv.run = await api("GET", `/api/sessions/${enc(tv.src.session)}/run?bead=${enc(tv.src.bead)}&run=${enc(tv.src.run)}&version=${enc(tv.run.version)}`);
  tv.cycles = tv.run.cycles || []; renderEdits(); renderCycleTable(); if (tv.cycle !== null) await openCycle(tv.cycle);
}

export function wireTrace() {
  $("tv-cycle").onchange = (e) => openCycle(+e.target.value);
  $("tv-prev").onclick = () => { const i = tv.cycles.findIndex((r) => +r.cycle === +tv.cycle); if (i > 0) openCycle(+tv.cycles[i - 1].cycle); };
  $("tv-next").onclick = () => { const i = tv.cycles.findIndex((r) => +r.cycle === +tv.cycle); if (i >= 0 && i < tv.cycles.length - 1) openCycle(+tv.cycles[i + 1].cycle); };
  $("ov-record").onclick = async () => {
    const row = tv.cycles.find((r) => +r.cycle === +tv.cycle) || {};
    const action = $("ov-action").value;
    const body = { action, reason: $("ov-reason").value, bead: tv.src.bead, processing_version: tv.run.version };
    if (action !== "flag_calibration") { body.tether = row.tether || tv.run.tether; body.run = tv.src.run; }
    if (!["flag_calibration", "exclude_run"].includes(action)) body.cycle = tv.cycle;
    if (["exclude_event", "override_event_time"].includes(action)) body.event_id = tv.cycle;  // one event per cycle: event_id is the cycle number
    if (action === "override_event_time") { body.new_value = { event_time_s: Number($("ov-time").value) }; body.old_value = { event_time_s: row.event_time_s ?? null }; }
    try { const r = await api("POST", `/api/sessions/${enc(tv.src.session)}/edits`, body);
      say("ov-status", `Recorded edit ${r.edit.edit_id} (${action}).` + (r.refit ? (r.refit.status === "ok" ? ` Refit: rupture force ${fmt(r.refit.outputs.rupture_force_pn)} pN${r.refit.outputs.loading_rate_pn_s != null ? `, loading rate ${fmt(r.refit.outputs.loading_rate_pn_s)} pN/s` : ""}.` : ` Refit unavailable: ${r.refit.reason}.`) : "") + " The stored automatic result is unchanged.", "ok");
      await reloadRun(); }
    catch (e) { say("ov-status", e.message, "err"); }
  };
}
