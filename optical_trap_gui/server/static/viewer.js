// Offline viewer of an exported analysis result (PR 10). Inlined into viewer.html by core/export.py together with the
// vendored Plotly.js and the result's stored series, captions, tables and provenance. It only draws what is stored:
// no KDE, fit, transform or lifetime is computed here, nothing is fetched and nothing is written. Display options
// (axis limits and labels) change only the drawing.
(function () {
  "use strict";
  const D = JSON.parse(document.getElementById("otc-export-data").textContent);
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v === null || v === undefined ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (v, d) => (v === null || v === undefined || v === "") ? "" : (typeof v === "number" ? (Number.isInteger(v) ? String(v) : (Math.abs(v) >= 1e4 || (Math.abs(v) < 1e-2 && v !== 0) ? v.toExponential((d || 4) - 1) : String(+v.toPrecision(d || 4)))) : String(v));
  const PALETTE = ["#1f5fa8", "#d35400", "#27ae60", "#8e44ad", "#c0392b", "#16a085", "#7f8c8d", "#b7950b", "#2c3e50", "#e84393"];
  const FO = D.record.figure_options || {};
  const axesOpt = JSON.parse(JSON.stringify(FO.axes || {}));
  const colourBy = ["session", "bead", "tether", "group"].includes(FO.colour_by) ? FO.colour_by : "group";
  const MS = +FO.marker_size || 7, FS = +FO.font_size || 12;
  const OVERLAY = !!FO.replicate_overlay, SINGLE = !!FO.show_single_event_bins;
  const CFG = { responsive: true, displaylogo: false };
  const TITLES = { fig1: "Rupture force against loading rate", fig2: "Rupture-force histograms with kernel density estimates",
                   fig3: "Most probable rupture force against loading rate", fig4: "Lifetime against force" };
  const sel = D.record.selection || {};
  const pooling = (sel.replicate_label === "bead_tether" ? "replicates: bead + tether" : "replicates: session + bead + tether") + (sel.replicate_pools ? ", named pools" : "");
  const isLog = (f, a) => (f === "fig3" && a === "x") || (f === "fig4" && a === "y");
  const cmap = (vals) => { const u = [...new Set(vals.map(String))]; return Object.fromEntries(u.map((v, i) => [v, PALETTE[i % PALETTE.length]])); };
  const keyText = (p) => `${p.session} ${p.processing_version} ${p.bead} ${p.run} cycle ${p.cycle}`;

  function logAxis(base, values) {
    const v = values.filter((x) => typeof x === "number" && x > 0 && isFinite(x));
    const ax = Object.assign({}, base, { type: "log", ticks: "outside" });
    if (!v.length) return ax;
    const lo = Math.log10(Math.min(...v)) - 0.25, hi = Math.log10(Math.max(...v)) + 0.25;
    const n0 = Math.floor(lo), n1 = Math.ceil(hi), step = Math.max(1, Math.ceil((n1 - n0) / 10));
    const dec = []; for (let n = n0; n <= n1; n += step) dec.push(n);
    const sup = (n) => String(n).split("").map((c) => c === "-" ? "⁻" : "⁰¹²³⁴⁵⁶⁷⁸⁹"[+c]).join("");
    ax.tickmode = "array"; ax.tickvals = dec.map((n) => Math.pow(10, n)); ax.ticktext = dec.map((n) => "10" + sup(n));
    if (step === 1 && n1 - n0 <= 8) {
      const minor = []; for (let n = n0; n < n1; n++) for (let k = 2; k <= 9; k++) minor.push(k * Math.pow(10, n));
      ax.minor = { tickmode: "array", tickvals: minor, ticks: "outside", ticklen: 4, showgrid: false };
    }
    ax.range = [lo, hi]; ax.autorange = false;
    return ax;
  }
  const axisNotes = {};
  function applyAxes(fig, layout, axes) {
    const o = axesOpt[fig] || {};
    axisNotes[fig] = [];
    for (const ax of Object.keys(axes)) for (const k of axes[ax]) {
      const a = layout[k] = layout[k] || {};
      const lo = o[ax + "min"], hi = o[ax + "max"], lab = o[ax + "label"];
      if (lab) a.title = { text: lab };
      const given = lo !== undefined && lo !== "" && hi !== undefined && hi !== "";
      if (given && !(isFinite(+lo) && isFinite(+hi))) { axisNotes[fig].push(`${ax} limits must be numbers; using auto`); continue; }
      if (given && isLog(fig, ax) && !(+lo > 0 && +hi > 0 && +lo < +hi)) {
        axisNotes[fig].push(`${ax} is logarithmic, so its min and max must be positive with min < max; using auto`); continue;
      }
      if (given) {
        if (isLog(fig, ax)) { Object.assign(a, logAxis({ title: a.title }, [+lo, +hi])); a.range = [Math.log10(+lo), Math.log10(+hi)]; }
        else a.range = [+lo, +hi];
        a.autorange = false;
      }
    }
    return layout;
  }
  const base = (title) => ({ margin: { t: 36, r: 20, l: 70, b: 56 }, font: { size: FS }, title: { text: title, font: { size: FS + 1 } }, legend: { orientation: "h", y: -0.18 }, hovermode: "closest" });

  function fig1(s, el) {
    const pts = s.points, cm = cmap(pts.map((p) => p[colourBy])), tr = [];
    for (const v of Object.keys(cm)) {
      const sub = pts.filter((p) => String(p[colourBy]) === v), c = cm[v];
      tr.push({ type: "scatter", mode: "markers", name: `${colourBy} ${v}`, x: sub.map((p) => p.loading_rate_pn_s), y: sub.map((p) => p.rupture_force_pn),
        text: sub.map((p) => keyText(p) + (p.cal_flag ? " · cal flag" : "") + (p.qc_flags ? " · " + p.qc_flags : "") + (p.refit_edit_id ? " · refit (edit " + p.refit_edit_id + ")" : "")),
        hovertemplate: "%{text}<br>LR %{x:.4g} pN/s, F %{y:.4g} pN<extra></extra>",
        marker: { size: MS, color: c, symbol: sub.map((p) => p.cal_flag ? "x" : (p.qc_flags ? "circle-open" : "circle")), line: { width: 1, color: c } } });
    }
    tr.push({ type: "scatter", mode: "markers", name: "group median", x: s.medians.map((m) => m.median_lr), y: s.medians.map((m) => m.median_F), marker: { size: MS + 5, symbol: "diamond-open", color: "#000", line: { width: 2 } } });
    const L = applyAxes("fig1", Object.assign(base(`${TITLES.fig1} (${pooling})`), { xaxis: { title: { text: "measured loading rate (pN/s)" } }, yaxis: { title: { text: "rupture force (pN)" } } }), { x: ["xaxis"], y: ["yaxis"] });
    return Plotly.react(el, tr, L, CFG).then(() => pts.length);
  }
  function fig2(s, el) {
    const P = s.panels, n = P.length, cols = n > 1 ? 2 : 1, rows = Math.max(1, Math.ceil(n / cols));
    const tr = [], L = Object.assign(base(TITLES.fig2), { showlegend: false, grid: { rows, columns: cols, pattern: "independent" }, annotations: [] });
    let np = 0;
    P.forEach((p, i) => {
      const ax = i === 0 ? "" : String(i + 1);
      tr.push({ type: "bar", xaxis: "x" + ax, yaxis: "y" + ax, x: p.bars.map((b) => b.bin_centre_pn), y: p.bars.map((b) => b.density_per_pn), width: p.bars.map((b) => b.bin_width_pn * 0.95), marker: { color: "#9bb8e0" } });
      tr.push({ type: "scatter", mode: "lines", xaxis: "x" + ax, yaxis: "y" + ax, x: p.kde.force_pn, y: p.kde.density_per_pn, line: { color: "#1f3f6e", width: 2 }, hoverinfo: "skip" });
      const ymax = Math.max(0, ...p.kde.density_per_pn, ...p.bars.map((b) => b.density_per_pn));
      tr.push({ type: "scatter", mode: "lines", xaxis: "x" + ax, yaxis: "y" + ax, x: [p.fstar, p.fstar], y: [0, ymax], line: { color: "#c0392b", dash: "dash" } });
      np += p.bars.length;
      L["xaxis" + ax] = { title: { text: i >= n - cols ? "rupture force (pN)" : "" } };
      L["yaxis" + ax] = { title: { text: i % cols === 0 ? "density (1/pN)" : "" } };
      L.annotations.push({ text: `group ${esc(p.group)}: n = ${p.n}, F* = ${fmt(p.fstar)} ± ${fmt(p.bandwidth, 3)} pN${p.used ? "" : " (not fitted)"}`, xref: `x${ax} domain`, yref: `y${ax} domain`, x: 0.5, y: 1.08, showarrow: false, font: { size: FS - 1 } });
    });
    applyAxes("fig2", L, { x: Object.keys(L).filter((k) => k.startsWith("xaxis")), y: Object.keys(L).filter((k) => k.startsWith("yaxis")) });
    return Plotly.react(el, tr, L, CFG).then(() => np);
  }
  function fig3(s, el) {
    const G = s.groups, cm = cmap(G.map((g) => g.group));
    const tr = G.map((g) => ({ type: "scatter", mode: "markers", name: `group ${g.group} (n = ${g.n})${g.used ? "" : ", not fitted"}`, x: [g.median_lr], y: [g.fstar],
      error_y: { type: "data", array: [g.bandwidth], visible: true, color: cm[g.group] }, error_x: { type: "data", symmetric: false, array: [g.lr_q3 - g.median_lr], arrayminus: [g.median_lr - g.lr_q1], visible: true, color: cm[g.group] },
      marker: { size: MS + 3, color: cm[g.group], symbol: g.used ? "circle" : "circle-open" } }));
    if (s.curve) {
      tr.push({ type: "scatter", mode: "lines", name: "Bell–Evans fit", x: s.curve.loading_rate_pn_s, y: s.curve.force_pn, line: { color: "#000", width: 2 } });
      tr.push({ type: "scatter", mode: "lines", name: "±1 SE", x: s.curve.loading_rate_pn_s, y: s.curve.upper_pn, line: { color: "#000", width: 1, dash: "dot" } });
      tr.push({ type: "scatter", mode: "lines", showlegend: false, x: s.curve.loading_rate_pn_s, y: s.curve.lower_pn, line: { color: "#000", width: 1, dash: "dot" } });
    }
    let xs = G.flatMap((g) => [g.lr_q1, g.lr_q3, g.median_lr]);
    if (OVERLAY && s.replicates.length) {
      tr.push({ type: "scatter", mode: "markers", name: "replicate F*", x: s.replicates.map((r) => r.median_lr), y: s.replicates.map((r) => r.fstar), text: s.replicates.map((r) => `${r.replicate} (n = ${r.n})`), marker: { size: MS, symbol: "triangle-up-open", color: s.replicates.map((r) => cm[r.group] || "#555") } });
      xs = xs.concat(s.replicates.map((r) => r.median_lr));
    }
    const L = applyAxes("fig3", Object.assign(base(TITLES.fig3), { xaxis: logAxis({ title: { text: "loading rate of the group (median of measured, pN/s)" } }, xs), yaxis: { title: { text: "F* (pN)" } } }), { x: ["xaxis"], y: ["yaxis"] });
    return Plotly.react(el, tr, L, CFG).then(() => G.length);
  }
  function fig4(s, el) {
    const T = s.transform.filter((t) => SINGLE || !t.single_event_bin), cm = cmap(s.transform.map((t) => t.group)), tr = [];
    if (s.curve) {
      tr.push({ type: "scatter", mode: "lines", name: "Bell prediction", x: s.curve.force_pn, y: s.curve.tau_s, line: { color: "#000", width: 2 } });
      tr.push({ type: "scatter", mode: "lines", name: "±1 SE", x: s.curve.force_pn, y: s.curve.upper_s, line: { color: "#000", width: 1, dash: "dot" } });
      tr.push({ type: "scatter", mode: "lines", showlegend: false, x: s.curve.force_pn, y: s.curve.lower_s, line: { color: "#000", width: 1, dash: "dot" } });
    }
    for (const g of [...new Set(T.map((t) => t.group))]) {
      const sub = T.filter((t) => t.group === g);
      tr.push({ type: "scatter", mode: "markers", name: `transform, group ${g}`, x: sub.map((t) => t.bin_centre_pn), y: sub.map((t) => t.tau_s), text: sub.map((t) => `n_i = ${t.n_i}`), marker: { size: MS, color: cm[g], symbol: sub.map((t) => t.single_event_bin ? "circle-open" : "circle") } });
    }
    if (s.lifetimes.length) tr.push({ type: "scatter", mode: "markers", name: "constant-force lifetimes (holds that broke)", x: s.lifetimes.map((l) => l.hold_mean_force_pn), y: s.lifetimes.map((l) => l.lifetime_s), text: s.lifetimes.map(keyText), hovertemplate: "%{text}<br>%{x:.3g} pN, %{y:.3g} s<extra></extra>", marker: { size: MS + 2, color: "#222", symbol: "square" } });
    const f = T.map((t) => t.bin_centre_pn).concat(s.lifetimes.map((l) => l.hold_mean_force_pn)).filter((x) => typeof x === "number");
    const xa = f.length ? { title: { text: "force (pN)" }, range: [0, Math.max(...f) * 1.08 + 0.5], autorange: false } : { title: { text: "force (pN)" } };
    const L = applyAxes("fig4", Object.assign(base(TITLES.fig4), { xaxis: xa, yaxis: logAxis({ title: { text: "lifetime (s)" } }, T.map((t) => t.tau_s).concat(s.lifetimes.map((l) => l.lifetime_s))) }), { x: ["xaxis"], y: ["yaxis"] });
    return Plotly.react(el, tr, L, CFG).then(() => T.length + s.lifetimes.length);
  }
  const DRAW = { fig1, fig2, fig3, fig4 };

  async function drawAll() {
    document.body.dataset.figures = "0";
    let done = 0;
    for (const f of Object.keys(DRAW)) {
      const el = $("plot-" + f);
      for (const old of $("box-" + f).querySelectorAll(".fig-error")) old.remove();
      try { const n = await DRAW[f](D.series[f], el); el.dataset.npoints = String(n); el.dataset.error = ""; $("st-" + f).textContent = `${n} points drawn.` + (axisNotes[f] && axisNotes[f].length ? " " + axisNotes[f].join("; ") + "." : ""); }
      catch (e) { el.dataset.error = String((e && e.message) || e); el.dataset.npoints = "0"; el.insertAdjacentHTML("afterend", `<p class="err fig-error">Figure failed to draw: ${esc(e && e.message)}</p>`); }
      done++;
    }
    document.body.dataset.figures = String(done);
  }
  function shells() {
    $("an-figs").innerHTML = Object.keys(DRAW).map((f, i) => `<div class="figure" id="box-${f}"><h3>Figure ${i + 1}</h3><div id="plot-${f}" class="plot${f === "fig2" ? " multi" : ""}"></div>
      <div class="axisrow">${["x", "y"].map((a) => `${a}: min <input data-f="${f}" data-o="${a}min"> max <input data-f="${f}" data-o="${a}max"> label <input class="lbl" data-f="${f}" data-o="${a}label">`).join(" ")}
      <button data-apply="${f}">Apply</button> <button data-reset="${f}">Reset</button> <span class="status">blank = auto${isLog(f, "x") ? "; x is logarithmic" : isLog(f, "y") ? "; y is logarithmic" : ""}</span> <span class="status" id="st-${f}"></span></div>
      <p class="caption" id="cap-${f}"></p></div>`).join("");
    for (const f of Object.keys(DRAW)) $("cap-" + f).textContent = D.captions[f];
    for (const inp of document.querySelectorAll("input[data-f]")) inp.value = (axesOpt[inp.dataset.f] || {})[inp.dataset.o] ?? "";
    for (const b of document.querySelectorAll("button[data-apply]")) b.onclick = () => {
      const f = b.dataset.apply, o = {};
      for (const inp of document.querySelectorAll(`input[data-f="${f}"]`)) if (inp.value.trim() !== "") o[inp.dataset.o] = inp.value.trim();
      axesOpt[f] = o; drawAll();
    };
    const saved = JSON.parse(JSON.stringify(FO.axes || {}));
    for (const b of document.querySelectorAll("button[data-reset]")) b.onclick = () => {
      const f = b.dataset.reset; axesOpt[f] = JSON.parse(JSON.stringify(saved[f] || {}));
      for (const inp of document.querySelectorAll(`input[data-f="${f}"]`)) inp.value = axesOpt[f][inp.dataset.o] ?? ""; drawAll();
    };
  }
  function table(title, rows, cols) {
    if (!rows || !rows.length) return `<h3>${esc(title)}</h3><p class="status">none</p>`;
    cols = cols || Object.keys(rows[0]);
    return `<details${rows.length <= 40 ? " open" : ""}><summary>${esc(title)} (${rows.length} rows)</summary><div class="tablewrap"><table><thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>` +
      rows.map((r) => `<tr>${cols.map((c) => `<td class="${typeof r[c] === "number" ? "num" : ""}">${esc(typeof r[c] === "number" ? fmt(r[c], 6) : (r[c] === null || r[c] === undefined ? "" : (typeof r[c] === "object" ? JSON.stringify(r[c]) : r[c])))}</td>`).join("")}</tr>`).join("") + "</tbody></table></div></details>";
  }
  $("an-summary").textContent = D.captions.summary;
  $("prov").innerHTML = D.provenance.map((p) => `<p>${esc(p)}</p>`).join("") +
    `<details><summary>Selection (as stored)</summary><pre>${esc(JSON.stringify(sel, null, 1))}</pre></details>` +
    `<details><summary>Table checksums (SHA-256 of the result's Parquet files)</summary><pre>${esc(JSON.stringify(D.record.table_sha256 || {}, null, 1))}</pre></details>`;
  const T = D.tables;
  $("tables").innerHTML = [
    table("Rate groups", T.dfs_groups), table("Per replicate", T.dfs_replicates),
    table("Events used", T.dfs_events), table("Constant-force lifetimes (holds that broke)", T.constant_lifetimes),
    table("Lifetime transform", T.lifetime_transform), table("Edits in effect", D.record.edits || []),
  ].join("");
  shells();
  drawAll().then(() => { document.body.dataset.ready = "1"; });
})();
