"""Per-repository state of everything listed in ros2/ros2's ros2.repos.

`ros2_repos`: open and recently closed issues and PRs of each repo.
`release_status`: per distro, the latest tag on the release branch and the commits since it.

Both record once a day (the first run that finds nothing recent), to keep the database small.
"""

import re
import sys
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TypedDict

from ..clients.github import graphql
from ..collector import Collector
from ..records import Observation

REPOS_URL = "https://raw.githubusercontent.com/ros2/ros2/{}/ros2.repos"
MIN_INTERVAL_S = 20 * 3600

STATE_QUERY = """
query($owner: String!, $name: String!, $prClosed: String!, $issueClosed: String!) {
  repository(owner: $owner, name: $name) {
    openPrs: pullRequests(states: OPEN) { totalCount }
    openIssues: issues(states: OPEN) { totalCount }
  }
  prClosed: search(query: $prClosed, type: ISSUE) { issueCount }
  issueClosed: search(query: $issueClosed, type: ISSUE) { issueCount }
}"""

TAG_QUERY = """
query($owner: String!, $name: String!, $branch: String!, $count: Int!) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/tags/", first: $count, orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
      nodes {
        name
        target { ... on Commit { committedDate } ... on Tag { target { ... on Commit { committedDate } } } }
        compare(headRef: $branch) { status aheadBy }
      }
    }
  }
}"""


class CommitTarget(TypedDict, total=False):
    committedDate: str


class TagTarget(CommitTarget, total=False):
    target: CommitTarget  # set for annotated tags, which point at a commit


class Comparison(TypedDict):
    status: str
    aheadBy: int


class Tag(TypedDict):
    name: str
    target: TagTarget
    compare: Comparison | None


def fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as resp:
        body: bytes = resp.read()
    return body.decode()


def parse_repos(text: str) -> list[tuple[str, str]]:
    """-> [("owner/name", branch)] for the GitHub entries of a .repos file."""
    return re.findall(r"url: https://github\.com/([\w.\-]+/[\w.\-]+?)(?:\.git)?\s*\n\s*version: (\S+)", text)


class _PerRepo(Collector, ABC):
    """Runs `one` for every repository in ros2.repos at `ref`."""

    interval_s = MIN_INTERVAL_S
    def __init__(self, ref: str, page_fetch: Callable[[str], str]):
        self.ref, self.page_fetch = ref, page_fetch

    @abstractmethod
    def one(self, slug: str, branch: str) -> list[Observation]:
        """Observations for one repository, whose release branch for `ref` is `branch`."""

    def collect(self) -> list[Observation]:
        repos = parse_repos(self.page_fetch(REPOS_URL.format(self.ref)))
        if not repos:
            raise RuntimeError(f"no repositories found in ros2.repos at {self.ref}")
        out: list[Observation] = []
        errors: list[str] = []
        for slug, branch in repos:
            try:
                out += self.one(slug, branch)
            except Exception as e:  # one renamed or private repo must not lose the rest
                errors.append(f"{slug}: {e}")
        for err in errors:
            print(f"{self.name}: skipped {err}", file=sys.stderr)
        if len(errors) == len(repos):
            raise RuntimeError(f"every repository failed, first: {errors[0]}")
        return out


class Ros2ReposCollector(_PerRepo):
    type = source = "ros2_repos"
    summary = "Open and recently closed PRs and issues of every repo in ros2.repos"

    def __init__(self, ref: str = "rolling", page_fetch: Callable[[str], str] = fetch):
        super().__init__(ref, page_fetch)

    def one(self, slug: str, branch: str) -> list[Observation]:
        owner, name = slug.split("/")
        since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        data = graphql(STATE_QUERY, {
            "owner": owner, "name": name,
            "prClosed": f"repo:{slug} is:pr is:closed closed:>={since}",  # merged or not
            "issueClosed": f"repo:{slug} is:issue is:closed closed:>={since}",
        })
        values = {
            "open_prs": data["repository"]["openPrs"]["totalCount"],
            "open_issues": data["repository"]["openIssues"]["totalCount"],
            "prs_closed_7d": data["prClosed"]["issueCount"],
            "issues_closed_7d": data["issueClosed"]["issueCount"],
        }
        return [Observation(self.source, m, v, {"repo": slug}) for m, v in values.items()]


class ReleaseStatusCollector(_PerRepo):
    type = source = "release_status"
    summary = "Latest tag and unreleased commits per repo for one distro"

    @property
    def name(self) -> str:
        return f"release_status:{self.ref}"

    def __init__(self, distro: str, page_fetch: Callable[[str], str] = fetch):
        super().__init__(distro, page_fetch)
        self.labels = {"distro": distro}

    def one(self, slug: str, branch: str) -> list[Observation]:
        owner, name = slug.split("/")
        # Newest first; a tag belongs to this branch when the branch is at or ahead of it.
        # Comparing is slow, so look further back only when the newest tags are all elsewhere.
        for count in (20, 100):
            data = graphql(TAG_QUERY, {"owner": owner, "name": name, "branch": branch, "count": count})
            nodes: list[Tag] = data["repository"]["refs"]["nodes"]
            tag = next((t for t in nodes
                        if t["compare"] and t["compare"]["status"] in ("AHEAD", "IDENTICAL")), None)
            if tag:
                break
        if tag and tag["compare"]:
            target = tag["target"]
            date = target.get("committedDate") or target["target"]["committedDate"]
            age = datetime.now(timezone.utc) - datetime.fromisoformat(date.replace("Z", "+00:00"))
            labels = {**self.labels, "repo": slug, "tag": tag["name"], "branch": branch}
            return [Observation(self.source, "commits_since_release", tag["compare"]["aheadBy"], labels),
                    Observation(self.source, "days_since_release", age.days, labels)]
        return [Observation(self.source, "commits_since_release", -1,  # no tag found on the branch
                            {**self.labels, "repo": slug, "tag": "", "branch": branch})]
