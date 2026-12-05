"""Exports and the offline viewer (PR 10). Synthetic data only (the rupture tables of test_analysis.py). An export is a
snapshot of a saved result written only to a folder the user chooses: the stored record and tables are copied
unchanged, figures and the PDF are drawn from the stored series, nothing is written under the database, and no raw
file is copied."""

import hashlib
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from optical_trap_gui import cli
from optical_trap_gui.core import analysis as A
from optical_trap_gui.core import analysis_figures as AF
from optical_trap_gui.core import export as EX
from optical_trap_gui.server import create_app

from .test_analysis_workspace import _sel, wdb  # noqa: F401  (fixture)
from .test_processing_staging import tree_digest

TABLES = ["constant_lifetimes", "dfs_events", "dfs_groups", "dfs_replicates", "histograms", "kde_curves", "lifetime_transform"]
EXPECTED = sorted(["README.md", "analysis.json", "viewer.html", "figures/report.pdf", "tables/fit.json", "tables/figure4_left_off.csv"]
                  + [f"figures/fig{i}.{e}" for i in range(1, 5) for e in ("png", "svg")]
                  + [f"tables/{t}.{e}" for t in TABLES for e in ("csv", "parquet")])
FO = {"axes": {"fig1": {"xlabel": "my loading rate (pN/s)"}, "fig3": {"xmin": "50", "xmax": "20000"}}, "colour_by": "bead",
      "marker_size": 6, "font_size": 11, "replicate_overlay": True, "show_single_event_bins": True}


@pytest.fixture
def saved(wdb):  # noqa: F811
    res = A.analyse(wdb, _sel(wdb, name="both days"))
    return A.save_result(wdb, res, figure_options=FO)


@pytest.fixture
def client(wdb, tmp_path):  # noqa: F811
    return TestClient(create_app(db_root=wdb.root, local_overrides_path=tmp_path / "local_overrides.json"))


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _embedded(html: str) -> dict:
    m = re.search(r'<script id="otc-export-data" type="application/json">(.*?)</script>', html, re.S)
    return json.loads(m.group(1))


# ---------------------------------------------------------------- the bundle
def test_export_writes_the_bundle_and_nothing_under_the_database(wdb, saved, tmp_path):  # noqa: F811
    before = tree_digest(wdb.root)
    out = EX.export_result(saved, tmp_path / "exp")
    d = tmp_path / "exp"
    assert out["files"] == EXPECTED and out["dest"] == str(d) and out["result"] == saved.name
    assert tree_digest(wdb.root) == before  # the result is not rewritten and no exports folder appears
    assert not (wdb.root / "analysis" / "exports").exists()
    assert (d / "analysis.json").read_bytes() == (saved / "analysis.json").read_bytes()
    rec, tabs = A.load_result(saved)
    for t in TABLES:
        assert (d / "tables" / f"{t}.parquet").read_bytes() == (saved / f"{t}.parquet").read_bytes()
        assert _sha(d / "tables" / f"{t}.parquet") == rec["table_sha256"][t]
        csv = pd.read_csv(d / "tables" / f"{t}.csv")
        assert len(csv) == len(tabs[t]) and list(csv.columns) == list(tabs[t].columns)
    num = tabs["dfs_groups"].select_dtypes("number").columns
    np.testing.assert_allclose(pd.read_csv(d / "tables" / "dfs_groups.csv", float_precision="round_trip")[num].to_numpy(float),
                               tabs["dfs_groups"][num].to_numpy(float), rtol=0, atol=0, equal_nan=True)
    assert json.loads((d / "tables" / "fit.json").read_text()) == json.loads(json.dumps(rec["fit"]))
    # no raw instrument file or trace is in the bundle
    assert not [p for p in d.rglob("*") if p.suffix.lower() in (".txt", ".dat", ".tdms", ".h5", ".mat", ".bin")]


def test_figure4_rule_and_left_off_holds_are_kept_in_the_export(wdb, saved, tmp_path):  # noqa: F811
    d = Path(EX.export_result(saved, tmp_path / "exp")["dest"])
    cl = pd.read_csv(d / "tables" / "constant_lifetimes.csv")
    left = pd.read_csv(d / "tables" / "figure4_left_off.csv")
    assert sorted(cl["cycle"]) == [0, 3]
    assert left["cycle"].tolist() == [3] and left["reason"].str.startswith("no hold mean force").all()
    data = _embedded((d / "viewer.html").read_text())
    f4 = data["series"]["fig4"]
    assert [(c["cycle"]) for c in f4["lifetimes"]] == [0] and f4["n_left_off"] == 1
    assert "1 of the 2 ruptured holds are left off this figure" in data["captions"]["fig4"]
    on = {r["cycle"]: r["on_figure_4"] for r in data["tables"]["constant_lifetimes"]}
    assert on[0] == "yes" and on[3].startswith("no")
    readme = (d / "README.md").read_text()
    assert "leaves off 1 of the 2 ruptured holds" in readme


def test_captions_sit_below_figures_and_the_summary_cites_every_figure(wdb, saved, tmp_path):  # noqa: F811
    d = Path(EX.export_result(saved, tmp_path / "exp")["dest"])
    rec, tabs = A.load_result(saved)
    caps = AF.captions(rec, AF.figure_series(rec, tabs))
    readme = (d / "README.md").read_text()
    assert readme.index(caps["summary"]) < readme.index("## Figure 1")
    for i, f in enumerate(AF.FIGURES, 1):
        assert re.search(rf"\bFigure {i}\b", caps["summary"])
        img = readme.index(f"![Figure {i}](figures/{f}.png)")
        cap = readme.index(caps[f])
        assert caps[f].startswith(f"Figure {i}.") and img < cap < (readme.index(f"## Figure {i + 1}") if i < 4 else len(readme))
    pdf = (d / "figures" / "report.pdf").read_bytes()
    assert pdf.startswith(b"%PDF") and len(re.findall(rb"/Type\s*/Page[^s]", pdf)) == 5  # summary + Figures 1-4


def test_static_figures_are_not_blank_and_use_the_saved_options(wdb, saved, tmp_path):  # noqa: F811
    import matplotlib.image as mpimg
    d = Path(EX.export_result(saved, tmp_path / "exp")["dest"])
    for i in range(1, 5):
        img = mpimg.imread(d / "figures" / f"fig{i}.png")
        assert img.shape[0] > 400 and float(img[..., :3].std()) > 0.05
        svg = (d / "figures" / f"fig{i}.svg").read_text()
        assert "<svg" in svg and "<dc:date>" not in svg
    assert "my loading rate (pN/s)" in (d / "figures" / "fig1.svg").read_text()
    rec, tabs = A.load_result(saved)
    fig, n = EX.draw_figure("fig3", AF.figure_series(rec, tabs), rec)
    ax = fig.axes[0]
    assert ax.get_xscale() == "log" and tuple(round(v) for v in ax.get_xlim()) == (50, 20000) and n == len(tabs["dfs_groups"])
    fig, _ = EX.draw_figure("fig4", AF.figure_series(rec, tabs), rec)
    assert fig.axes[0].get_yscale() == "log"


def test_export_is_deterministic(wdb, saved, tmp_path):  # noqa: F811
    a = EX.export_result(saved, tmp_path / "a")
    b = EX.export_result(saved, tmp_path / "b")
    assert tree_digest(Path(a["dest"])) == tree_digest(Path(b["dest"]))


# ---------------------------------------------------------------- the viewer
def test_viewer_is_self_contained_and_carries_the_stored_series(wdb, saved, tmp_path):  # noqa: F811
    d = Path(EX.export_result(saved, tmp_path / "exp")["dest"])
    html = (d / "viewer.html").read_text()
    plotly = EX.PLOTLY_FILE.read_text()
    assert html.count(plotly) == 1  # the vendored bundle is inlined whole
    page = html.replace(plotly, "")  # (the bundle itself mentions its CDN in strings; the page must not load anything)
    # booleans, not `in` on the 4.7 MB page, so a failure does not make pytest build a huge diff
    assert ("<script src" in page, "<link" in page, "cdn.plot.ly" in page) == (False, False, False)
    assert re.search(r"""(src|href)\s*=\s*["']https?:""", page) is None
    js = EX.VIEWER_JS.read_text()
    assert "fetch(" not in js and "XMLHttpRequest" not in js and "location.hash" not in js
    data = _embedded(html)
    rec, tabs = A.load_result(saved)
    series = AF.figure_series(rec, tabs)
    assert data["series"] == json.loads(json.dumps(A._jsonable(series)))
    assert data["captions"] == AF.captions(rec, series)
    assert data["record"]["figure_options"] == FO and data["record"]["table_sha256"] == rec["table_sha256"]
    for needle in ('id="view-analysis"', 'id="an-summary"', 'id="an-figs"', "no raw files"):
        assert (needle in page) is True, needle
    assert any("processing version v001" in p for p in data["provenance"])


def test_viewer_escapes_text_that_would_close_the_script(wdb, tmp_path):  # noqa: F811
    res = A.analyse(wdb, _sel(wdb, name="x</script><b>y"))
    p = A.save_result(wdb, res, name="esc")
    html = (Path(EX.export_result(p, tmp_path / "exp")["dest"]) / "viewer.html").read_text()
    data = _embedded(html)
    assert data["record"]["selection"]["name"] == "x</script><b>y"
    assert ("x</script><b>y" in html) is False


# ---------------------------------------------------------------- refusals
def test_export_refuses_bad_destinations_and_changed_tables(wdb, saved, tmp_path):  # noqa: F811
    for bad in (None, "", "  ", "relative/folder"):
        with pytest.raises(EX.ExportError):
            EX.export_result(saved, bad)
    full = tmp_path / "full"
    full.mkdir()
    (full / "keep.txt").write_text("mine")
    with pytest.raises(EX.ExportError, match="already has files"):
        EX.export_result(saved, full)
    assert [p.name for p in full.iterdir()] == ["keep.txt"]
    with pytest.raises(EX.ExportError, match="outside the database"):
        EX.export_result(saved, wdb.root / "analysis" / "my_export")
    assert not (wdb.root / "analysis" / "my_export").exists()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert EX.export_result(saved, empty)["files"] == EXPECTED  # an empty folder is fine
    pq = saved / "dfs_groups.parquet"
    pq.chmod(0o644)
    pq.write_bytes(pq.read_bytes() + b"x")
    with pytest.raises(ValueError):
        EX.export_result(saved, tmp_path / "after")
    assert not (tmp_path / "after").exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".after.")]  # the temporary folder is removed


# ---------------------------------------------------------------- route, screen and CLI
def test_export_route(client, wdb, saved, tmp_path):  # noqa: F811
    r = client.post(f"/api/analysis/results/{saved.name}/export", json={"dest": str(tmp_path / "viaroute")})
    assert r.status_code == 200 and r.json()["files"] == EXPECTED
    assert client.post(f"/api/analysis/results/{saved.name}/export", json={"dest": str(tmp_path / "viaroute")}).status_code == 400
    assert client.post(f"/api/analysis/results/{saved.name}/export", json={}).status_code == 400
    assert client.post(f"/api/analysis/results/{saved.name}/export", json={"dest": 3}).status_code == 400
    assert client.post(f"/api/analysis/results/{saved.name}/export", json={"dest": "rel"}).status_code == 400
    assert client.post("/api/analysis/results/missing/export", json={"dest": str(tmp_path / "x")}).status_code == 404
    assert client.post("/api/analysis/results/..%2Fpresets/export", json={"dest": str(tmp_path / "y")}).status_code == 404
    assert not (tmp_path / "x").exists() and not (tmp_path / "y").exists()


def test_page_has_the_export_control_only_for_saved_results(client):
    html = client.get("/").text
    assert 'id="an-export-row" hidden' in html and 'id="an-export-dest"' in html and 'id="an-export"' in html
    js = client.get("/static/analysis.js").text
    assert "/export`" in js and "st.openName" in js
    assert client.get("/static/viewer.js").status_code == 200


def test_cli_export(wdb, saved, tmp_path, capsys):  # noqa: F811
    base = ["--db", str(wdb.root)]
    assert cli.main(base + ["--json", "export", "--result", saved.name, "--out", str(tmp_path / "cli")]) == 0
    assert json.loads(capsys.readouterr().out)["files"] == EXPECTED
    assert cli.main(base + ["export", "--result", "missing", "--out", str(tmp_path / "c2")]) == 2
    assert cli.main(base + ["export", "--result", saved.name, "--out", str(tmp_path / "cli")]) == 2  # not empty
    with pytest.raises(SystemExit):
        cli.main(base + ["export", "--result", saved.name])


def test_log_axes_ignore_non_positive_limits_and_text_files_are_utf8(wdb, tmp_path):  # noqa: F811
    fo = {"axes": {"fig3": {"xmin": "0", "xmax": "1000"}, "fig4": {"ymin": "-1", "ymax": "10"}}}
    res = A.analyse(wdb, _sel(wdb, name="Bead_2 µ-test"))
    p = A.save_result(wdb, res, name="logaxes", figure_options=fo)
    rec, tabs = A.load_result(p)
    s = AF.figure_series(rec, tabs)
    fig3, _ = EX.draw_figure("fig3", s, rec)
    fig4, _ = EX.draw_figure("fig4", s, rec)
    assert fig3.axes[0].get_xlim()[0] > 0 and fig4.axes[0].get_ylim()[0] > 0  # the bad limits are ignored, auto range kept
    d = Path(EX.export_result(p, tmp_path / "exp")["dest"])
    for f in ("tables/fit.json", "tables/figure4_left_off.csv", "tables/dfs_groups.csv", "README.md", "viewer.html"):
        (d / f).read_bytes().decode("utf-8")
    assert (d / "tables" / "fit.json").read_bytes().endswith(b"\n")
    assert b"\r\n" not in (d / "tables" / "dfs_groups.csv").read_bytes()
    js = EX.VIEWER_JS.read_text()
    assert "must be positive with min < max" in js
