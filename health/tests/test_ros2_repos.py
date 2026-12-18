import pytest

from buildfarm_health.collectors import ros2_repos
from buildfarm_health.collectors.ros2_repos import ReleaseStatusCollector, Ros2ReposCollector, parse_repos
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


TWO_REPOS = REPOS + """  ros2/rclcpp:
    type: git
    url: https://github.com/ros2/rclcpp
    version: rolling
"""


def refs(*nodes):
    return {"repository": {"refs": {"nodes": list(nodes)}}}


def test_repo_state_records_counts_per_repository(monkeypatch):
    seen = []

    def graphql(query, variables):
        seen.append(variables)
        return {"repository": {"openPrs": {"totalCount": 4}, "openIssues": {"totalCount": 7}},
                "prClosed": {"issueCount": 2}, "issueClosed": {"issueCount": 1}}

    monkeypatch.setattr(ros2_repos, "graphql", graphql)
    obs = Ros2ReposCollector(page_fetch=lambda url: TWO_REPOS).collect()
    rcl = {o.metric: o.value for o in obs if o.labels == {"repo": "ros2/rcl"}}
    assert rcl == {"open_prs": 4, "open_issues": 7, "prs_closed_7d": 2, "issues_closed_7d": 1}
    assert len(obs) == 8
    assert seen[1]["prClosed"].startswith("repo:ros2/rclcpp is:pr is:closed closed:>=")


def test_one_bad_repository_does_not_lose_the_rest(monkeypatch, capsys):
    def graphql(query, variables):
        if variables["name"] == "rcl":
            raise RuntimeError("not found")
        return refs(tag("1.0.0", "IDENTICAL", 0))

    monkeypatch.setattr(ros2_repos, "graphql", graphql)
    obs = ReleaseStatusCollector("jazzy", page_fetch=lambda url: TWO_REPOS).collect()
    assert {o.labels["repo"] for o in obs} == {"ros2/rclcpp"}
    assert "skipped ros2/rcl: not found" in capsys.readouterr().err


def test_every_repository_failing_is_an_error(monkeypatch):
    def graphql(query, variables):
        raise RuntimeError("rate limited")

    monkeypatch.setattr(ros2_repos, "graphql", graphql)
    with pytest.raises(RuntimeError, match="every repository failed.*rate limited"):
        Ros2ReposCollector(page_fetch=lambda url: TWO_REPOS).collect()


def test_empty_repos_file_is_an_error():
    with pytest.raises(RuntimeError, match="no repositories found"):
        Ros2ReposCollector(page_fetch=lambda url: "repositories: {}").collect()


def test_annotated_tags_are_dated_by_their_commit(monkeypatch):
    annotated = {"name": "2.0.0", "target": {"target": {"committedDate": "2026-01-01T00:00:00Z"}},
                 "compare": {"status": "AHEAD", "aheadBy": 5}}
    monkeypatch.setattr(ros2_repos, "graphql", lambda q, v: refs(annotated))
    obs = ReleaseStatusCollector("jazzy", page_fetch=lambda url: REPOS).collect()
    assert {o.metric for o in obs} == {"commits_since_release", "days_since_release"}
    assert obs[1].value > 0


def test_looks_further_back_then_reports_no_tag(monkeypatch):
    counts = []

    def graphql(query, variables):
        counts.append(variables["count"])
        return refs(tag("9.0.0", "DIVERGED", 1), {"name": "x", "target": {}, "compare": None})

    monkeypatch.setattr(ros2_repos, "graphql", graphql)
    [obs] = ReleaseStatusCollector("jazzy", page_fetch=lambda url: REPOS).collect()
    assert counts == [20, 100]
    assert (obs.value, obs.labels["tag"]) == (-1, "")
