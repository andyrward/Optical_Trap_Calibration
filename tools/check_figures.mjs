// Screenshot check for the analysis workspace figures (PR 9). Not run in CI.
//
// Usage:
//   google-chrome --headless=new --remote-debugging-port=9222 --user-data-dir=/tmp/otc-chrome about:blank &
//   otc-gui --db <scratch database> --no-browser &
//   node tools/check_figures.mjs "<url>" <out-dir> [--cdp-port 9222]
//
// <url> is an analysis page that draws figures on load, for example
//   http://127.0.0.1:8765/#/analysis?preset=NAME&run=1   or   http://127.0.0.1:8765/#/analysis?result=NAME
// For each window size (1280x900, 1920x1200) and device pixel ratio (1, 2) the script loads the page, waits until
// the four figures are drawn, checks that every figure has data traces and a non-zero point count and that no error
// line is shown, and saves a full-page screenshot. It writes report.json in <out-dir> and exits 1 if any check fails.
// Needs Node 22 or later (built-in fetch and WebSocket).
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const args = process.argv.slice(2);
const flag = (n, d) => { const i = args.indexOf(n); if (i < 0) return d; const v = args[i + 1]; args.splice(i, 2); return v; };
const port = flag("--cdp-port", "9222");
const [url, outDir] = args;
if (!url || !outDir) { console.error("usage: node tools/check_figures.mjs <url> <out-dir> [--cdp-port 9222]"); process.exit(2); }
mkdirSync(outDir, { recursive: true });

const SIZES = [[1280, 900], [1920, 1200]];
const DPRS = [1, 2];
const FIGS = ["fig1", "fig2", "fig3", "fig4"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function openTab() {
  const tab = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" })).json();
  const ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });
  let id = 0; const pend = new Map();
  ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); } };
  const send = (method, params = {}) => new Promise((r) => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
  return { tab, ws, send };
}
const evaluate = async (send, expression) => (await send("Runtime.evaluate", { expression, returnByValue: true })).result?.result?.value;

const PROBE = `(() => {
  const figs = {};
  for (const f of ${JSON.stringify(FIGS)}) {
    const el = document.getElementById("plot-" + f);
    figs[f] = el ? { npoints: +(el.dataset.npoints || 0), error: el.dataset.error || "",
                     traces: el.querySelectorAll(".main-svg .trace, .main-svg .scatterlayer path, .main-svg .barlayer path").length,
                     caption: (document.getElementById("cap-" + f) || {}).textContent || "" } : null;
  }
  const errs = [...document.querySelectorAll("#view-analysis .status.err, #view-analysis .err")]
    .map((e) => e.textContent.trim()).filter(Boolean);
  return { figures: figs, errors: errs, drawn: document.body.dataset.figures || "" };
})()`;

const report = [];
let failed = false;
for (const [w, h] of SIZES) {
  for (const dpr of DPRS) {
    const { tab, ws, send } = await openTab();
    await send("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: dpr, mobile: false });
    await send("Page.enable");
    await send("Page.navigate", { url });
    let drawn = false;
    for (let i = 0; i < 240 && !drawn; i++) {
      await sleep(500);
      drawn = await evaluate(send, "document.body && document.body.dataset.ready === '1' && document.body.dataset.figures === '4'");
    }
    await sleep(1500);
    const probe = await evaluate(send, PROBE);
    const problems = [];
    if (!drawn) problems.push("the four figures were not drawn within 120 s");
    for (const f of FIGS) {
      const p = probe.figures[f];
      if (!p) { problems.push(`${f}: missing`); continue; }
      if (p.error) problems.push(`${f}: ${p.error}`);
      if (!(p.npoints > 0)) problems.push(`${f}: no data points`);
      if (!(p.traces > 0)) problems.push(`${f}: no data traces in the SVG`);
      if (!p.caption.startsWith("Figure " + f.slice(3) + ".")) problems.push(`${f}: caption missing or misnumbered`);
    }
    for (const e of probe.errors) problems.push(`error line: ${e}`);
    const m = await send("Page.getLayoutMetrics");
    const cs = m.result.cssContentSize || m.result.contentSize;
    const shot = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true,
      clip: { x: 0, y: 0, width: cs.width, height: cs.height, scale: 1 } });
    const file = join(outDir, `analysis_${w}x${h}_dpr${dpr}.png`);
    writeFileSync(file, Buffer.from(shot.result.data, "base64"));
    report.push({ size: [w, h], dpr, file, ok: !problems.length, problems, figures: probe.figures });
    console.log(`${problems.length ? "FAIL" : "ok  "} ${w}x${h} dpr${dpr} ${file}${problems.length ? "\n  " + problems.join("\n  ") : ""}`);
    failed ||= problems.length > 0;
    await send("Target.closeTarget", { targetId: tab.id }).catch(() => {});
    ws.close();
  }
}
writeFileSync(join(outDir, "report.json"), JSON.stringify({ url, report }, null, 1));
process.exit(failed ? 1 : 0);
