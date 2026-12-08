from buildfarm_health.collectors import ros2_repos
from buildfarm_health.collectors.ros2_repos import ReleaseStatusCollector, parse_repos
from buildfarm_health.runner import run
from buildfarm_health.store import Store

REPOS = """repositories:
  ros2/rcl:
    type: git
    url: https://github.com/ros2/rcl.git
    version: jazzy
"""


def tag(name, status, ahead):
    return {"name": name, "target": {"committedDate": "2026-01-01T00:00:00Z"},
            "compare": {"status": status, "aheadBy": ahead}}


def test_release_status_picks_tag_on_branch_and_records_daily(monkeypatch, tmp_path):
    nodes = [tag("11.0.0", "DIVERGED", 9), tag("9.2.1", "AHEAD", 3)]
    monkeypatch.setattr(ros2_repos, "graphql", lambda q, v: {"repository": {"refs": {"nodes": nodes}}})
    assert parse_repos(REPOS) == [("ros2/rcl", "jazzy")]

    c = ReleaseStatusCollector("jazzy", page_fetch=lambda url: REPOS)
    obs = c.collect()
    assert obs[0].value == 3 and obs[0].labels["tag"] == "9.2.1"

    store = Store(str(tmp_path / "t.db"))
    count = lambda: store.query("SELECT COUNT(*) n FROM health_observation")[0]["n"]
    start = 1_800_000_000
    for later, expected in [(0, 2), (3600, 2), (21 * 3600, 4)]:  # once a day, not every run
        run(store, [c], ts=start + later)
        assert count() == expected
