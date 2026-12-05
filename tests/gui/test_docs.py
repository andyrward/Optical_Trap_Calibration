"""The GUI user guide and the top-level README stay true to the code (no data, only files in the repository).

Checks: every relative link (and every in-page anchor of the guide) resolves; the commands, options, extras and fit
models the guide names are real; the settings tables match the defaults in the code; ``web_app.py`` is described as
deprecated while it is still in the repository; the README points to the guide and describes the CI correctly; and a
figure image in the guide has a numbered caption directly below it and is cited by number in the text."""
import importlib
import importlib.util
import re
from pathlib import Path

import pytest

from optical_trap_gui import cli
from optical_trap_gui.core import calibration
from optical_trap_gui.server import app as server_app

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs" / "gui" / "README.md"
README = ROOT / "README.md"


# ---------------------------------------------------------------- helpers
def _split_fences(text: str):
    """(prose, code_blocks): prose has the fenced blocks removed."""
    prose, blocks, cur, fence = [], [], [], False
    for line in text.split("\n"):
        if line.startswith("```"):
            if fence:
                blocks.append("\n".join(cur))
                cur = []
            fence = not fence
            continue
        (cur if fence else prose).append(line)
    return "\n".join(prose), blocks


def _slug(heading: str) -> str:
    h = heading.strip().lower().replace("`", "")
    h = re.sub(r"[^\w\- ]", "", h)
    return h.replace(" ", "-")


def anchors(text: str) -> set[str]:
    prose, _ = _split_fences(text)
    seen: dict[str, int] = {}
    out = set()
    for m in re.finditer(r"^#{1,6} +(.*?) *$", prose, flags=re.M):
        s = _slug(m.group(1))
        n = seen.get(s, 0)
        seen[s] = n + 1
        out.add(s if n == 0 else f"{s}-{n}")
    return out


def links(text: str) -> list[str]:
    prose, _ = _split_fences(text)
    prose = re.sub(r"`[^`\n]*`", "", prose)  # a link-looking string inside inline code is not a link
    return [m.group(1) for m in re.finditer(r"\]\(([^)\s]+)\)", prose)]


def broken_links(doc: Path, check_anchors_in: tuple[Path, ...] = ()) -> list[str]:
    bad = []
    for target in links(doc.read_text()):
        if re.match(r"^[a-z]+:", target):
            continue
        path, _, frag = target.partition("#")
        dest = doc if not path else (doc.parent / path).resolve()
        if path and not dest.exists():
            bad.append(f"{doc.name}: {target} (no such file)")
            continue
        if frag and dest in [p.resolve() for p in check_anchors_in] and frag not in anchors(dest.read_text()):
            bad.append(f"{doc.name}: {target} (no such heading)")
    return bad


def figure_problems(text: str) -> list[str]:
    """Each ``![alt](src)`` must be followed by a caption paragraph ``Figure N. ...`` (not just alt text), and every
    figure number must also be cited in the text outside its caption."""
    lines = text.split("\n")
    problems, captions = [], {}
    for i, line in enumerate(lines):
        if not re.match(r"^!\[[^\]]*\]\([^)]+\)\s*$", line):
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        m = re.match(r"^\*{0,2}Figure (\d+)\.", lines[j]) if j < len(lines) else None
        if not m:
            problems.append(f"line {i + 1}: the image has no 'Figure N.' caption paragraph directly below it")
        else:
            captions[int(m.group(1))] = j
    for n, j in captions.items():
        rest = "\n".join(l for k, l in enumerate(lines) if k != j)
        if not re.search(rf"Figure {n}\b", rest):
            problems.append(f"Figure {n} is never cited in the text")
    return problems


def cli_commands(text: str) -> list[list[str]]:
    """Token lists of every ``python -m optical_trap_gui.cli ...`` line in the guide's code blocks."""
    _, blocks = _split_fences(text)
    out = []
    for block in blocks:
        for line in block.split("\n"):
            m = re.match(r"^\s*python -m optical_trap_gui\.cli (.*)$", line)
            if m:
                out.append(re.sub(r"\s+#.*$", "", m.group(1)).split())
    return out


def _subparsers():
    parser = cli.build_parser()
    action = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    return parser, action.choices


def _options(parser) -> set[str]:
    return {o for a in parser._actions for o in a.option_strings}


# ---------------------------------------------------------------- links
def test_guide_and_readme_links_resolve():
    bad = broken_links(GUIDE, check_anchors_in=(GUIDE,)) + broken_links(README, check_anchors_in=(GUIDE,))
    assert not bad, "\n".join(bad)


def test_the_link_checker_catches_a_missing_file_and_a_missing_heading(tmp_path):
    (tmp_path / "a.md").write_text("# Title\n\nSee [b](b.md), [c](a.md#nowhere) and [d](a.md#title).\n")
    bad = broken_links(tmp_path / "a.md", check_anchors_in=(tmp_path / "a.md",))
    assert len(bad) == 2 and "b.md" in bad[0] and "nowhere" in bad[1]


def test_slugs_match_the_github_rule_for_the_headings_the_guide_links_to():
    a = anchors(GUIDE.read_text())
    for want in ("try-it-on-1119-and-1202", "web_apppy-is-deprecated", "the-noise-floor-fit", "calibration-fit-menu"):
        assert want in a


def test_every_contents_entry_points_to_a_heading():
    text = GUIDE.read_text()
    contents = text.split("## Contents")[1].split("\n## ")[0]
    targets = re.findall(r"\]\(#([^)]+)\)", contents)
    assert len(targets) >= 15
    assert not [t for t in targets if t not in anchors(text)]


# ---------------------------------------------------------------- commands
def test_advertised_commands_are_real():
    text = GUIDE.read_text()
    readme = README.read_text()
    py = ROOT / "pyproject.toml"
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        tomllib = pytest.importorskip("tomli")
    meta = tomllib.loads(py.read_text())
    assert meta["project"]["scripts"]["otc-gui"] == "optical_trap_gui.server:main"
    module, _, func = meta["project"]["scripts"]["otc-gui"].partition(":")
    assert callable(getattr(importlib.import_module(module), func))
    assert importlib.util.find_spec("optical_trap_gui.server.__main__") is not None
    extras = meta["project"]["optional-dependencies"]
    for doc in (text, readme):
        for extra in re.findall(r"pip install -e ['\"]\.\[([a-z,]+)\]['\"]", doc):
            assert all(e in extras for e in extra.split(",")), extra
    assert "pip install -e '.[web]'" in text and "pip install -e '.[web]'" in readme
    assert "otc-gui" in text and "otc-gui" in readme and "python -m optical_trap_gui.server" in text


def test_cli_subcommands_and_options_in_the_guide_exist():
    parser, subs = _subparsers()
    commands = cli_commands(GUIDE.read_text())
    assert len(commands) >= 12
    top = _options(parser)
    seen = set()
    for tokens in commands:
        i = 0
        while tokens[i].startswith("--"):          # global options such as --db <folder>
            assert tokens[i] in top, tokens[i]
            i += 2
        for name in tokens[i].split("|"):          # 'reject|skip'
            assert name in subs, f"unknown subcommand {name!r}"
            seen.add(name)
            opts = _options(subs[name]) | top
            for tok in tokens[i + 1:]:
                for flag in re.findall(r"--[a-z][a-z-]*", tok):
                    assert flag in opts, f"{name} has no option {flag}"
    for name in ("scan", "export", "serve", "analyze", "calibration", "process", "commit"):
        assert name in seen


def test_the_guide_names_every_cli_subcommand():
    _, subs = _subparsers()
    text = GUIDE.read_text()
    # A complete backticked name is `name` or `name ...` (not a prefix of `namex` or `skipped`).
    # `cli {n}` covers a code-block line; `|skip ` covers `reject|skip`.
    missing = [n for n in subs if f"cli {n}" not in text and not re.search(rf"`{re.escape(n)}(?:`|\s)", text)
               and f"|{n} " not in text]
    assert not missing, missing


def test_server_options_in_the_guide_exist():
    opts = _options(server_app.build_parser())
    for flag in ("--port", "--db", "--config", "--no-browser"):
        assert flag in opts and f"`{flag}`" in GUIDE.read_text()


def test_the_calibration_fit_choice_is_spelled_as_in_the_code():
    text = GUIDE.read_text()
    assert f"`{calibration.NOISE_FIT}`" in text and f"`{calibration.LEGACY_FIT}`" in text
    assert f"scan --cal-setting fit_model={calibration.LEGACY_FIT}" in text
    assert calibration.NOISE_FIT == calibration.CalibrationSettings().fit_model
    assert f"{calibration.MODEL_KBT}" in text and f"{calibration.MODEL_EXPOSURE_S * 1e3:.3f} ms" in text
    n = calibration.MODEL_N_ALIAS
    assert f"\\sum_{{j=-{n}}}^{{{n}}}" in text


def test_settings_tables_match_the_defaults_in_the_code():
    defaults = calibration.CalibrationSettings()
    checked = 0
    for row in GUIDE.read_text().split("\n"):
        m = re.match(r"^\| `([a-z_0-9]+)` \| ([0-9.e+-]+) \|", row)
        if m and hasattr(defaults, m.group(1)):
            assert float(m.group(2)) == pytest.approx(float(getattr(defaults, m.group(1)))), row
            checked += 1
    assert checked >= 6


# ---------------------------------------------------------------- web_app.py and the README
def test_web_app_is_described_as_deprecated_and_is_still_kept():
    guide, readme = GUIDE.read_text(), README.read_text()
    assert "## web_app.py is deprecated" in guide and "**deprecated**" in guide
    row = next(l for l in readme.split("\n") if l.startswith("| `web_app.py`"))
    assert "deprecated" in row.lower() and "otc-gui" in row and "docs/gui/README.md" in row
    assert (ROOT / "web_app.py").exists() and (ROOT / "templates" / "index.html").exists()
    assert '"web_app"' in (ROOT / "pyproject.toml").read_text()
    assert "otc-gui" in guide.split("## web_app.py is deprecated")[1].split("\n# ")[0]


def test_readme_points_to_the_guide_and_describes_the_ci():
    readme = README.read_text()
    assert "docs/gui/README.md" in readme and "otc-gui" in readme
    assert "do not yet run the test" not in " ".join(readme.split())
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text()
    assert "pull_request" in workflow and "python -m pytest" in workflow and '"3.10"' in workflow
    note = " ".join(readme.split("### CI note")[1].split("\n## ")[0].split())
    assert "tests.yml" in note and "pull request" in note and "push to `main`" in note


def test_there_is_a_single_guide():
    assert not (ROOT / "USER_GUIDE.md").exists() and not (ROOT / "docs" / "gui" / "USER_GUIDE.md").exists()


# ---------------------------------------------------------------- figures
def test_guide_figures_have_captions_below_and_are_cited():
    assert figure_problems(GUIDE.read_text()) == []


def test_the_figure_check_catches_the_usual_mistakes():
    good = "Figure 1 shows the trace.\n\n![x](a.png)\n\nFigure 1. The trace.\n"
    assert figure_problems(good) == []
    assert figure_problems("Text.\n\nFigure 1. Above the image.\n\n![alt text only](a.png)\n\nMore text.\n")
    assert figure_problems("![x](a.png)\n\nFigure 1. Never cited.\n") == ["Figure 1 is never cited in the text"]
