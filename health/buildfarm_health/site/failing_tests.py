"""Tests that failed recently, classified as failing, new or flaky."""

import html
import re
from collections import defaultdict

from ..store import Store
from .format import MATRIX_DAYS, Row

def test_url(build_url: str, cls: str, name: str) -> str:
    """Deep link to a test in a build's JUnit report; Jenkins rewrites odd characters to '_'."""
    pkg, _, leaf = cls.rpartition(".")

    def safe(x: str) -> str:
        return re.sub(r"[^\w.\-]", "_", x)

    return f"{build_url}testReport/{safe(pkg) if pkg else '(root)'}/{safe(leaf or cls)}/{safe(name)}/"


def failing_tests(store: Store, server: str, now: float, limit: int = 60) -> str:
    since = int(now) - MATRIX_DAYS * 86400
    fails = store.query(
        "SELECT job, number, ts, class, name, age FROM health_test_failure WHERE server = ? AND ts >= ?", [server, since])
    fetched = store.query("SELECT job, number FROM health_test_fetch WHERE server = ? AND ts >= ?", [server, since])
    if not fetched:
        return ""
    urls = {(r["job"], r["number"]): r["url"] for r in store.query(
        "SELECT job, number, url FROM health_build WHERE server = ? AND ts >= ?", [server, since])}
    per_job: dict[str, list[int]] = defaultdict(list)
    for r in fetched:
        per_job[r["job"]].append(r["number"])
    latest = {job: max(nums) for job, nums in per_job.items()}

    tests: dict[tuple[str, str], Row] = {}
    for r in fails:
        t = tests.setdefault((r["class"], r["name"]), {"jobs": {}, "last_ts": 0})
        j = t["jobs"].setdefault(r["job"], {"builds": 0, "last": 0, "age": 0})
        j["builds"] += 1
        if r["number"] > j["last"]:
            j["last"], j["age"] = r["number"], r["age"] or 1
        t["last_ts"] = max(t["last_ts"], r["ts"])

    rows = []
    for (cls, name), t in tests.items():
        current = {job: j for job, j in t["jobs"].items() if j["last"] == latest.get(job)}
        age = max((j["age"] for j in current.values()), default=0)
        kind = "flaky" if not current else "new" if age <= 1 else "failing"
        t.update(current=current, age=age, kind=kind)
        rows.append(((cls, name), t))
    order = {"failing": 0, "new": 1, "flaky": 2}
    rows.sort(key=lambda kv: (order[kv[1]["kind"]], -len(kv[1]["current"]), -kv[1]["age"],
                              -sum(j["builds"] for j in kv[1]["jobs"].values())))

    trs = []
    for (cls, name), t in rows[:limit]:
        links = []
        for job, j in sorted(t["jobs"].items(), key=lambda kv: (kv[0] not in t["current"], kv[0])):
            url = urls.get((job, j["last"]))
            if url:
                links.append(f'<a href="{html.escape(test_url(url, cls, name))}">{html.escape(job)}</a>'
                             f" #{j['last']}" + ("" if job in t["current"] else ' <span class="muted">(earlier)</span>'))
        runs = sum(j["builds"] for j in t["jobs"].values())
        of = sum(len(per_job[job]) for job in t["jobs"])
        trs.append(
            f'<tr><td class="t">{html.escape(cls)}<br><b>{html.escape(name)}</b></td>'
            f'<td><span class="tag {t["kind"]}">{t["kind"]}</span></td>'
            f"<td>{'<br>'.join(links)}</td>"
            f'<td class="v">{runs}/{of} builds</td>'
            f'<td class="v">{t["age"] or ""}</td>'
            f'<td class="v muted">{(now - t["last_ts"]) / 86400:.0f}d ago</td></tr>')
    head = ("<tr><td>Test</td><td></td><td>Jobs (latest failing build)</td><td>Failed in</td>"
            "<td>Streak</td><td>Last failed</td></tr>")
    note = (f'<p class="muted">Tests that failed in the last {MATRIX_DAYS} days. <b>failing</b>: failing in the latest '
            "build of a job for 2+ builds; <b>new</b>: started failing in the latest build; <b>flaky</b>: failed "
            "earlier but passed in the latest build. Streak = consecutive failing builds. "
            f"{len(rows)} distinct tests{', showing ' + str(limit) if len(rows) > limit else ''}.</p>")
    body = f'<div class="scroll"><table class="tests">{head}{"".join(trs)}</table></div>' if trs else \
        '<p class="ok-note">No failing tests in the fetched builds.</p>'
    counts = {k: sum(1 for _, t in rows if t["kind"] == k) for k in ("failing", "new", "flaky")}
    summary = (f"{len(rows)} tests failed in the last {MATRIX_DAYS} days: "
               f"{counts['failing']} failing, {counts['new']} new, {counts['flaky']} flaky")
    return f"<h3>Failing tests</h3><details><summary>{summary}</summary>{note}{body}</details>"
