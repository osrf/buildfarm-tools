"""Open PR and issue health of a GitHub repo: is work going in at a regular cadence?

One config entry per repo, so covering more repos is configuration. `name` is what the observations
are filed under (default: the repo slug).
"""

import statistics
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

from ..clients.github import graphql
from ..collector import Collector
from ..records import Observation

OPEN_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { createdAt isDraft reviews { totalCount } comments { totalCount } }
    }
  }
}"""

MERGED_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, first: 100, after: $after,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { createdAt mergedAt }
    }
  }
}"""

MERGED_WINDOW_DAYS = 30


class Count(TypedDict):
    totalCount: int


class OpenPr(TypedDict):
    createdAt: str
    isDraft: bool
    reviews: Count
    comments: Count


class MergedPr(TypedDict):
    createdAt: str
    mergedAt: str


class OpenIssue(TypedDict):
    createdAt: str
    comments: Count


class ClosedIssue(TypedDict):
    createdAt: str
    closedAt: str


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _pages(query: str, owner: str, name: str) -> Iterator[Any]:
    after = None
    while True:
        repository = graphql(query, {"owner": owner, "name": name, "after": after})["repository"]
        conn = next(iter(repository.values()))  # the one connection the query asked for (PRs or issues)
        yield from conn["nodes"]
        if not conn["pageInfo"]["hasNextPage"]:
            return
        after = conn["pageInfo"]["endCursor"]


def _percentile(sorted_vals: list[float], q: float) -> float:
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


ISSUES_OPEN = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { createdAt comments { totalCount } }
    }
  }
}"""

ISSUES_CLOSED = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(states: CLOSED, first: 100, after: $after, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { createdAt closedAt }
    }
  }
}"""


class GithubRepoCollector(Collector):
    type = "github_repo"

    def __init__(self, repo: str, name: str | None = None, issues: bool = True):
        self.owner, self.repo_name = repo.split("/")
        self.source = name or repo
        self.issues = issues

    @property
    def name(self) -> str:
        return f"github_repo:{self.source}"

    def collect(self) -> list[Observation]:
        return self._pull_requests() + (self._issues() if self.issues else [])

    def _pull_requests(self) -> list[Observation]:
        now = datetime.now(timezone.utc)
        open_prs: list[OpenPr] = list(_pages(OPEN_QUERY, self.owner, self.repo_name))
        cutoff = now - timedelta(days=MERGED_WINDOW_DAYS)
        merged: list[MergedPr] = []
        # Ordered by update time, not merge time, so an old merge can sit among
        # newer ones; stop only after a long run of consecutive old merges.
        old_run = 0
        for pr in _pages(MERGED_QUERY, self.owner, self.repo_name):
            merged.append(pr)
            old_run = old_run + 1 if _ts(pr["mergedAt"]) < cutoff else 0
            if old_run >= 100:
                break
        return self.summarize_prs(open_prs, merged, now)

    def _issues(self) -> list[Observation]:
        now = datetime.now(timezone.utc)
        open_issues: list[OpenIssue] = list(_pages(ISSUES_OPEN, self.owner, self.repo_name))
        cutoff = now - timedelta(days=MERGED_WINDOW_DAYS)
        closed: list[ClosedIssue] = []
        old_run = 0
        for issue in _pages(ISSUES_CLOSED, self.owner, self.repo_name):
            closed.append(issue)
            old_run = old_run + 1 if _ts(issue["closedAt"]) < cutoff else 0
            if old_run >= 100:
                break
        return self.summarize_issues(open_issues, closed, now)

    def summarize_prs(self, open_prs: Sequence[OpenPr], merged: Sequence[MergedPr], now: datetime) -> list[Observation]:
        def obs(metric: str, value: float) -> Observation:
            return Observation(self.source, metric, float(value))

        ages = sorted((now - _ts(p["createdAt"])).total_seconds() / 86400 for p in open_prs)
        ready = [p for p in open_prs if not p["isDraft"]]
        unreviewed = [p for p in ready if p["reviews"]["totalCount"] + p["comments"]["totalCount"] == 0]

        merge_times = sorted(_ts(p["mergedAt"]) for p in merged)
        in_30d = [t for t in merge_times if now - t <= timedelta(days=30)]
        in_7d = [t for t in in_30d if now - t <= timedelta(days=7)]
        ttm = sorted(
            (_ts(p["mergedAt"]) - _ts(p["createdAt"])).total_seconds() / 86400
            for p in merged
            if now - _ts(p["mergedAt"]) <= timedelta(days=30)
        )

        out = [
            obs("open_prs", len(open_prs)),
            obs("open_prs_unreviewed", len(unreviewed)),
            obs("merged_7d", len(in_7d)),
            obs("merged_30d", len(in_30d)),
        ]
        if ages:
            out += [
                obs("open_pr_age_p50_days", statistics.median(ages)),
                obs("open_pr_age_p90_days", _percentile(ages, 0.9)),
                obs("open_pr_age_max_days", ages[-1]),
            ]
        if ttm:
            out += [obs("time_to_merge_p50_days", statistics.median(ttm))]
        if merge_times:
            out += [obs("days_since_last_merge", (now - merge_times[-1]).total_seconds() / 86400)]
        return out

    def summarize_issues(self, open_issues: Sequence[OpenIssue], closed: Sequence[ClosedIssue], now: datetime) -> list[Observation]:
        def obs(metric: str, value: float) -> Observation:
            return Observation(self.source, metric, float(value))

        def within(stamp: str, days: int) -> bool:
            return now - _ts(stamp) <= timedelta(days=days)

        ages = sorted((now - _ts(i["createdAt"])).total_seconds() / 86400 for i in open_issues)
        created = [i["createdAt"] for i in open_issues] + [i["createdAt"] for i in closed]
        out = [
            obs("open_issues", len(open_issues)),
            obs("open_issues_no_reply", sum(1 for i in open_issues if i["comments"]["totalCount"] == 0)),
            obs("issues_opened_7d", sum(1 for stamp in created if within(stamp, 7))),
            obs("issues_closed_7d", sum(1 for i in closed if within(i["closedAt"], 7))),
            obs("issues_closed_30d", sum(1 for i in closed if within(i["closedAt"], 30))),
        ]
        if ages:
            out += [
                obs("open_issue_age_p50_days", statistics.median(ages)),
                obs("open_issue_age_p90_days", _percentile(ages, 0.9)),
                obs("open_issue_age_max_days", ages[-1]),
            ]
        return out
