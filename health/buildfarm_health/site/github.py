"""GitHub queue health and the per-repository table."""

import html
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from ..alerts import Thresholds
from ..store import Store
from .format import Row, Series, number, search_url, span, spark

ROSDISTRO_REPO = "ros/rosdistro"


def github_queue(repo: str, rows: list[Row], now: float, t: Thresholds, flag_stale: bool = False) -> str:
    """Open PR (and, where collected, issue) health of one GitHub repo; every number links to the
    matching GitHub search."""
    series: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for r in rows:
        series[r["metric"]].append((r["ts"], r["value"]))
    latest = {m: pts[-1][1] for m, pts in series.items()}

    def day(n: int) -> str:
        return (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d")

    def pr(q: str) -> str:
        return search_url(repo, q)

    def issue(q: str) -> str:
        return search_url(repo, q, "issues")

    oldest_pr = "is:pr is:open sort:created-asc"
    oldest_issue = "is:issue is:open sort:created-asc"

    days = latest.get("days_since_last_merge")
    stale = ("bad" if days >= t.rosdistro_days_since_merge_bad else
             "warn" if days >= t.rosdistro_days_since_merge_warn else "") if flag_stale and days is not None else ""
    tiles = [  # (metric, label, formatter, url, severity)
        ("open_prs", "open PRs", None, pr("is:pr is:open"), ""),
        ("open_prs_unreviewed", "open PRs, no review or comment", None,
         pr("is:pr is:open draft:false review:none comments:0"), ""),
        ("merged_7d", "PRs merged in 7 days", None, pr(f"is:pr is:merged merged:>={day(7)}"), ""),
        ("merged_30d", "PRs merged in 30 days", None, pr(f"is:pr is:merged merged:>={day(30)}"), ""),
        ("days_since_last_merge", "since last merge", span, pr("is:pr is:merged sort:updated-desc"), stale),
        ("open_issues", "open issues", None, issue("is:issue is:open"), ""),
        ("open_issues_no_reply", "open issues, no reply", None, issue("is:issue is:open comments:0"), ""),
        ("issues_opened_7d", "issues opened in 7 days", None, issue(f"is:issue created:>={day(7)}"), ""),
        ("issues_closed_7d", "issues closed in 7 days", None, issue(f"is:issue is:closed closed:>={day(7)}"), ""),
        ("issues_closed_30d", "issues closed in 30 days", None, issue(f"is:issue is:closed closed:>={day(30)}"), ""),
    ]
    out = []
    for metric, label, fmt, url, sev in tiles:
        if metric not in latest:
            continue
        value = fmt(latest[metric]) if fmt else number(latest[metric])
        out.append(f'<a class="tile {sev}" href="{html.escape(url)}"><span class="n">{value}</span>'
                   f'<span class="l">{label}</span>{spark(series[metric], 200)}</a>')

    facts = []
    for metric, label, url in [
        ("open_pr_age_p50_days", "Median open PR age", pr(oldest_pr)),
        ("open_pr_age_p90_days", "90th percentile open PR age", pr(oldest_pr)),
        ("open_pr_age_max_days", "Oldest open PR", pr(oldest_pr)),
        ("time_to_merge_p50_days", "Median PR time to merge (last 30 days)", pr(f"is:pr is:merged merged:>={day(30)}")),
        ("open_issue_age_p50_days", "Median open issue age", issue(oldest_issue)),
        ("open_issue_age_p90_days", "90th percentile open issue age", issue(oldest_issue)),
        ("open_issue_age_max_days", "Oldest open issue", issue(oldest_issue)),
    ]:
        if metric in latest:
            facts.append(f"<tr><td>{label}</td><td class=\"v\"><a href=\"{html.escape(url)}\">"
                         f"{span(latest[metric])}</a></td></tr>")
    return (f'<h3><a href="https://github.com/{repo}">{html.escape(repo)}</a></h3>'
            f'<div class="tiles">{"".join(out)}</div><table class="facts">{"".join(facts)}</table>')


def repositories_table(store: Store, since: int) -> str:
    series: dict[str, dict[str, Series]] = defaultdict(lambda: defaultdict(list))
    for r in store.query(
        "SELECT ts, metric, labels, value FROM health_observation WHERE source = 'ros2_repos' "
        "AND ts >= ? ORDER BY ts", [since]):
        series[json.loads(r["labels"])["repo"]][r["metric"]].append((r["ts"], r["value"]))
    if not series:
        return ""
    cols = [("open_issues", "Open issues"), ("open_prs", "Open PRs"),
            ("issues_closed_7d", "Issues closed (7d)"), ("prs_closed_7d", "PRs closed (7d)")]
    head = "<tr><td>Repository</td>" + "".join(f"<td>{label}</td>" for _, label in cols) + "</tr>"
    trs = []
    for repo, m in sorted(series.items()):
        cells = "".join(f'<td class="v">{number(m[k][-1][1]) if m.get(k) else "-"} {spark(m.get(k, []), 80)}</td>'
                        for k, _ in cols)
        trs.append(f'<tr><td><a href="https://github.com/{repo}">{html.escape(repo)}</a></td>{cells}</tr>')
    return f'<div class="scroll"><table class="sortable">{head}{"".join(trs)}</table></div>'
