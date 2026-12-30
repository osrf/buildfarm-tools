import re
import time

from buildfarm_health.alerts import Thresholds, evaluate
from buildfarm_health.collectors.build_queue import BuildQueueCollector
from buildfarm_health.collectors.jenkins_builds import Build, BuildClass, TestFailures
from buildfarm_health.collectors.repo_status import FailureSnapshot, PkgFailure
from buildfarm_health.layout import Distro
from buildfarm_health.records import Observation
from buildfarm_health.site import render

from helpers import DISTROS, new_store, write
from test_build_queue import DISTROS as QUEUE, NOW as QUEUE_NOW, Client as QueueClient
from test_jenkins_builds import collector as jenkins_collector
from test_repo_status import collector as status_collector


def render_page(store, out, distros=DISTROS, **kw):
    return render(store, out, distros, **kw)


NOW = int(time.time())
DAY = 86400


def b(server, grp, job, number, days_ago, result="SUCCESS"):
    return Build(server, grp, job, number, NOW - int(days_ago * DAY), result, 3600,
                 f"https://j/{server}/{job}/{number}/")


def page(tmp_path, builds, observations=()):
    store = new_store(str(tmp_path / "t.db"))
    write(store, NOW, [*builds, *observations])
    return render_page(store, str(tmp_path / "site")).read_text()


def test_tab_order_is_importance_order(tmp_path):
    text = page(tmp_path,
                [b("build.ros2.org", "Jci", "k", 1, 1), b("build.ros2.org", "Rci", "r", 1, 1),
                 b("ci.ros2.org", "nightly", "n", 1, 1), b("build.ros2.org", "Lci", "l", 1, 1)],
                [Observation("rosdistro", "open_prs", 4)])
    labels = re.findall(r'<a role="tab" href="#[^"]+">([^<]+)', text)
    assert labels == ["ci.ros2.org", "Rolling (Rci)", "Lyrical (Lci)", "Jazzy (Jci)", "GitHub"]


def test_sparse_section_shows_only_days_with_builds(tmp_path):
    # Jci runs every third day; Rci runs daily.
    jci = [b("build.ros2.org", "Jci", "k", i, i * 3) for i in range(1, 6)]
    rci = [b("build.ros2.org", "Rci", "r", i, i - 1) for i in range(1, 15)]
    text = page(tmp_path, jci + rci)
    jazzy = text[text.index('id="jazzy"'):text.index("</section>", text.index('id="jazzy"'))]
    rolling = text[text.index('id="rolling"'):text.index("</section>", text.index('id="rolling"'))]
    assert "only days with builds" in jazzy
    assert jazzy.count("<th title=") == 5  # one column per run day, not 14
    assert "only days with builds" not in rolling
    assert rolling.count("<th title=") == 14


def test_no_ok_ratio_column(tmp_path):
    assert " ok<" not in page(tmp_path, [b("ci.ros2.org", "nightly", "n", 1, 1)])


def test_failing_badge(tmp_path):
    text = page(tmp_path, [b("ci.ros2.org", "nightly", "n", 1, 0.1, "FAILURE")])
    assert '<span class="badge"' in text and "1 ✗" in text


def test_rosdistro_tiles_link_to_github_queries(tmp_path):
    obs = [Observation("rosdistro", m, v) for m, v in [
        ("open_prs", 4), ("open_prs_unreviewed", 2), ("merged_7d", 140), ("merged_30d", 680),
        ("days_since_last_merge", 0.05), ("open_pr_age_p50_days", 4.9)]]
    text = page(tmp_path, [], obs)
    assert 'href="https://github.com/ros/rosdistro/pulls?q=is%3Apr+is%3Aopen"' in text
    assert "is%3Apr+is%3Aopen+draft%3Afalse+review%3Anone+comments%3A0" in text  # unreviewed
    assert "is%3Apr+is%3Amerged+merged%3A%3E%3D" in text
    assert "since last merge" in text and "<span class=\"n\">1 h</span>" in text


def test_stale_rosdistro_tile_is_flagged(tmp_path):
    text = page(tmp_path, [], [Observation("rosdistro", "days_since_last_merge", 5)])
    assert 'class="tile bad"' in text


def test_package_list_starts_collapsed(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    write(store, NOW, [Observation("repo_status", "pkgs_total", 3, {"distro": "rolling", "column": "R64"}),
                      Observation("repo_status", "pkgs_unbuilt", 1, {"distro": "rolling", "column": "R64"})])
    write(store, NOW, [FailureSnapshot("rolling", [
        PkgFailure("rolling", "R64", "p", "missing", "http://j/p", "FAILURE")])])
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert "1 unbuilt packages" in text and "<details open" not in text


def test_infra_failures_get_their_own_cell_and_do_not_count_as_failing(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    builds = [b("ci.ros2.org", "nightly", "n", 1, 3, "SUCCESS"), b("ci.ros2.org", "nightly", "n", 2, 0.5, "FAILURE")]
    write(store, NOW, [*builds, BuildClass("ci.ros2.org", "n", 2, builds[1].ts, "infra", "agent lost")])
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert 'class="c INFRA"' in text and "INFRA FAILURE (agent lost)" in text and "↯" in text
    assert '<span class="badge"' not in text           # not a real failure: no badge
    assert "1 failed build(s) in this view were infrastructure failures" in text


def test_infra_failure_does_not_break_or_extend_a_streak(tmp_path):
    def alerts_for(results, infra_numbers):
        store = new_store(str(tmp_path / f"{len(results)}{''.join(map(str, infra_numbers))}.db"))
        # results are oldest -> newest; build numbers 1..n
        builds = [b("ci.ros2.org", "nightly", "n", i, len(results) - i + 0.5, r) for i, r in enumerate(results, 1)]
        classes = [BuildClass("ci.ros2.org", "n", i, builds[i - 1].ts, "infra", "x") for i in infra_numbers]
        write(store, NOW, [*builds, *classes])
        return [a.title for a in evaluate(store, NOW, DISTROS) if "in a row" in a.title]

    # 3 failures, the middle one infra: a streak of 2 (infra neither extends nor breaks it)
    assert alerts_for(["FAILURE"] * 3, [2]) == ["n failed 2 builds in a row"]
    # a success after the failures ends the streak regardless of infra failures before it
    assert alerts_for(["FAILURE", "FAILURE", "SUCCESS"], []) == []
    # all-infra failures never alert
    assert alerts_for(["FAILURE"] * 4, [1, 2, 3, 4]) == []


def alerting_page(tmp_path, days_since_merge=5.0):
    obs = [Observation("rosdistro", "days_since_last_merge", days_since_merge)]
    builds = [b("ci.ros2.org", "nightly", "n", i, 5 - i, "FAILURE") for i in range(1, 5)]
    return page(tmp_path, builds, obs)


def test_alerts_live_in_a_sidebar_with_stable_keys(tmp_path):
    text = alerting_page(tmp_path)
    aside = text[text.index('<aside class="side" id="alerts"'):text.index("</aside>")]
    assert 'data-key="rosdistro:stopped"' in aside and 'data-sev="bad"' in aside
    assert 'data-key="streak:ci.ros2.org:n"' in aside      # not the title: it contains the changing count
    assert 'class="dismiss"' in aside and "Alerts (<span class=\"count\">2</span>)" in aside
    assert "none\" hidden" in aside                          # the 'no alerts' note is hidden while some fire
    # one list only: the old per-tab and top banners are gone
    assert text.count('<ul class="alerts">') == 1


def test_alerts_do_not_take_layout_space(tmp_path):
    text = alerting_page(tmp_path)
    css = text[text.index("<style>"):text.index("</style>")]
    assert ".layout" not in css and 'class="layout"' not in text and "max-width:70rem" in css  # no sidebar column
    assert "position:fixed" in css.split("aside.side {")[1].split("}")[0]    # a drawer, over the page
    assert '<button id="alerts-btn" class="bad"' in text and 'aria-controls="alerts"' in text
    assert 'class="n">2</span>' in text


def test_no_alerts_shows_the_all_clear(tmp_path):
    text = page(tmp_path, [b("ci.ros2.org", "nightly", "n", 1, 0.5)], [Observation("rosdistro", "days_since_last_merge", 0.1)])
    aside = text[text.index('<aside class="side"'):text.index("</aside>")]
    assert "No alerts firing." in aside and "none\" hidden" not in aside and "<li" not in aside


def test_dismissal_script_is_valid_javascript(tmp_path):
    import shutil
    import subprocess

    text = alerting_page(tmp_path)
    scripts = re.findall(r"<script>(.*?)</script>", text, re.S)
    assert any("buildfarm-health.dismissed" in s for s in scripts)
    node = shutil.which("node")
    if node:
        for i, src in enumerate(scripts):
            f = tmp_path / f"s{i}.js"
            f.write_text(src)
            assert subprocess.run([node, "--check", str(f)], capture_output=True).returncode == 0, src[:80]


def test_github_tab_puts_rosdistro_and_other_repos_side_by_side(tmp_path):
    obs = [Observation("rosdistro", "open_prs", 4), Observation("rosdistro", "open_prs_unreviewed", 1)]
    gbp = "ros2-gbp/ros2-gbp-github-org"
    obs += [Observation(gbp, m, v) for m, v in [("open_prs", 6), ("open_issues", 12), ("open_issues_no_reply", 3),
                                                 ("issues_closed_30d", 9), ("open_issue_age_max_days", 200)]]
    text = page(tmp_path, [], obs)
    tab = text[text.index('id="github"'):text.index("</section>", text.index('id="github"'))]
    assert tab.index("ros/rosdistro") < tab.index(gbp)                      # rosdistro first
    assert f'href="https://github.com/{gbp}/issues?q=is%3Aissue+is%3Aopen"' in tab
    assert f'href="https://github.com/{gbp}/issues?q=is%3Aissue+is%3Aopen+comments%3A0"' in tab
    assert f'href="https://github.com/{gbp}/pulls?q=is%3Apr+is%3Aopen"' in tab
    assert 'href="https://github.com/ros/rosdistro/pulls?q=is%3Apr+is%3Aopen"' in tab
    assert text.count('id="github"') == 1 and 'href="#rosdistro"' not in text


def test_matrix_links_to_builds(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    write(store, 0, jenkins_collector().collect())
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert 'href="https://ci.example/job/nightly_a/2/"' in text
    assert 'href="https://ci.example/job/nightly_a/"' in text  # row label -> job page
    assert "UNSTABLE" in text and "5 failed / 100 tests" in text


def test_failing_tests_section_starts_collapsed(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    now = int(time.time())
    build = Build("ci.ros2.org", "nightly", "nightly_a", 7, now - 3600, "UNSTABLE", 3600,
                  "https://ci.ros2.org/job/nightly_a/7/", fail=1, skip=0, total=10)
    write(store, 0, [build, TestFailures(build.server, build.job, build.number, build.ts,
                                        [("pkg.TestA", "does_a_thing", 1, 7)])])
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert "1 tests failed in the last 14 days: 0 failing, 1 new, 0 flaky" in text
    section = text[text.index("Failing tests"):]
    assert section.startswith("Failing tests</h3><details><summary>") and "<details open" not in text
    assert "pkg.TestA" in section and "does_a_thing" in section


def test_breadcrumb_shows_in_the_cell_and_the_streak_alert(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    now = int(time.time())
    builds = [Build("ci.ros2.org", "nightly", "nightly_a", n, now - (4 - n) * 3600 * 20, "FAILURE", 3600,
                    f"https://ci.ros2.org/job/nightly_a/{n}/") for n in (1, 2, 3)]
    write(store, 0, [*builds, *[BuildClass(b.server, b.job, b.number, b.ts, "code", "build failed: ros2_transport")
                               for b in builds]])
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert "FAILURE #3 · 1h00m · build failed: ros2_transport" in text
    streak = next(a for a in evaluate(store, now, DISTROS) if "in a row" in a.title)
    assert "build failed: ros2_transport" in streak.detail


def test_render_package_section(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    now = int(time.time())
    for ts in (now - 3600, now):
        write(store, ts, [r for r in status_collector().collect() if isinstance(r, Observation)])
    write(store, now - 86400, [FailureSnapshot("x", status_collector().collect()[-1].failures)])
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert "Package build status" in text
    assert 'href="https://build.example/view/Xbin/job/Xbin__failed_pkg__binary"' in text
    assert "2 unbuilt packages" in text and "1 failing" in text


def test_render_shows_page_time_and_flags_old_pages(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    now = int(time.time())
    for generated, expect_stale in [(now - 3600, False), (now - 8 * 3600, True)]:
        store = new_store(str(tmp_path / f"{expect_stale}.db"))
        write(store, now, [o for o in status_collector().collect() if isinstance(o, Observation)
                          and o.metric != "page_generated_ts"])
        write(store, now, [Observation("repo_status", "page_generated_ts", generated, {"distro": "x", "column": ""})])
        text = render_page(store, str(tmp_path / "site")).read_text()
        assert "Status page last generated" in text
        assert ("stale" in text.split("Status page last generated")[1].split("</p>")[0]) == expect_stale


def test_render_queue_section_in_distro_tab(tmp_path):
    store = new_store(str(tmp_path / "t.db"))
    now = int(time.time())
    obs = BuildQueueCollector(QUEUE, client=QueueClient(), clock=lambda: QUEUE_NOW).collect()
    for ts in (now - 3600, now):
        write(store, ts, obs)
    text = render_page(store, str(tmp_path / "site")).read_text()
    assert "Build queue" in text and "blocked on upstream" in text and "oldest wait" in text and "1 h" in text
    assert text.count("<svg") >= 4  # one sparkline per queue metric
    assert 'href="#build_queue"' not in text  # not duplicated as a generic tab
    assert 'id="rolling"' in text


def test_unconfigured_distro_history_is_not_shown(tmp_path):
    text = page(tmp_path, [b("build.ros2.org", "Kci", "Kci__old", 1, 1), b("build.ros2.org", "Rci", "r", 1, 1)])
    assert "Kci__old" not in text


def test_a_new_collector_gets_a_table_without_page_changes(tmp_path):
    text = page(tmp_path, [], [Observation("widgets", "widget_count", 7)])
    assert 'id="widgets"' in text and "widget_count" in text


def test_values_from_jenkins_are_escaped(tmp_path):
    text = page(tmp_path, [b("ci.ros2.org", "nightly", "<img src=x>", 1, 1)])
    assert "<img src=x>" not in text and "&lt;img src=x&gt;" in text


def test_empty_database_renders(tmp_path):
    assert "No data yet" in page(tmp_path, [])
