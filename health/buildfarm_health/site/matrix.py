"""The job-by-day build matrix."""

import html
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from ..store import Store
from .format import GLYPH, MATRIX_DAYS, WINDOW_DAYS, Row, job_url, run_time

Jobs = dict[str, dict[date, list[Row]]]  # job -> day -> builds

# A section whose jobs run on fewer than this share of recent calendar days (Lci runs every
# few days) shows only the days that had builds, instead of a mostly empty grid.
DAILY_COVERAGE = 0.7


def cell(builds: list[Row]) -> str:
    """Latest build of the day links to Jenkins; extra same-day builds show as a count."""
    b = max(builds, key=lambda x: x["ts"])
    infra = b["result"] == "FAILURE" and b.get("kind") == "infra"
    cls = "INFRA" if infra else b["result"] if b["result"] in GLYPH else "OTHER"
    tests = ""
    if b["total"] is not None:
        tests = f" · {b['fail']} failed / {b['total']} tests"
    title = f"{'INFRA FAILURE (' + (b.get('reason') or 'infrastructure') + ')' if infra else b['result']} " \
            f"#{b['number']}{tests} · {run_time(b['duration_s'])}"
    if b.get("kind") == "code" and b.get("reason"):  # why a real failure failed, when the console said
        title += f" · {b['reason']}"
    if len(builds) > 1:
        title += f" · {len(builds)} builds that day"
    extra = f"<sup>{len(builds)}</sup>" if len(builds) > 1 else ""
    return (f'<td><a class="c {cls}" href="{html.escape(b["url"])}" '
            f'title="{html.escape(title)}">{GLYPH.get(cls, "?")}{extra}</a></td>')


def day_columns(jobs: Jobs, now: float) -> tuple[list[date], bool]:
    """-> (days newest first, collapsed). Daily sections show the last MATRIX_DAYS calendar days;
    sparse ones show their last MATRIX_DAYS days that had any build."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    calendar = [today - timedelta(days=i) for i in range(MATRIX_DAYS)]
    ran = {d for by_day in jobs.values() for d in by_day}
    if sum(d in ran for d in calendar) / MATRIX_DAYS >= DAILY_COVERAGE:
        return calendar, False
    return sorted(ran, reverse=True)[:MATRIX_DAYS], True


def matrix(jobs: Jobs, now: float) -> tuple[str, int]:
    """-> (html, number of jobs whose most recent build failed)."""
    days, collapsed = day_columns(jobs, now)
    head = "".join(f'<th title="{d:%Y-%m-%d}">{d:%m-%d}<br>{d:%a}</th>' for d in days)
    body, failing, infra_count = [], 0, 0
    for job, by_day in sorted(jobs.items()):
        everything = [b for day in by_day.values() for b in day]
        real = [b for b in everything if b.get("kind") != "infra"] or everything
        failing += max(real, key=lambda b: b["ts"])["result"] == "FAILURE"
        infra_count += sum(1 for b in everything if b["result"] == "FAILURE" and b.get("kind") == "infra")
        cells = "".join(cell(by_day[d]) if d in by_day else "<td></td>" for d in days)
        body.append(
            f'<tr><th class="job"><a href="{html.escape(job_url(everything[0]["url"]))}">'
            f"{html.escape(job)}</a></th>{cells}</tr>")
    note = ('<p class="muted">These jobs do not run daily: only days with builds are shown.</p>'
            if collapsed else "")
    if infra_count:
        note += (f'<p class="muted">{infra_count} failed build(s) in this view were infrastructure failures '
                 "(shown as ↯) and are excluded from failure streaks and the tab badge.</p>")
    table = (f'{note}<div class="scroll"><table class="matrix"><tr><th></th>{head}</tr>'
             f'{"".join(body)}</table></div>')
    return table, failing


LEGEND = ('<p class="legend muted"><span>✓ success</span><span>! unstable (test failures)</span>'
          "<span>✗ failed</span><span>↯ infrastructure failure</span><span>● running</span><span>– aborted</span>"
          "<span>days are UTC; cells link to the build in Jenkins</span></p>")


def load_matrix(store: Store, now: float) -> dict[tuple[str, str], Jobs]:
    since = int(now) - WINDOW_DAYS * 86400
    sections: defaultdict[tuple[str, str], Jobs] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for r in store.query(
        "SELECT b.server, b.grp, b.job, b.number, b.ts, b.result, b.duration_s, b.fail, b.total, b.url, "
        "c.kind, c.reason FROM health_build b LEFT JOIN health_build_class c USING (server, job, number) "
        "WHERE b.ts >= ? ORDER BY b.server, b.grp, b.job, b.ts", [since]):
        day = datetime.fromtimestamp(r["ts"], timezone.utc).date()
        sections[(r["server"], r["grp"])][r["job"]][day].append(r)
    return sections
