"""Per-distro sections: build queue, package build status and release status."""

import html
import json
from collections import defaultdict
from datetime import datetime, timezone

from ..layout import BUILD_SERVER
from ..store import Store
from .format import GLYPH, Row, Series, number, span, spark

STATUS_PAGE_STALE_HOURS = 6  # the buildfarm normally regenerates these every hour or so

def package_series(store: Store, since: int) -> dict[tuple[str, str, str], Series]:
    out: dict[tuple[str, str, str], Series] = defaultdict(list)
    for r in store.query(
        "SELECT ts, metric, labels, value FROM health_observation WHERE source = 'repo_status' "
        "AND ts >= ? ORDER BY ts", [since]):
        lab = json.loads(r["labels"])
        out[(lab["distro"], lab["column"], r["metric"])].append((r["ts"], r["value"]))
    return out


def queue_series(store: Store, since: int) -> dict[tuple[str, str], Series]:
    out: dict[tuple[str, str], Series] = defaultdict(list)
    for r in store.query(
        "SELECT ts, metric, labels, value FROM health_observation WHERE source = 'build_queue' "
        "AND ts >= ? ORDER BY ts", [since]):
        out[(json.loads(r["labels"])["distro"], r["metric"])].append((r["ts"], r["value"]))
    return out


def queue_section(distro: str, series: dict[tuple[str, str], Series]) -> str:
    total = series.get((distro, "queue_total"))
    if not total:
        return ""
    when = datetime.fromtimestamp(total[-1][0], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    rows = []
    for metric, label, fmt in (
            ("queue_total", "queued", number),
            ("queue_buildable", "waiting for an executor", number),
            ("queue_blocked", "blocked on upstream", number),
            ("queue_oldest_s", "oldest wait", lambda v: span(v / 86400) if v else "-")):
        pts = series.get((distro, metric)) or []
        rows.append(f"<tr><td>{label}</td><td>{spark(pts)}</td>"
                    f'<td class="v">{fmt(pts[-1][1]) if pts else "-"}</td></tr>')
    return ("<h3>Build queue</h3>"
            f'<p class="muted">Jobs queued on {BUILD_SERVER} as of {when}. <b>Blocked</b> jobs wait for an '
            "upstream job, as in a release cascade.</p>"
            f"<table>{''.join(rows)}</table>")


def page_age(distro: str, series: dict[tuple[str, str, str], Series], now: float) -> str:
    pts = series.get((distro, "", "page_generated_ts"))
    if not pts:
        return ""
    generated = pts[-1][1]
    age_days = (now - generated) / 86400
    stamp = datetime.fromtimestamp(generated, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    late = ' <span class="tag UNSTABLE">stale</span>' if age_days > STATUS_PAGE_STALE_HOURS / 24 else ""
    return (f'<p class="muted">Status page last generated <b>{stamp}</b> ({span(age_days)} ago){late}. '
            "Package data below is as of then.</p>")


def package_section(distro: str, series: dict[tuple[str, str, str], Series], failures: list[Row], now: float) -> str:
    cols = sorted({k[1] for k in series if k[0] == distro} - {""})
    rows = []
    for col in cols:
        unbuilt, failed, total = (series.get((distro, col, m), []) for m in
                                  ("pkgs_unbuilt", "pkgs_failed", "pkgs_total"))
        if not total:
            continue
        rows.append(
            f"<tr><td>{html.escape(col)}</td><td>{spark(unbuilt)}</td>"
            f'<td class="v">{number(unbuilt[-1][1] if unbuilt else 0)} / {number(total[-1][1])} unbuilt</td>'
            f'<td class="v">{number(failed[-1][1] if failed else 0)} failing</td></tr>')
    if not rows:
        return ""
    items = []
    for f in sorted(failures, key=lambda f: (f["jenkins"] != "FAILURE", f["first_seen"])):
        cls = f["jenkins"] if f["jenkins"] in GLYPH else "OTHER"
        age = (now - f["first_seen"]) / 86400
        items.append(
            f'<tr><td><a href="{html.escape(f["url"])}">{html.escape(f["pkg"])}</a></td>'
            f'<td>{html.escape(f["col"])}</td>'
            f'<td><span class="tag {cls}">{html.escape(f["jenkins"] or "unknown")}</span></td>'
            f'<td class="muted">{f["state"]}</td><td class="v muted">{age:.0f}d</td></tr>')
    detail = (f"<details><summary>{len(items)} unbuilt packages, red jobs first</summary>"
              f'<div class="scroll"><table class="pkgs">{"".join(items)}</table></div></details>'
              if items else "")
    return ("<h3>Package build status</h3>" + page_age(distro, series, now) +
            '<p class="muted">From the repo.ros2.org status page. <b>Unbuilt</b>: no repo has the current '
            "version. <b>Failing</b>: the Jenkins job is red; the rest are mostly aborted behind a failing "
            "dependency, or disabled.</p>"
            f"<table>{''.join(rows)}</table>{detail}")


def release_section(store: Store, distro: str, since: int) -> str:
    latest: dict[str, Row] = {}
    for r in store.query(
        "SELECT ts, metric, labels, value FROM health_observation WHERE source = 'release_status' "
        "AND ts >= ? AND json_extract(labels, '$.distro') = ? ORDER BY ts", [since, distro]):
        lab = json.loads(r["labels"])
        cur = latest.get(lab["repo"])
        if cur is None or cur["ts"] != r["ts"]:
            cur = latest[lab["repo"]] = {"ts": r["ts"], **lab}
        cur[r["metric"]] = r["value"]
    if not latest:
        return ""
    pending = {r: v for r, v in latest.items() if v["commits_since_release"] > 0}
    untagged = {r: v for r, v in latest.items() if not v["tag"]}
    current = {r: v for r, v in latest.items() if r not in pending and r not in untagged}
    most = max((v["commits_since_release"] for v in pending.values()), default=0)

    def table(repos: dict[str, Row], bars: bool = False) -> str:
        trs = []
        for repo, v in sorted(repos.items(), key=lambda kv: (-kv[1]["commits_since_release"], kv[0])):
            n, tag = v["commits_since_release"], v["tag"]
            org, name = repo.split("/", 1)
            cells = (f'<td><a href="https://github.com/{repo}"><span class="muted">{html.escape(org)}/</span>'
                     f"<b>{html.escape(name)}</b></a></td>"
                     f'<td><code>{html.escape(tag)}</code></td>' if tag else
                     f'<td><a href="https://github.com/{repo}">{html.escape(repo)}</a></td><td class="muted">none</td>')
            link = (f'<a href="https://github.com/{repo}/compare/{html.escape(tag)}...{html.escape(v["branch"])}">'
                    f"{number(n)}</a>") if tag else "-"
            # square root, so one huge backlog does not flatten every other bar
            bar = f'<span class="bar" style="width:{6 * (n / most) ** 0.5:.2f}rem"></span>' if bars else ""
            age = number(v["days_since_release"]) + "d" if tag else "-"
            trs.append(f'<tr>{cells}<td class="n">{link}{bar}</td><td class="v muted">{age}</td></tr>')
        head = "<tr><td>Repository</td><td>Latest tag</td><td>Commits since</td><td>Tag age</td></tr>"
        return f'<div class="scroll"><table class="sortable release">{head}{"".join(trs)}</table></div>'

    tiles = [(len(pending), "repos with unreleased commits", "warn" if pending else ""),
             (len(current), "repos up to date", ""),
             (number(sum(v["commits_since_release"] for v in pending.values())), "unreleased commits", "")]
    if untagged:
        tiles.append((len(untagged), "repos with no tag found", ""))
    out = "<h3>Release status</h3><div class=\"tiles\">" + "".join(
        f'<div class="tile {cls}"><span class="n">{n}</span><span class="l">{label}</span></div>'
        for n, label, cls in tiles) + "</div>"
    if pending:
        out += "<h4>Needs a release</h4>" + table(pending, bars=True)
    for repos, label in ((untagged, "with no tag found"), (current, "up to date")):
        if repos:
            out += f"<details><summary>{len(repos)} repos {label}</summary>{table(repos)}</details>"
    return out


def subtabs(slug: str, packages: str, release: str) -> str:
    """Package build status and release status as peers; `#<distro>/release` opens the second."""
    if not (packages and release):
        return packages + release
    views = [("", "Package build status", packages), ("release", "Release status", release)]
    links = "".join(f'<a role="tab" data-view="{v}" href="#{slug}{"/" + v if v else ""}">{label}</a>'
                    for v, label, _ in views)
    bodies = "".join(f'<div class="view" data-view="{v}">{body}</div>' for v, _, body in views)
    return f'<nav class="subtabs" role="tablist">{links}</nav>{bodies}'
