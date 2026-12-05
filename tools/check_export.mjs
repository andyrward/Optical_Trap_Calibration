// Screenshot check for an exported viewer.html (PR 10). Not run in CI.
//
// Usage:
//   otc-gui export --db <scratch database> --result NAME --out /tmp/some_new_folder   (or the Export button)
//   google-chrome --headless=new --remote-debugging-port=9222 --user-data-dir=/tmp/otc-chrome about:blank &
//   node tools/check_export.mjs /tmp/some_new_folder/viewer.html <out-dir> [--cdp-port 9222]
//
// For each window size (1280x900, 1920x1200) and device pixel ratio (1, 2) the script opens the viewer from disk,
// waits until the four figures are drawn, and checks that every figure has data traces and a non-zero point count,
// that each caption starts with its figure number, that the summary cites Figures 1-4, that no error line is shown,
// and that the page made no network request (everything it needs is inlined). It saves a full-page screenshot,
// writes report.json in <out-dir>, and exits 1 if any check fails. Needs Node 22 or later (built-in fetch and WebSocket).
import { mkdirSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const args = process.argv.slice(2);
const flag = (n, d) => { const i = args.indexOf(n); if (i < 0) return d; const v = args[i + 1]; args.splice(i, 2); return v; };
const port = flag("--cdp-port", "9222");
const [viewer, outDir] = args;
if (!viewer || !outDir) { console.error("usage: node tools/check_export.mjs <viewer.html> <out-dir> [--cdp-port 9222]"); process.exit(2); }
const url = pathToFileURL(resolve(viewer)).href;
mkdirSync(outDir, { recursive: true });

const SIZES = [[1280, 900], [1920, 1200]];
const DPRS = [1, 2];
const FIGS = ["fig1", "fig2", "fig3", "fig4"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function openTab() {
  const tab = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" })).json();
  const ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });
  let id = 0; const pend = new Map(); const requests = [];
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.method === "Network.requestWillBeSent") requests.push(d.params.request.url);
    if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); }
  };
  const send = (method, params = {}) => new Promise((r) => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
  return { tab, ws, send, requests };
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
  const errs = [...document.querySelectorAll("#view-analysis .err")].map((e) => e.textContent.trim()).filter(Boolean);
  return { figures: figs, errors: errs, summary: (document.getElementById("an-summary") || {}).textContent || "",
           drawn: document.body.dataset.figures || "" };
})()`;

const report = [];
let failed = false;
for (const [w, h] of SIZES) {
  for (const dpr of DPRS) {
    const { tab, ws, send, requests } = await openTab();
    await send("Network.enable");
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
      if (!new RegExp("\\bFigure " + f.slice(3) + "\\b").test(probe.summary)) problems.push(`summary does not cite Figure ${f.slice(3)}`);
    }
    for (const e of probe.errors) problems.push(`error line: ${e}`);
    const net = requests.filter((u) => !u.startsWith("file:") && !u.startsWith("data:") && !u.startsWith("blob:"));
    for (const u of net) problems.push(`network request: ${u}`);
    const m = await send("Page.getLayoutMetrics");
    const cs = m.result.cssContentSize || m.result.contentSize;
    const shot = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true,
      clip: { x: 0, y: 0, width: cs.width, height: cs.height, scale: 1 } });
    const file = join(outDir, `viewer_${w}x${h}_dpr${dpr}.png`);
    writeFileSync(file, Buffer.from(shot.result.data, "base64"));
    report.push({ size: [w, h], dpr, file, ok: !problems.length, problems, figures: probe.figures, requests });
    console.log(`${problems.length ? "FAIL" : "ok  "} ${w}x${h} dpr${dpr} ${file}${problems.length ? "\n  " + problems.join("\n  ") : ""}`);
    failed ||= problems.length > 0;
    await send("Target.closeTarget", { targetId: tab.id }).catch(() => {});
    ws.close();
  }
}
writeFileSync(join(outDir, "report.json"), JSON.stringify({ viewer: url, report }, null, 1));
process.exit(failed ? 1 : 0);
