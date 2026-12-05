// Analysis workspace (PR 9). The selection is built here from Andrew's choices and sent as is; every number drawn
// (events, KDE, F*, Bell-Evans fit and its band, lifetime transform, lifetimes) comes from the library through
// /api/analysis/*. Nothing is estimated in the browser.
import { traceLink } from "./runs.js";

const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v, d = 4) => (v === null || v === undefined || v === "") ? "" : (typeof v === "number" ? (Number.isInteger(v) ? String(v) : Math.abs(v) >= 1e4 || (Math.abs(v) < 1e-2 && v !== 0) ? v.toExponential(d - 1) : +v.toPrecision(d)) : String(v));
const enc = encodeURIComponent;
async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error((data && data.error) || `${r.status} ${r.statusText}`);
  return data;
}
function say(msg, kind = "info") { const el = $("an-status"); el.textContent = msg || ""; el.className = "status " + kind; }
const PLOT_CFG = { responsive: true, displaylogo: false };
const PALETTE = ["#1f5fa8", "#d35400", "#27ae60", "#8e44ad", "#c0392b", "#16a085", "#7f8c8d", "#b7950b", "#2c3e50", "#e84393"];

// Numeric and choice options of a Selection; blank = not stated (the library then uses its own field default, shown
// in the result record). The two flag choices have no default and must be chosen.
const OPTIONS = [
  ["include_cal_flagged", "Include calibration-flagged rows", "choice"],
  ["include_qc_flagged", "Include QC-flagged rows", "choice"],
  ["apply_edits", "Apply edits (exclusions, refits)", "choice"],
  ["min_dz_nm", "Minimum extension jump Δz (nm; none = no minimum)", "num"],
  ["min_pre_event_extension_nm", "Minimum pre-event extension (nm)", "num"],
  ["bin_width_pn", "Bin width ΔF (pN)", "num"],
  ["min_n_fit", "Minimum events per fitted group", "int"],
  ["weighted_fit", "Weighted Bell–Evans fit", "choice"],
  ["kbt_pn_nm", "kBT (pN nm)", "num"],
  ["replicate_min_n_kde", "Minimum events for a replicate F*", "int"],
  ["input_sig_digits", "Input rounding (significant digits; none = full precision)", "int"],
  ["hold_force_bin_pn", "Hold-force bin width (pN; none = no bins)", "num"],
  ["replicate_label", "Pooling (what is a replicate)", "pool"],
];

const st = { sessions: [], versions: {}, inventory: [], groups: [], last: null, figOpts: {} };

// ------------------------------------------------------------------ form
function optionsForm() {
  $("an-options").innerHTML = OPTIONS.map(([k, label, kind]) => {
    if (kind === "choice") return `<label>${esc(label)}<select data-k="${k}"><option value="">choose…</option><option value="true">yes</option><option value="false">no</option></select></label>`;
    if (kind === "pool") return `<label>${esc(label)}<select data-k="${k}"><option value="">choose…</option><option value="session_bead_tether">session + bead + tether</option><option value="bead_tether">bead + tether (pools a bead name across sessions)</option></select></label>`;
    return `<label>${esc(label)}<input data-k="${k}" size="8"></label>`;
  }).join("");
}
function setOption(k, v) {
  const el = $("an-options").querySelector(`[data-k="${k}"]`);
  if (!el) return;
  el.value = v === undefined ? "" : (v === null ? (el.tagName === "INPUT" ? "none" : "") : String(v));
}
function readOptions() {
  const out = {};
  for (const [k, label, kind] of OPTIONS) {
    const v = $("an-options").querySelector(`[data-k="${k}"]`).value.trim();
    if (v === "") continue;  // not stated
    if (kind === "choice") out[k] = v === "true";
    else if (kind === "pool") out[k] = v;
    else if (v.toLowerCase() === "none") out[k] = null;
    else {
      const n = Number(v);  // refuse text, NaN and Infinity here rather than send them (JSON would turn them into null)
      if (!Number.isFinite(n) || (kind === "int" && !Number.isInteger(n))) throw new Error(`${label}: "${v}" is not ${kind === "int" ? "a whole number" : "a number"} (or none).`);
      out[k] = n;
    }
  }
  return out;
}
function chosenSessions() {
  const out = {};
  for (const tr of $("an-sessions").querySelectorAll("tbody tr")) {
    if (tr.querySelector("input").checked) out[tr.dataset.s] = tr.querySelector("select").value;
  }
  return out;
}
function groupsTable() {
  $("an-groups").innerHTML = "<thead><tr><th>label</th><th>rates</th><th>sessions</th><th>beads</th><th>tethers</th><th></th></tr></thead><tbody>" +
    st.groups.map((g, i) => `<tr data-i="${i}">${["label", "rates", "sessions", "beads", "tethers"].map((k) =>
      `<td><input data-k="${k}" size="${k === "label" ? 10 : 12}" value="${esc(Array.isArray(g[k]) ? g[k].join(", ") : (g[k] ?? ""))}"></td>`).join("")}<td><button data-del="${i}">remove</button></td></tr>`).join("") + "</tbody>";
  for (const b of $("an-groups").querySelectorAll("button[data-del]")) b.onclick = () => { readGroups(); st.groups.splice(+b.dataset.del, 1); groupsTable(); };
}
function readGroups() {
  const list = (v) => v.split(",").map((x) => x.trim()).filter(Boolean);
  st.groups = [...$("an-groups").querySelectorAll("tbody tr")].map((tr) => {
    const g = {}; for (const inp of tr.querySelectorAll("input")) g[inp.dataset.k] = inp.value.trim();
    const label = /^\d+$/.test(g.label) ? parseInt(g.label, 10) : g.label;
    return { label, rates: list(g.rates).map((r) => parseInt(r, 10)), sessions: g.sessions ? list(g.sessions) : null,
             beads: g.beads ? list(g.beads) : null, tethers: g.tethers ? list(g.tethers) : null };
  });
  return st.groups;
}
function buildSelection() {
  const sel = { sessions: chosenSessions(), experiment_types: ["dynamic", "constant"].filter((t) => $("an-type-" + t).checked) };
  if ($("an-groups").querySelector("tbody tr") || st.groups.length) sel.rate_groups = readGroups();
  else if (!sel.experiment_types.includes("dynamic")) sel.rate_groups = [];
  Object.assign(sel, readOptions());
  const runs = [...$("an-runs").querySelectorAll("input[data-run]")];
  if (runs.length && runs.some((x) => !x.checked)) sel.runs = runs.filter((x) => x.checked).map((x) => JSON.parse(x.dataset.run));
  const pools = $("an-pools").value.trim();
  if (pools) sel.replicate_pools = JSON.parse(pools);
  if (st.replicates) sel.replicates = st.replicates;  // kept from a loaded preset or offered selection; not edited here
  const name = $("an-name").value.trim();
  if (name) sel.name = name;
  return sel;
}
function fillFromSelection(sel) {
  const ss = sel.sessions || {};
  for (const tr of $("an-sessions").querySelectorAll("tbody tr")) {
    const on = tr.dataset.s in ss; tr.querySelector("input").checked = on;
    if (on) tr.querySelector("select").value = ss[tr.dataset.s];
  }
  for (const t of ["dynamic", "constant"]) $("an-type-" + t).checked = (sel.experiment_types || []).includes(t);
  for (const [k] of OPTIONS) if (k in sel) setOption(k, sel[k]);
  st.groups = (sel.rate_groups || []).map((g) => ({ ...g })); groupsTable();
  $("an-pools").value = sel.replicate_pools ? JSON.stringify(sel.replicate_pools) : "";
  st.replicates = sel.replicates || null;
  if (sel.name) $("an-name").value = sel.name;
  if (sel.runs) { for (const x of $("an-runs").querySelectorAll("input[data-run]")) x.checked = sel.runs.some((r) => JSON.stringify(r) === x.dataset.run); }
}

async function loadInventory() {
  const s = chosenSessions();
  if (!Object.keys(s).length) { say("Tick at least one session first.", "err"); return; }
  st.inventory = await api("POST", "/api/analysis/inventory", { sessions: s });
  $("an-inventory-box").hidden = false;
  $("an-runs").innerHTML = "<thead><tr><th></th><th>session</th><th>version</th><th>bead</th><th>tether</th><th>run</th><th>type</th><th>rates</th><th>cycles</th><th>events</th><th>dyn. events</th><th>lifetimes</th><th>cal-flagged</th><th>QC-flagged</th><th>edits (refits)</th></tr></thead><tbody>" +
    st.inventory.map((r) => `<tr><td><input type="checkbox" checked data-run='${esc(JSON.stringify([r.session, r.bead, r.tether, r.run]))}'></td><td>${esc(r.session)}</td><td>${esc(r.processing_version)}</td><td>${esc(r.bead)}</td><td>${esc(r.tether)}</td><td>${esc(r.run)}</td><td>${esc(r.experiment_type)}</td><td>${esc(r.rates.join(", "))}</td>` +
      `<td class="num">${r.n_cycles}</td><td class="num">${r.n_events}</td><td class="num">${r.n_dynamic_events}</td><td class="num">${r.n_lifetimes}</td><td class="num ${r.n_cal_flagged ? "flag" : ""}">${r.n_cal_flagged}</td><td class="num">${r.n_qc_flagged}</td><td class="num">${r.n_edits} (${r.n_refits})</td></tr>`).join("") + "</tbody>";
}

// ------------------------------------------------------------------ figures
function colourKey(p, key) { return key === "group" ? p.group : p[key]; }
function colourMap(vals) { const u = [...new Set(vals.map(String))]; return Object.fromEntries(u.map((v, i) => [v, PALETTE[i % PALETTE.length]])); }
const isLogAxis = (fig, ax) => (fig === "fig3" && ax === "x") || (fig === "fig4" && ax === "y");
// Log axes: decade ticks labelled 10ⁿ and unlabelled minor ticks at 2–9 × 10ⁿ. The automatic range covers the data
// markers (not the whole model curve), padded by a fraction of a decade; Apply sets it explicitly.
function logAxis(base, values) {
  const v = values.filter((x) => typeof x === "number" && x > 0 && isFinite(x));
  const ax = { ...base, type: "log", ticks: "outside" };
  if (!v.length) return ax;
  const lo = Math.log10(Math.min(...v)) - 0.25, hi = Math.log10(Math.max(...v)) + 0.25;
  const n0 = Math.floor(lo), n1 = Math.ceil(hi), step = Math.max(1, Math.ceil((n1 - n0) / 10));
  const decades = []; for (let n = n0; n <= n1; n += step) decades.push(n);
  const sup = (n) => String(n).split("").map((c) => "⁰¹²³⁴⁵⁶⁷⁸⁹"["0123456789".indexOf(c)] ?? (c === "-" ? "⁻" : c)).join("");
  ax.tickmode = "array"; ax.tickvals = decades.map((n) => 10 ** n); ax.ticktext = decades.map((n) => "10" + sup(n));
  if (step === 1 && n1 - n0 <= 8) {
    const minor = []; for (let n = n0; n < n1; n++) for (let k = 2; k <= 9; k++) minor.push(k * 10 ** n);
    ax.minor = { tickmode: "array", tickvals: minor, ticks: "outside", ticklen: 4, showgrid: false };
  }
  ax.range = [lo, hi]; ax.autorange = false;
  return ax;
}

function axisApply(fig, layout, axes) {
  const o = st.figOpts[fig] || {};
  for (const [ax, keys] of Object.entries(axes)) {
    for (const k of keys) {
      const a = layout[k] = layout[k] || {};
      const lo = o[ax + "min"], hi = o[ax + "max"], lab = o[ax + "label"];
      if (lab) a.title = { text: lab };
      if (lo !== undefined && lo !== "" && hi !== undefined && hi !== "") {
        if (!(isFinite(+lo) && isFinite(+hi))) continue;
        if (isLogAxis(fig, ax) && !(+lo > 0 && +hi > 0 && +lo < +hi)) continue;  // a log axis needs positive limits; keep auto
        if (isLogAxis(fig, ax)) {
          Object.assign(a, logAxis({ title: a.title }, [+lo, +hi]));
          a.range = [Math.log10(+lo), Math.log10(+hi)];
        } else a.range = [+lo, +hi];
        a.autorange = false;
      }
    }
  }
  return layout;
}
function baseLayout(title) {
  const fs = +$("an-fsize").value || 12;
  return { margin: { t: 36, r: 20, l: 70, b: 56 }, font: { size: fs }, title: { text: title, font: { size: fs + 1 } }, legend: { orientation: "h", y: -0.18 }, hovermode: "closest" };
}
function linkOf(p) { return traceLink({ session: p.session, version: p.processing_version, bead: p.bead, run: p.run, cycle: p.cycle }); }

function drawFig1(s, el, pooling) {
  const key = $("an-colour").value, ms = +$("an-msize").value || 7, pts = s.points;
  const cm = colourMap(pts.map((p) => colourKey(p, key)));
  const traces = [];
  for (const [v, c] of Object.entries(cm)) {
    const sub = pts.filter((p) => String(colourKey(p, key)) === v);
    traces.push({ type: "scatter", mode: "markers", name: `${key} ${v}`, x: sub.map((p) => p.loading_rate_pn_s), y: sub.map((p) => p.rupture_force_pn),
      customdata: sub.map(linkOf), text: sub.map((p) => `${p.session} ${p.bead} ${p.run} cycle ${p.cycle}${p.cal_flag ? " · cal flag" : ""}${p.qc_flags ? " · " + p.qc_flags : ""}${p.refit_edit_id ? " · refit (edit " + p.refit_edit_id + ")" : ""}`),
      hovertemplate: "%{text}<br>LR %{x:.4g} pN/s, F %{y:.4g} pN<extra></extra>",
      marker: { size: ms, color: c, symbol: sub.map((p) => p.cal_flag ? "x" : (p.qc_flags ? "circle-open" : "circle")), line: { width: 1, color: c } } });
  }
  traces.push({ type: "scatter", mode: "markers", name: "group median", x: s.medians.map((m) => m.median_lr), y: s.medians.map((m) => m.median_F),
    marker: { size: ms + 5, symbol: "diamond-open", color: "#000", line: { width: 2 } }, hovertemplate: "group median<extra></extra>" });
  const layout = axisApply("fig1", { ...baseLayout(`Rupture force against loading rate (${pooling})`), xaxis: { title: { text: "measured loading rate (pN/s)" } }, yaxis: { title: { text: "rupture force (pN)" } } }, { x: ["xaxis"], y: ["yaxis"] });
  return Plotly.react(el, traces, layout, PLOT_CFG).then(() => pts.length);
}
function drawFig2(s, el) {
  const P = s.panels, n = P.length, cols = n > 1 ? 2 : 1, rows = Math.max(1, Math.ceil(n / cols));
  const traces = [], layout = { ...baseLayout("Rupture-force histograms with kernel density estimates"), showlegend: false, grid: { rows, columns: cols, pattern: "independent" }, annotations: [] };
  let npts = 0;
  P.forEach((p, i) => {
    const ax = i === 0 ? "" : String(i + 1);
    traces.push({ type: "bar", xaxis: "x" + ax, yaxis: "y" + ax, x: p.bars.map((b) => b.bin_centre_pn), y: p.bars.map((b) => b.density_per_pn), width: p.bars.map((b) => b.bin_width_pn * 0.95), marker: { color: "#9bb8e0" }, name: `group ${p.group}`, hovertemplate: "F %{x} pN: %{y:.3g} /pN<extra></extra>" });
    traces.push({ type: "scatter", mode: "lines", xaxis: "x" + ax, yaxis: "y" + ax, x: p.kde.force_pn, y: p.kde.density_per_pn, line: { color: "#1f3f6e", width: 2 }, hoverinfo: "skip" });
    const ymax = Math.max(0, ...p.kde.density_per_pn, ...p.bars.map((b) => b.density_per_pn));
    traces.push({ type: "scatter", mode: "lines+markers", xaxis: "x" + ax, yaxis: "y" + ax, x: [p.fstar, p.fstar], y: [0, ymax], line: { color: "#c0392b", dash: "dash" }, marker: { symbol: ["circle", "star"], size: [1, 12], color: "#c0392b" }, hovertemplate: `F* ${fmt(p.fstar)} pN<extra></extra>` });
    npts += p.bars.length;
    layout["xaxis" + ax] = { title: { text: i >= n - cols ? "rupture force (pN)" : "" } };
    layout["yaxis" + ax] = { title: { text: i % cols === 0 ? "density (1/pN)" : "" } };
    layout.annotations.push({ text: `group ${esc(p.group)}: n = ${p.n}, F* = ${fmt(p.fstar)} ± ${fmt(p.bandwidth, 3)} pN${p.used ? "" : " (not fitted)"}`, xref: `x${ax} domain`, yref: `y${ax} domain`, x: 0.5, y: 1.08, showarrow: false, font: { size: (+$("an-fsize").value || 12) - 1 } });
  });
  const xs = Object.keys(layout).filter((k) => k.startsWith("xaxis")), ys = Object.keys(layout).filter((k) => k.startsWith("yaxis"));
  axisApply("fig2", layout, { x: xs, y: ys });
  return Plotly.react(el, traces, layout, PLOT_CFG).then(() => npts);
}
function drawFig3(s, el) {
  const ms = +$("an-msize").value || 7, G = s.groups, cm = colourMap(G.map((g) => g.group));
  const traces = G.map((g) => ({ type: "scatter", mode: "markers", name: `group ${g.group} (n = ${g.n})${g.used ? "" : ", not fitted"}`, x: [g.median_lr], y: [g.fstar],
    error_y: { type: "data", array: [g.bandwidth], visible: true, color: cm[g.group] }, error_x: { type: "data", symmetric: false, array: [g.lr_q3 - g.median_lr], arrayminus: [g.median_lr - g.lr_q1], visible: true, color: cm[g.group] },
    marker: { size: ms + 3, color: cm[g.group], symbol: g.used ? "circle" : "circle-open" }, hovertemplate: `F* %{y:.4g} pN at %{x:.4g} pN/s<extra>group ${esc(g.group)}</extra>` }));
  if (s.curve) {
    traces.push({ type: "scatter", mode: "lines", name: "Bell–Evans fit", x: s.curve.loading_rate_pn_s, y: s.curve.force_pn, line: { color: "#000", width: 2 } });
    traces.push({ type: "scatter", mode: "lines", name: "±1 SE", x: s.curve.loading_rate_pn_s, y: s.curve.upper_pn, line: { color: "#000", width: 1, dash: "dot" } });
    traces.push({ type: "scatter", mode: "lines", showlegend: false, x: s.curve.loading_rate_pn_s, y: s.curve.lower_pn, line: { color: "#000", width: 1, dash: "dot" } });
  }
  if ($("an-overlay").checked && s.replicates.length) {
    traces.push({ type: "scatter", mode: "markers", name: "replicate F*", x: s.replicates.map((r) => r.median_lr), y: s.replicates.map((r) => r.fstar), text: s.replicates.map((r) => `${r.replicate} (n = ${r.n})`),
      marker: { size: ms, symbol: "triangle-up-open", color: s.replicates.map((r) => cm[r.group] || "#555") }, hovertemplate: "%{text}<extra></extra>" });
  }
  const layout = axisApply("fig3", { ...baseLayout("Most probable rupture force against loading rate"), xaxis: logAxis({ title: { text: "loading rate of the group (median of measured, pN/s)" } }, G.flatMap((g) => [g.lr_q1, g.lr_q3, g.median_lr]).concat($("an-overlay").checked ? s.replicates.map((r) => r.median_lr) : [])), yaxis: { title: { text: "F* (pN)" } } }, { x: ["xaxis"], y: ["yaxis"] });
  return Plotly.react(el, traces, layout, PLOT_CFG).then(() => G.length);
}
function fig4X(T, s) {  // the automatic x range covers the markers; the model curve is drawn over it
  const f = T.map((t) => t.bin_centre_pn).concat(s.lifetimes.map((l) => l.hold_mean_force_pn)).filter((x) => typeof x === "number");
  return f.length ? { title: { text: "force (pN)" }, range: [0, Math.max(...f) * 1.08 + 0.5], autorange: false } : { title: { text: "force (pN)" } };
}
function drawFig4(s, el) {
  const ms = +$("an-msize").value || 7, showSingle = $("an-single").checked;
  const T = s.transform.filter((t) => showSingle || !t.single_event_bin), cm = colourMap(s.transform.map((t) => t.group));
  const traces = [];
  if (s.curve) {
    traces.push({ type: "scatter", mode: "lines", name: "Bell prediction", x: s.curve.force_pn, y: s.curve.tau_s, line: { color: "#000", width: 2 } });
    traces.push({ type: "scatter", mode: "lines", name: "±1 SE", x: s.curve.force_pn, y: s.curve.upper_s, line: { color: "#000", width: 1, dash: "dot" } });
    traces.push({ type: "scatter", mode: "lines", showlegend: false, x: s.curve.force_pn, y: s.curve.lower_s, line: { color: "#000", width: 1, dash: "dot" } });
  }
  for (const g of [...new Set(T.map((t) => t.group))]) {
    const sub = T.filter((t) => t.group === g);
    traces.push({ type: "scatter", mode: "markers", name: `transform, group ${g}`, x: sub.map((t) => t.bin_centre_pn), y: sub.map((t) => t.tau_s), text: sub.map((t) => `n_i = ${t.n_i}`),
      marker: { size: ms, color: cm[g], symbol: sub.map((t) => t.single_event_bin ? "circle-open" : "circle") }, hovertemplate: "%{text}<br>F %{x} pN, τ %{y:.3g} s<extra></extra>" });
  }
  if (s.lifetimes.length) {
    traces.push({ type: "scatter", mode: "markers", name: "constant-force lifetimes (holds that broke)", x: s.lifetimes.map((l) => l.hold_mean_force_pn), y: s.lifetimes.map((l) => l.lifetime_s),
      customdata: s.lifetimes.map(linkOf), text: s.lifetimes.map((l) => `${l.session} ${l.bead} ${l.run} cycle ${l.cycle}`),
      marker: { size: ms + 2, color: "#222", symbol: "square" }, hovertemplate: "%{text}<br>%{x:.3g} pN, %{y:.3g} s<extra></extra>" });
  }
  const layout = axisApply("fig4", { ...baseLayout("Lifetime against force"), xaxis: fig4X(T, s), yaxis: logAxis({ title: { text: "lifetime (s)" } }, T.map((t) => t.tau_s).concat(s.lifetimes.map((l) => l.lifetime_s))) }, { x: ["xaxis"], y: ["yaxis"] });
  return Plotly.react(el, traces, layout, PLOT_CFG).then(() => T.length + s.lifetimes.length);
}
const DRAW = { fig1: drawFig1, fig2: drawFig2, fig3: drawFig3, fig4: drawFig4 };
const TITLES = { fig1: "Figure 1", fig2: "Figure 2", fig3: "Figure 3", fig4: "Figure 4" };

function figureShells() {
  $("an-figs").innerHTML = Object.keys(DRAW).map((f) => `<div class="figure" id="box-${f}"><h3>${TITLES[f]}</h3><div id="plot-${f}" class="plot${f === "fig2" ? " multi" : ""}"></div>
    <div class="axisrow">${["x", "y"].map((a) => `${a}: min <input data-f="${f}" data-o="${a}min"> max <input data-f="${f}" data-o="${a}max"> label <input class="lbl" data-f="${f}" data-o="${a}label">`).join(" ")}
    <button data-apply="${f}">Apply</button><button data-reset="${f}">Reset</button><span class="hint">blank = auto${f === "fig3" ? "; x is logarithmic" : f === "fig4" ? "; y is logarithmic" : ""}</span></div>
    <p class="caption" id="cap-${f}"></p></div>`).join("");
  for (const inp of $("an-figs").querySelectorAll("input[data-f]")) inp.value = (st.figOpts[inp.dataset.f] || {})[inp.dataset.o] ?? "";
  for (const b of $("an-figs").querySelectorAll("button[data-apply]")) b.onclick = () => {
    const f = b.dataset.apply, o = {};
    for (const inp of $("an-figs").querySelectorAll(`input[data-f="${f}"]`)) if (inp.value.trim() !== "") o[inp.dataset.o] = inp.value.trim();
    st.figOpts[f] = o; drawAll();
  };
  for (const b of $("an-figs").querySelectorAll("button[data-reset]")) b.onclick = () => {
    const f = b.dataset.reset; delete st.figOpts[f];
    for (const inp of $("an-figs").querySelectorAll(`input[data-f="${f}"]`)) inp.value = ""; drawAll();
  };
}
function figureOptions() {
  return { axes: st.figOpts, colour_by: $("an-colour").value, marker_size: +$("an-msize").value || 7, font_size: +$("an-fsize").value || 12,
           replicate_overlay: $("an-overlay").checked, show_single_event_bins: $("an-single").checked };
}
function applyFigureOptions(o) {
  if (!o) return;
  st.figOpts = o.axes || {};
  if (o.colour_by) $("an-colour").value = o.colour_by;
  if (o.marker_size) $("an-msize").value = o.marker_size;
  if (o.font_size) $("an-fsize").value = o.font_size;
  $("an-overlay").checked = !!o.replicate_overlay; $("an-single").checked = !!o.show_single_event_bins;
}
function poolingText(sel) { return sel.replicate_label === "bead_tether" ? "replicates: bead + tether" : "replicates: session + bead + tether"; }

async function drawAll() {
  const r = st.last; if (!r) return;
  const sel = r.record.selection, pooling = poolingText(sel) + (sel.replicate_pools ? ", named pools" : "");
  document.body.dataset.figures = "0";
  let done = 0;
  for (const f of Object.keys(DRAW)) {
    const el = $("plot-" + f);
    for (const old of $("box-" + f).querySelectorAll(".fig-error")) old.remove();  // a redraw clears earlier failures
    try {
      const n = await DRAW[f](r.series[f], el, pooling);
      el.dataset.npoints = String(n); el.dataset.error = "";
      el.onclick = null;
      if (!el._wired) { el._wired = true; el.on("plotly_click", (ev) => { const p = ev.points && ev.points[0]; if (p && typeof p.customdata === "string") location.hash = p.customdata; }); }
    } catch (e) { el.dataset.error = String(e && e.message || e); el.dataset.npoints = "0"; el.insertAdjacentHTML("afterend", `<p class="status err fig-error">Figure failed to draw: ${esc(e.message)}</p>`); }
    $("cap-" + f).textContent = r.captions[f];
    done++;
  }
  document.body.dataset.figures = String(done);
}

function table(id, rows, cols, link) {
  $(id).innerHTML = rows.length ? `<thead><tr>${cols.map(([n]) => `<th>${esc(n)}</th>`).join("")}${link ? "<th></th>" : ""}</tr></thead><tbody>` +
    rows.map((r) => `<tr>${cols.map(([, k]) => `<td class="${typeof r[k] === "number" ? "num" : ""}${k === "cal_flag" && r[k] ? " flag" : ""}">${esc(typeof r[k] === "number" ? fmt(r[k], 5) : (r[k] ?? ""))}</td>`).join("")}${link ? `<td>${link(r)}</td>` : ""}</tr>`).join("") + "</tbody>" : "<tr><td>none</td></tr>";
}
function showResult(r, title, savedName = null) {
  st.last = r;
  st.openName = savedName;  // only a saved result can be exported
  $("an-export-row").hidden = !savedName;
  $("an-export-status").textContent = "";
  $("an-out").hidden = false;
  $("an-out-title").textContent = title;
  const rec = r.record;
  $("an-head").innerHTML = [["rows selected", rec.n_rows_selected], ["created (UTC)", rec.created], ["code", JSON.stringify(rec.code_version || {})],
    ...Object.entries(rec.sources || {}).map(([s, v]) => [s, `${esc(v.processing_version)} · rupture_table sha256 ${esc(v.tables.rupture_table)} · ${esc(v.processing_source || "")}`]),
    ["pooling", esc(poolingText(rec.selection))], ["flags", `calibration-flagged ${rec.selection.include_cal_flagged ? "included" : "excluded"}, QC-flagged ${rec.selection.include_qc_flagged ? "included" : "excluded"}`]]
    .map(([k, v]) => `<b>${esc(k)}</b><span>${v}</span>`).join("");
  table("an-edits", rec.edits || [], [["id", "edit_id"], ["session", "session"], ["action", "action"], ["bead", "bead"], ["run", "run"], ["cycle", "cycle"], ["version", "processing_version"], ["reason", "reason"], ["effect", "effect"]]);
  $("an-summary").textContent = r.captions.summary;
  $("an-notes").innerHTML = r.series.fig3.groups.filter((g) => g.note).map((g) => `<p class="warn">Group ${esc(g.group)}: ${esc(g.note)}</p>`).join("");
  figureShells();
  drawAll();
  const t = r.tables;
  table("an-t-groups", t.dfs_groups || [], [["group", "rate"], ["n", "n"], ["replicates", "n_replicates"], ["median LR (pN/s)", "median_lr"], ["F* (pN)", "fstar"], ["bandwidth (pN)", "bandwidth"], ["used in fit", "used"], ["note", "note"]]);
  table("an-t-reps", t.dfs_replicates || [], [["group", "rate"], ["replicate", "replicate"], ["n", "n"], ["median LR", "median_lr"], ["median F", "median_F"], ["F*", "fstar"], ["bandwidth", "bandwidth"]]);
  const lk = (r) => `<a href="${linkOf(r)}">open cycle</a>`;
  table("an-t-events", t.dfs_events || [], [["session", "session"], ["version", "processing_version"], ["bead", "bead"], ["tether", "tether"], ["run", "run"], ["cycle", "cycle"], ["group", "group"], ["F (pN)", "rupture_force_pn"], ["LR (pN/s)", "loading_rate_pn_s"], ["Δz (nm)", "det_rise_nm"], ["cal flag", "cal_flag"], ["QC flags", "qc_flags"], ["refit edit", "refit_edit_id"]], lk);
  const left = new Set(r.series.fig4.left_off.map((x) => `${x.session}|${x.bead}|${x.run}|${x.cycle}`));
  const crow = (t.constant_lifetimes || []).map((x) => ({ ...x, on_figure: left.has(`${x.session}|${x.bead}|${x.run}|${x.cycle}`) ? "no: no hold mean force" : "yes" }));
  table("an-t-const", crow, [["session", "session"], ["version", "processing_version"], ["bead", "bead"], ["tether", "tether"], ["run", "run"], ["cycle", "cycle"], ["hold mean force (pN)", "hold_mean_force_pn"], ["lifetime (s)", "lifetime_s"], ["cal flag", "cal_flag"], ["on Figure 4", "on_figure"]], lk);
}

async function refreshLists() {
  const ps = await api("GET", "/api/analysis/presets");
  $("an-preset").innerHTML = `<option value="">(choose)</option>` + ps.map((p) => `<option>${esc(p)}</option>`).join("");
  const rs = await api("GET", "/api/analysis/results");
  $("an-result").innerHTML = `<option value="">(choose)</option>` + rs.map((r) => `<option value="${esc(r.name)}">${esc(r.name)}${r.ok ? "" : " (checksum mismatch)"}</option>`).join("");
}

// ------------------------------------------------------------------ screen
export async function showAnalysis(params, status) {
  if (!status.exists) { say("Open or create a database in Settings first.", "err"); document.body.dataset.figures = "0"; return; }
  if (!$("an-options").children.length) optionsForm();
  const ss = await api("GET", "/api/sessions");
  st.sessions = ss;
  const rows = [];
  for (const s of ss) {
    const vs = await api("GET", `/api/sessions/${enc(s.session)}/versions`);
    st.versions[s.session] = vs;
    rows.push(`<tr data-s="${esc(s.session)}"><td><input type="checkbox"></td><td>${esc(s.session)}</td><td><select>${vs.map((v) => `<option value="${esc(v.version)}">${esc(v.version)}${v.active ? " (active)" : ""}</option>`).join("")}</select></td><td>${esc(s.beads.join(", "))}</td></tr>`);
  }
  $("an-sessions").innerHTML = "<thead><tr><th></th><th>session</th><th>processing version</th><th>beads</th></tr></thead><tbody>" + (rows.join("") || "<tr><td colspan=4>No sessions with processed runs yet.</td></tr>") + "</tbody>";
  for (const tr of $("an-sessions").querySelectorAll("tbody tr[data-s]")) {
    const vs = st.versions[tr.dataset.s] || [];
    if (!vs.length) { tr.querySelector("input").disabled = true; tr.querySelector("select").innerHTML = "<option>(no version)</option>"; }
  }
  groupsTable();
  await refreshLists();
  if (params.get("preset")) {
    await loadPreset(params.get("preset"));
    if (params.get("run")) await doRun();
  } else if (params.get("result")) {
    await openResult(params.get("result"));
  }
}

async function loadPreset(name) {
  const p = await api("GET", `/api/analysis/presets/${enc(name)}`);
  fillFromSelection(p.selection); applyFigureOptions(p.figure_options);
  say(`Preset ${name} loaded into the form. Nothing has been run.`, "ok");
}
async function doRun() {
  try { say("Running…", "info"); const r = await api("POST", "/api/analysis/run", { selection: buildSelection() });
    showResult(r, "Result (not saved)"); say("Analysis run on the selection above. Nothing was written; press Save result to keep it.", "ok"); }
  catch (e) { say(e.message, "err"); document.body.dataset.figures = "0"; }
}
async function openResult(name) {
  try { const r = await api("GET", `/api/analysis/results/${enc(name)}`);
    applyFigureOptions(r.record.figure_options); showResult(r, `Saved result ${name}`, name);
    say(`Opened ${name}; its checksums match. The figures are drawn from the stored tables, and the links use the versions it read.`, "ok"); }
  catch (e) { say(e.message, "err"); document.body.dataset.figures = "0"; }
}

export function wireAnalysis() {
  $("an-inventory").onclick = () => loadInventory().catch((e) => say(e.message, "err"));
  $("an-defaults").onclick = async () => {
    const s = chosenSessions();
    if (!Object.keys(s).length) { say("Tick the sessions and choose their versions first.", "err"); return; }
    try { fillFromSelection(await api("POST", "/api/analysis/default-selection", { sessions: s, name: $("an-name").value.trim() }));
      say("The form now shows the offered defaults for these sessions and versions. Change anything before you run.", "ok"); }
    catch (e) { say(e.message, "err"); }
  };
  $("an-group-add").onclick = () => { readGroups(); st.groups.push({ label: "", rates: [], sessions: null, beads: null, tethers: null }); groupsTable(); };
  $("an-split").onclick = async () => {
    try { const out = await api("POST", "/api/analysis/split-rate-group", { rate_groups: readGroups(), rate: parseInt($("an-split-rate").value, 10), by: $("an-split-by").value,
        values: $("an-split-values").value.split(",").map((x) => x.trim()).filter(Boolean) });
      st.groups = out; groupsTable(); say("Rate group split.", "ok"); }
    catch (e) { say(e.message, "err"); }
  };
  $("an-run").onclick = () => doRun();
  $("an-save").onclick = async () => {
    try { const r = await api("POST", "/api/analysis/results", { selection: buildSelection(), name: $("an-name").value.trim(), figure_options: figureOptions() });
      await refreshLists(); $("an-result").value = r.name; await openResult(r.name); say(`Saved as a new, immutable result ${r.name}.`, "ok"); }
    catch (e) { say(e.message, "err"); }
  };
  $("an-save-preset").onclick = async () => {
    try { const r = await api("POST", "/api/analysis/presets", { selection: buildSelection(), name: $("an-name").value.trim(), figure_options: figureOptions() });
      await refreshLists(); say(`Preset ${r.name} saved (selection and figure options).`, "ok"); }
    catch (e) { say(e.message, "err"); }
  };
  $("an-load-preset").onclick = () => $("an-preset").value && loadPreset($("an-preset").value).catch((e) => say(e.message, "err"));
  $("an-export").onclick = async () => {
    const n = st.openName, dest = $("an-export-dest").value.trim(), out = $("an-export-status");
    if (!n) { out.textContent = "Open a saved result first; only saved results can be exported."; out.className = "status err"; return; }
    if (!dest) { out.textContent = "Type the absolute path of a new or empty folder to export to."; out.className = "status err"; return; }
    out.textContent = "Exporting…"; out.className = "status";
    try { const r = await api("POST", `/api/analysis/results/${enc(n)}/export`, { dest });
      out.textContent = `Exported ${r.result} to ${r.dest}: ${r.files.length} files (open viewer.html there to view it offline).`; out.className = "status ok"; }
    catch (e) { out.textContent = e.message; out.className = "status err"; }
  };
  $("an-open").onclick = () => $("an-result").value && openResult($("an-result").value);
  $("an-rerun").onclick = async () => {
    const n = $("an-result").value; if (!n) return;
    try { const r = await api("POST", `/api/analysis/results/${enc(n)}/rerun`);
      say(r.tables_match ? `Re-ran ${n}: every table matches the saved result.` : `Re-ran ${n}: these tables differ: ${r.tables_differing.join(", ")}.`, r.tables_match ? "ok" : "err"); }
    catch (e) { say(e.message, "err"); }
  };
  for (const id of ["an-colour", "an-msize", "an-fsize", "an-overlay", "an-single"]) $(id).onchange = () => drawAll();
}
