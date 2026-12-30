import time

import pytest

from buildfarm_health import cli
from buildfarm_health.alerts import Thresholds, evaluate
from buildfarm_health.collectors.jenkins_builds import Build, BuildClass
from buildfarm_health.collectors.repo_status import FailureSnapshot, PkgFailure
from buildfarm_health.records import Observation

from helpers import DISTROS, new_store, write

NOW = 1_800_000_000
HOUR, DAY = 3600, 86400


@pytest.fixture
def store(tmp_path):
    return new_store(tmp_path / "t.db")


def ran(store, ts, name, ok):
    store.execute([("INSERT INTO health_run (ts, collector, ok) VALUES (?, ?, ?)", [ts, name, ok])])


def build(number, result, hours_ago, view="Rci"):
    return Build("build.ros2.org", view, f"{view}__nightly", number, NOW - hours_ago * HOUR, result, 60,
                 f"https://j/job/{view}__nightly/{number}/")


def test_failing_collector_escalates_and_clears(store):
    name = "jenkins_builds:build.ros2.org"
    ran(store, NOW - 2 * HOUR, name, 1)
    ran(store, NOW - HOUR, name, 0)
    [a] = evaluate(store, NOW, DISTROS)
    assert (a.severity, a.tab, a.key) == ("warn", "rolling", f"collector:{name}")
    assert "since 2h ago" in a.detail

    ran(store, NOW, name, 0)
    assert evaluate(store, NOW + 12 * HOUR, DISTROS)[0].severity == "bad"

    ran(store, NOW + 13 * HOUR, name, 1)
    assert evaluate(store, NOW + 13 * HOUR, DISTROS) == []


def test_collectors_no_longer_configured_are_ignored(store):
    ran(store, NOW - HOUR, "repo_status:kilted", 0)
    assert evaluate(store, NOW, DISTROS, collectors={"repo_status:rolling"}) == []
    [a] = evaluate(store, NOW, DISTROS)
    assert "never succeeded" in a.detail


def test_failure_streak_skips_infrastructure_failures(store):
    builds = [build(1, "FAILURE", 72), build(2, "FAILURE", 48), build(3, "FAILURE", 24)]
    write(store, NOW, builds)
    [a] = evaluate(store, NOW, DISTROS)
    assert (a.severity, a.title) == ("warn", "Rci__nightly failed 3 builds in a row")
    infra = builds[1]
    write(store, NOW, [BuildClass(infra.server, infra.job, 2, infra.ts, "infra", "disk full")])
    assert "failed 2 builds in a row" in evaluate(store, NOW, DISTROS)[0].title


def test_job_that_stopped_running(store):
    write(store, NOW, [build(n, "SUCCESS", 24 * (10 - n)) for n in (1, 2, 3)])
    [a] = evaluate(store, NOW, DISTROS)
    assert "has not run for 7.0 days" in a.title


def test_views_of_unconfigured_distros_do_not_alert(store):
    write(store, NOW, [build(n, "FAILURE", n, view="Kci") for n in (1, 2, 3)])
    assert evaluate(store, NOW, DISTROS) == []


def test_rosdistro_stopped_and_slow(store):
    write(store, NOW, [Observation("rosdistro", m, v) for m, v in
                       [("days_since_last_merge", 4), ("merged_7d", 10), ("merged_30d", 600)]])
    assert [(a.severity, a.key) for a in evaluate(store, NOW, DISTROS)] == [
        ("bad", "rosdistro:stopped"), ("bad", "rosdistro:rate")]


def test_package_burst_needs_a_day_of_history(store):
    failures = [PkgFailure("rolling", "R64", f"p{i}", "missing", "u", "FAILURE") for i in range(6)]
    write(store, NOW - HOUR, [FailureSnapshot("rolling", failures)])
    labels = {"distro": "rolling", "column": "R64"}
    write(store, NOW - HOUR, [Observation("repo_status", "pkgs_total", 6, labels)])
    assert evaluate(store, NOW, DISTROS) == []
    write(store, NOW - 2 * DAY, [Observation("repo_status", "pkgs_total", 6, labels)])
    [a] = evaluate(store, NOW, DISTROS)
    assert (a.severity, a.tab) == ("warn", "rolling")


def test_unknown_threshold_is_an_error():
    with pytest.raises(ValueError, match="unknown .alerts. keys"):
        Thresholds.from_config({"nope": 1})


def test_alerts_and_render_commands(tmp_path, capsys):
    db = str(tmp_path / "t.db")
    with pytest.raises(SystemExit, match="no database"):
        cli.main(["alerts", "--db", db])
    store = new_store(db)
    ran(store, int(time.time()) - 13 * HOUR, "build_queue", 0)
    assert cli.main(["alerts", "--db", db]) == 2
    assert "build_queue collector is failing" in capsys.readouterr().out
    assert cli.main(["render", "--db", db, "--out", str(tmp_path / "site")]) == 0
    assert "build_queue collector is failing" in (tmp_path / "site" / "index.html").read_text(encoding="utf-8")


def test_shipped_config_agrees_with_itself():
    """Adding a distro touches several entries; this catches a missed one."""
    config = cli.load_config(cli.DEFAULT_CONFIG)
    distros = config["site"]["distros"]
    names = {d["name"] for d in distros}
    of_type = lambda kind: [c for c in config["collectors"] if c["type"] == kind]
    assert {c["distro"] for c in of_type("repo_status")} == names
    assert {c["distro"] for c in of_type("release_status")} == names
    assert of_type("build_queue")[0]["distros"] == {d["view"][0]: d["name"] for d in distros}
    [farm] = [c for c in of_type("jenkins_builds") if "views" in c]
    assert farm["views"] == [d["view"] for d in distros]
