"""Shipped-asset contracts that the Python build depends on.

These guard the two failure modes that are invisible to Python unit tests: the
session list grid drifting out of sync between header and rows, and an asset
reaching for the network.
"""
from __future__ import annotations

import re

from retro.dashboard.build import ASSETS_DIR
from retro.dashboard.facts import COLUMNS, FLAGS

CSS = (ASSETS_DIR / "app.css").read_text(encoding="utf-8")
VIEWS = (ASSETS_DIR / "views.js").read_text(encoding="utf-8")
CORE = (ASSETS_DIR / "core.js").read_text(encoding="utf-8")
APP = (ASSETS_DIR / "app.js").read_text(encoding="utf-8")
TASKS = (ASSETS_DIR / "tasks.js").read_text(encoding="utf-8")
EVALS = (ASSETS_DIR / "evals.js").read_text(encoding="utf-8")
INDEX = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")


def session_column_classes() -> list[str]:
    block = VIEWS[VIEWS.index("var SESSION_COLUMNS = ["): VIEWS.index("views.sessions = function")]
    return [match.split()[0] for match in re.findall(r'cls:\s*"([^"]+)"', block)]


def grid_templates() -> list[tuple[str, list[str], set[str]]]:
    """(label, columns, hidden cell classes) for the base rule and each breakpoint."""
    templates: list[tuple[str, list[str], set[str]]] = []
    base = re.search(r"\.sessionlist\s*\{\s*--cols:\s*([^;]+);", CSS)
    assert base, "the session list must declare a --cols template"
    templates.append(("base", split_template(base.group(1)), set()))
    for block in re.finditer(r"@media \(max-width: (\d+)px\) \{(.*?)\n\}", CSS, re.S):
        body = block.group(2)
        cols = re.search(r"--cols:\s*([^;]+);", body)
        if not cols:
            continue
        hidden = set()
        for rule in re.finditer(r"([^{}]+)\{\s*display:\s*none;\s*\}", body):
            for selector in rule.group(1).split(","):
                selector = selector.strip()
                if selector.startswith(".c-"):
                    hidden.add(selector[1:])
        templates.append((block.group(1) + "px", split_template(cols.group(1)), hidden))
    return templates


def split_template(value: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current = ""
    for char in value.strip():
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char.isspace() and depth == 0:
            if current:
                parts.append(current)
                current = ""
            continue
        current += char
    if current:
        parts.append(current)
    return parts


def test_every_breakpoint_has_one_track_per_visible_cell():
    classes = session_column_classes()
    assert len(classes) == 8
    for label, columns, hidden in grid_templates():
        visible = [cls for cls in classes if not any(part in hidden for part in cls.split())]
        assert len(columns) == len(visible), (
            f"{label}: {len(columns)} grid tracks for {len(visible)} visible cells"
        )


def test_the_title_is_the_only_flexible_track():
    classes = session_column_classes()
    for label, columns, hidden in grid_templates():
        flexible = [column for column in columns if "fr" in column]
        assert len(flexible) == 1, f"{label}: expected exactly one flexible column"
        assert flexible[0].startswith("minmax(0,"), f"{label}: flexible column must be able to shrink"
        visible = [cls for cls in classes if not any(part in hidden for part in cls.split())]
        assert visible[columns.index(flexible[0])].startswith("c-title")


def test_narrow_breakpoints_keep_the_title_and_drop_wide_columns():
    for label, _, hidden in grid_templates():
        assert "c-title" not in hidden, f"{label}: the title must never be hidden"
    hidden_sets = [hidden for _, _, hidden in grid_templates()]
    assert hidden_sets[0] == set()
    assert hidden_sets[-1] >= {"c-agent", "c-project", "c-duration", "c-turns"}


def test_rows_and_header_share_one_template():
    assert re.search(r"\.listhead,\s*\.listrow\s*\{[^}]*grid-template-columns:\s*var\(--cols\)", CSS, re.S)
    assert ".listrow > * {" in CSS
    assert "text-overflow: ellipsis" in CSS
    assert "min-width: 0" in CSS


def test_tables_are_responsive():
    assert ".table-wrap { overflow-x: auto" in CSS
    assert "table.stack thead { display: none; }" in CSS
    assert 'content: attr(data-label)' in CSS
    assert '"data-label": labels[index]' in CORE


def test_hidden_elements_cannot_swallow_clicks():
    # .banner and .modal set display, so [hidden] needs an explicit rule.
    assert "[hidden] { display: none !important; }" in CSS
    for selector in (".banner {", ".modal {"):
        assert selector in CSS
    assert CSS.index("[hidden] { display: none !important; }") < CSS.index(".banner {")


def test_assets_never_reach_the_network():
    for asset in (CSS, VIEWS, CORE, APP, EVALS, INDEX):
        assert "fetch(" not in asset
        assert "innerHTML" not in asset
        for url in re.findall(r"https?://[^\s\"')]+", asset):
            assert url.startswith("http://www.w3.org/"), url
    assert 'type="module"' not in INDEX
    assert TASKS.count("fetch(") == 1
    assert 'global.fetch("/api/" + path' in TASKS
    assert 'options.headers["X-Retro-Control-Token"] = auth' in TASKS
    assert 'global.location.protocol === "http:"' in TASKS
    assert "innerHTML" not in TASKS
    assert not re.findall(r"https?://[^\s\"')]+", TASKS)


def test_client_constants_match_the_python_fact_table():
    for name in COLUMNS:
        assert f"COL.{name}" in CORE or f'COL["{name}"]' in CORE or name in ("events", "unknown", "active")
    for flag in ("excluded", "interactive", "automated", "subagent", "signals"):
        assert flag in FLAGS
        assert f'"{flag}"' in CORE


def test_excluded_payload_is_lazy():
    assert "function loadExcluded(done)" in CORE
    assert "shards.excluded" in CORE
    assert "dict_tail" in CORE
    assert CORE.count("C.loadExcluded") == 0
    assert VIEWS.count("C.loadExcluded()") >= 3


def test_assets_are_listed_in_the_shell():
    assert ASSETS_DIR.is_dir()
    referenced = set(re.findall(r'(?:src|href)="assets/([^"]+)"', INDEX))
    on_disk = {
        path.name
        for path in ASSETS_DIR.iterdir()
        if path.is_file() and path.suffix in {".js", ".css"} and path.name != "index.html"
    }
    assert referenced == on_disk


def test_asset_payload_stays_small():
    total = sum(path.stat().st_size for path in ASSETS_DIR.iterdir() if path.is_file())
    assert total < 250 * 1024
    assert (ASSETS_DIR / "tasks.js").stat().st_size < 40 * 1024
    assert (ASSETS_DIR / "index.html").stat().st_size < 8 * 1024


def test_tasks_and_evals_navigation_is_integrated_and_lazy():
    assert 'href="#/tasks" data-route="tasks">Tasks' in INDEX
    assert 'href="#/evals" data-route="evals">Evals' in INDEX
    assert "#/experiments" not in INDEX and "#/generated" not in INDEX
    assert INDEX.index("assets/views.js") < INDEX.index("assets/tasks.js") < INDEX.index("assets/evals.js")
    assert INDEX.index("assets/evals.js") < INDEX.index("assets/app.js")
    assert "C.loadShard" in TASKS
    assert "data/taskgen/index.js" not in INDEX
