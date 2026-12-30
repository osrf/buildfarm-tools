"""Assemble the page. A source nothing else draws gets a generic table of its metrics, so a new
collector shows up without any work here."""

import html
import json
import time
from collections import defaultdict
from collections.abc import Collection, Sequence
from pathlib import Path

from ..alerts import Alert, Thresholds, evaluate
from ..collector import discover
from ..layout import BUILD_SERVER, CI_SERVER, Distro
from ..store import Store
from .distro import package_section, package_series, queue_section, queue_series, release_section, subtabs
from .failing_tests import failing_tests
from .format import WINDOW_DAYS, Row, Series, number, spark
from .github import ROSDISTRO_REPO, github_queue, repositories_table
from .matrix import LEGEND, load_matrix, matrix

TEMPLATE = Path(__file__).with_name("template.html")

def generic_table(rows: list[Row]) -> str:
    series: dict[tuple[str, str], Series] = defaultdict(list)
    for r in rows:
        series[(r["metric"], r["labels"])].append((r["ts"], r["value"]))
    trs = []
    for (metric, labels), pts in series.items():
        label = metric + (f" {json.loads(labels)}" if labels != "{}" else "")
        trs.append(f"<tr><td>{html.escape(label)}</td><td>{spark(pts)}</td>"
                   f'<td class="v">{number(pts[-1][1])}</td></tr>')
    return f"<table>{''.join(trs)}</table>"


def alerts_button(alerts: list[Alert]) -> str:
    worst = "bad" if any(a.severity == "bad" for a in alerts) else "warn" if alerts else "none"
    return (f'<button id="alerts-btn" class="{worst}" type="button" aria-controls="alerts" aria-expanded="false">'
            f'Alerts <span class="n">{len(alerts)}</span></button>')


def alerts_aside(alerts: list[Alert]) -> str:
    items = []
    for a in alerts:
        title = html.escape(a.title)
        if a.url:
            title = f'<a href="{html.escape(a.url)}">{title}</a>'
        detail = f' <span class="muted">{html.escape(a.detail)}</span>' if a.detail else ""
        key = html.escape(a.key or a.title, quote=True)
        items.append(
            f'<li class="{a.severity}" data-key="{key}" data-sev="{a.severity}"><b>{a.severity.upper()}</b> '
            f'{title}{detail} <a class="muted" href="#{a.tab}">[{html.escape(a.tab)}]</a>'
            '<button class="dismiss" type="button" title="Dismiss until it gets worse">×</button></li>')
    return (f'<aside class="side" id="alerts" aria-label="Alerts"><button class="close" type="button" '
            f'aria-label="Close alerts">×</button><h2>Alerts (<span class="count">{len(alerts)}</span>)</h2>'
            f'<p class="ok-note none"{" hidden" if alerts else ""}>No alerts firing.</p>'
            f'<ul class="alerts">{"".join(items)}</ul>'
            '<button class="toggle" type="button" hidden></button></aside>')


def tab(slug: str, label: str, content: str, failing: int = 0) -> tuple[str, str]:
    badge = f'<span class="badge" title="jobs whose latest build failed">{failing} ✗</span>' if failing else ""
    link = f'<a role="tab" href="#{slug}">{html.escape(label)}{badge}</a>'
    return link, f'<section class="panel" id="{slug}"><h2>{html.escape(label)}</h2>{content}</section>'


def render(store: Store, out_dir: str | Path, distros: Sequence[Distro],
           thresholds: Thresholds | None = None, collectors: Collection[str] | None = None,
           now: float | None = None) -> Path:
    """Write `out_dir`/index.html. `collectors` names the configured collectors; failures of
    others are ignored."""
    now = time.time() if now is None else now
    thresholds = thresholds or Thresholds()
    for cls in discover().values():  # sections query tables whose collector may never have run
        store.ensure(cls.schema)
    alerts = evaluate(store, now, distros, thresholds, collectors)
    matrices = load_matrix(store, now)
    series = package_series(store, int(now) - WINDOW_DAYS * 86400)
    queue = queue_series(store, int(now) - WINDOW_DAYS * 86400)
    failures: dict[str, list[Row]] = defaultdict(list)
    for f in store.query(
        "SELECT distro, col, pkg, state, jenkins, version, url, first_seen FROM health_pkg_failure "
        "WHERE resolved IS NULL ORDER BY first_seen"):
        failures[f["distro"]].append(f)

    tabs: list[tuple[str, str]] = []

    jobs = matrices.pop((CI_SERVER, "nightly"), None)
    if jobs:
        table, failing = matrix(jobs, now)
        tabs.append(tab("ci", CI_SERVER, LEGEND + table + failing_tests(store, CI_SERVER, now), failing))

    for distro, view, label in distros:
        jobs = matrices.pop((BUILD_SERVER, view), None)
        content, failing = "", 0
        if jobs:
            table, failing = matrix(jobs, now)
            content += f"<h3>{view} nightly jobs on {BUILD_SERVER}</h3>" + LEGEND + table
        content += queue_section(distro, queue)
        content += subtabs(distro, package_section(distro, series, failures.get(distro, []), now),
                            release_section(store, distro, int(now) - WINDOW_DAYS * 86400))
        if content:
            tabs.append(tab(distro, f"{label} ({view})", content, failing))

    if content := repositories_table(store, int(now) - WINDOW_DAYS * 86400):
        tabs.append(tab("repos", "Repositories", content))

    # Anything left: other Jenkins sections, then generic metric sources. Views of distros that
    # are no longer configured are left out while their history ages out.
    for (server, grp), jobs in sorted(matrices.items()):
        if server == BUILD_SERVER:
            continue
        table, failing = matrix(jobs, now)
        tabs.append(tab(f"{server}-{grp}".replace(".", "-"), f"{server} {grp}", LEGEND + table, failing))
    by_source: dict[str, list[Row]] = defaultdict(list)
    for r in store.query(
        "SELECT ts, source, metric, labels, value FROM health_observation WHERE ts >= ? "
        "ORDER BY source, metric, labels, ts", [int(now) - WINDOW_DAYS * 86400]):
        if r["source"] not in ("repo_status", "build_queue", "ros2_repos", "release_status"):  # drawn above
            by_source[r["source"]].append(r)

    # rosdistro first, then every other GitHub repo ("owner/name") that is being tracked.
    repos = [s_ for s_ in by_source if s_ == "rosdistro" or "/" in s_]
    repos.sort(key=lambda s_: (s_ != "rosdistro", s_))
    if repos:
        body = "".join(
            github_queue(ROSDISTRO_REPO if src == "rosdistro" else src, by_source.pop(src), now, thresholds,
                   flag_stale=src == "rosdistro") for src in repos)
        body += (f'<p class="muted">Tiles and values link to the matching search on github.com. '
                 f"Trend lines cover the last {WINDOW_DAYS} days.</p>")
        tabs.append(tab("github", "GitHub", body))
    for source, rows in sorted(by_source.items()):
        tabs.append(tab(source, source, f'<p class="muted">Last {WINDOW_DAYS} days.</p>' + generic_table(rows)))

    page = TEMPLATE.read_text(encoding="utf-8").replace("%UPDATED%", time.strftime("%Y-%m-%d %H:%M", time.gmtime(now))).replace(
        "%TABS%", "".join(t[0] for t in tabs)).replace(
        "%PANELS%", "".join(t[1] for t in tabs) or "<p>No data yet.</p>").replace(
        "%ALERTS%", alerts_aside(alerts)).replace("%ALERTBTN%", alerts_button(alerts))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "index.html"
    path.write_text(page, encoding="utf-8")
    return path
