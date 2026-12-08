from datetime import datetime, timedelta, timezone

from buildfarm_health.collectors import github_repo
from buildfarm_health.collectors.github_repo import GithubRepoCollector

NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)


def iso(days_ago):
    return (NOW - timedelta(days=days_ago)).isoformat()


def issue(age, comments=0, closed_ago=None):
    return {"createdAt": iso(age), "comments": {"totalCount": comments},
            **({"closedAt": iso(closed_ago)} if closed_ago is not None else {})}


def collector():
    return GithubRepoCollector("ros2-gbp/ros2-gbp-github-org")


def test_issue_summary():
    c = collector()
    open_issues = [issue(2), issue(10, comments=3), issue(200)]
    closed = [issue(3, closed_ago=1), issue(40, closed_ago=20), issue(400, closed_ago=100)]
    v = {o.metric: o.value for o in c.summarize_issues(open_issues, closed, NOW)}
    assert v["open_issues"] == 3 and v["open_issues_no_reply"] == 2
    assert v["issues_opened_7d"] == 2           # one open + one closed, both created within 7 days
    assert v["issues_closed_7d"] == 1 and v["issues_closed_30d"] == 2
    assert v["open_issue_age_max_days"] == 200 and v["open_issue_age_p50_days"] == 10


def test_observations_are_filed_under_the_repo_slug(monkeypatch):
    def fake_graphql(query, variables, token=None):
        node = {"createdAt": iso(1), "isDraft": False, "reviews": {"totalCount": 0},
                "comments": {"totalCount": 0}, "mergedAt": iso(0.5), "closedAt": iso(0.5)}
        field = "issues" if "issues(" in query else "pullRequests"
        return {"repository": {field: {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [node]}}}

    monkeypatch.setattr(github_repo, "graphql", fake_graphql)
    obs = collector().collect()
    assert {o.source for o in obs} == {"ros2-gbp/ros2-gbp-github-org"}
    metrics = {o.metric for o in obs}
    assert {"open_prs", "merged_7d", "open_issues", "issues_closed_30d"} <= metrics


def test_issues_can_be_switched_off(monkeypatch):
    def fake_graphql(query, variables, token=None):
        assert "issues(" not in query
        return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}

    monkeypatch.setattr(github_repo, "graphql", fake_graphql)
    assert not any(o.metric == "open_issues" for o in GithubRepoCollector("a/b", issues=False).collect())


def pr(age, reviews=0, comments=0, draft=False):
    return {
        "createdAt": iso(age),
        "isDraft": draft,
        "reviews": {"totalCount": reviews},
        "comments": {"totalCount": comments},
    }


def merged(created_days_ago, merged_days_ago):
    return {"createdAt": iso(created_days_ago), "mergedAt": iso(merged_days_ago)}


def values(observations):
    return {o.metric: o.value for o in observations}


def test_summarize():
    open_prs = [pr(1), pr(3, reviews=1), pr(10, draft=True), pr(20)]
    recent = [merged(5, 2), merged(10, 6), merged(40, 20), merged(90, 60)]
    v = values(GithubRepoCollector("ros/rosdistro").summarize_prs(open_prs, recent, NOW))
    assert v["open_prs"] == 4
    assert v["open_prs_unreviewed"] == 2  # drafts and reviewed PRs excluded
    assert v["merged_7d"] == 2
    assert v["merged_30d"] == 3
    assert v["days_since_last_merge"] == 2
    assert v["open_pr_age_max_days"] == 20
    assert v["time_to_merge_p50_days"] == 4  # median of 3, 4, 20 days


def test_empty_queue():
    v = values(GithubRepoCollector("ros/rosdistro").summarize_prs([], [], NOW))
    assert v == {"open_prs": 0, "open_prs_unreviewed": 0, "merged_7d": 0, "merged_30d": 0}


def test_follows_pages_and_stops_after_a_long_run_of_old_merges(monkeypatch):
    cursors = []

    def fake_graphql(query, variables, token=None):
        if "states: OPEN" in query:
            return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                                                    "nodes": []}}}
        cursors.append(variables["after"])
        age = 1 if variables["after"] is None else 90
        # collect() uses the real clock, unlike the summarize tests
        stamp = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()
        nodes = [{"createdAt": stamp, "mergedAt": stamp}] * 100
        return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": f"c{len(cursors)}"},
                                                "nodes": nodes}}}

    monkeypatch.setattr(github_repo, "graphql", fake_graphql)
    GithubRepoCollector("a/b", issues=False).collect()
    assert cursors == [None, "c1"]
