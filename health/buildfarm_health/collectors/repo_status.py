"""Package build status per distro from the buildfarm status page
(https://repo.ros2.org/status_page/ros_<distro>_default.html).

For every package and platform column the page shows whether the expected version exists in
the `building`, `testing` and `main` apt repos. The `building` repo is emptied once packages are
synced onward, so a package is "unbuilt" only when no repo has the current version. The Jenkins job
colour (one bulk request per view) then separates real failures from jobs that merely aborted
behind them.
"""

import html
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable
from typing import TypedDict

from ..clients.jenkins import Jenkins, JsonClient
from ..collector import Collector, Retention
from ..records import Observation, Record, Statement
from ..store import Store


@dataclass(frozen=True)
class PkgFailure:
    distro: str
    col: str
    pkg: str
    state: str
    url: str
    jenkins: str | None = None
    version: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.distro, self.col, self.pkg)

    @property
    def detail(self) -> tuple[str, str | None, str | None, str]:
        return (self.state, self.jenkins, self.version, self.url)


@dataclass(frozen=True)
class FailureSnapshot(Record):
    """Everything failing right now within `scope` (a distro). Anything open in the
    store for that scope but absent here has been fixed."""

    scope: str
    failures: list[PkgFailure]

    def statements(self, store: Store, ts: int) -> list[Statement]:
        """Insert new failures, update changed ones, close ones that disappeared."""
        open_rows = {
            (r["distro"], r["col"], r["pkg"]): r
            for r in store.query(
                "SELECT distro, col, pkg, state, jenkins, version, url, first_seen "
                "FROM health_pkg_failure WHERE distro = ? AND resolved IS NULL", [self.scope])
        }
        stmts: list[Statement] = []
        current = {f.key: f for f in self.failures}
        for key, f in current.items():
            old = open_rows.get(key)
            if old is None:
                stmts.append((
                    "INSERT INTO health_pkg_failure (distro, col, pkg, state, jenkins, version, url, first_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [f.distro, f.col, f.pkg, f.state, f.jenkins, f.version, f.url, ts]))
            elif (old["state"], old["jenkins"], old["version"], old["url"]) != f.detail:
                stmts.append((
                    "UPDATE health_pkg_failure SET state = ?, jenkins = ?, version = ?, url = ? "
                    "WHERE distro = ? AND col = ? AND pkg = ? AND first_seen = ?",
                    [f.state, f.jenkins, f.version, f.url, f.distro, f.col, f.pkg, old["first_seen"]]))
        for key, old in open_rows.items():
            if key not in current:
                stmts.append((
                    "UPDATE health_pkg_failure SET resolved = ? "
                    "WHERE distro = ? AND col = ? AND pkg = ? AND first_seen = ?",
                    [ts, *key, old["first_seen"]]))
        return stmts


SCHEMA = """
-- Packages whose build is missing/stale in the buildfarm 'building' repo, per platform column.
-- Rows are written on transitions only: resolved IS NULL means still failing.
CREATE TABLE IF NOT EXISTS health_pkg_failure (
  distro      TEXT    NOT NULL,   -- 'rolling', 'lyrical', ...
  col         TEXT    NOT NULL,   -- platform column short name, e.g. 'R64'
  pkg         TEXT    NOT NULL,
  state       TEXT    NOT NULL,   -- 'missing' (no deb) | 'stale' (only an older version)
  jenkins     TEXT,               -- result of the Jenkins job: FAILURE | ABORTED | UNSTABLE | ...
  version     TEXT,
  url         TEXT    NOT NULL,   -- the Jenkins job
  first_seen  INTEGER NOT NULL,
  resolved    INTEGER,
  PRIMARY KEY (distro, col, pkg, first_seen)
);
CREATE INDEX IF NOT EXISTS health_pkg_failure_open ON health_pkg_failure (distro, resolved);
"""


COLOR = {
    "blue": "SUCCESS", "red": "FAILURE", "yellow": "UNSTABLE", "aborted": "ABORTED",
    "disabled": "DISABLED", "notbuilt": "NOT_BUILT", "grey": "NOT_BUILT",
}


def fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=120) as resp:
        body: bytes = resp.read()
    return body.decode("utf-8", "replace")


class Package(TypedDict):
    pkg: str
    version: str | None
    cells: list[list[str]]  # [building, testing, main] class letters per column


def page_time(page: str) -> float | None:
    """When the buildfarm generated this status page (unix seconds)."""
    m = re.search(r'moment\("(\d+(?:\.\d+)?)",\s*"X"\)', page)
    if m:
        return float(m.group(1))
    m = re.search(r"<title>[^<]*?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})</title>", page)
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S %z").timestamp() if m else None


def parse(page: str) -> tuple[list[tuple[str, str]], list[str], list[Package]]:
    """-> (columns [(short, title)], job url templates, packages).
    """
    head = page[: page.index("<tbody")]
    columns = [
        (short, html.unescape(title))
        for title, short in re.findall(r'<th><div title="([^"]*)">([^<]*)</div><span class="sum">', head)
    ]
    templates = re.findall(r"'(https://[^']*\{pkg\}[^']*)'", head)
    meta = head.count('<th class="sortable">')

    packages: list[Package] = []
    body = page[page.index("<tbody"):]
    for row in re.findall(r"<tr><td>.*?</tr>", body, re.S):
        tds = re.findall(r"<td\b.*?</td>", row, re.S)
        if len(tds) != meta + len(columns):
            continue
        name = re.search(r">([^<]+)</a>", tds[0])
        if not name:
            continue
        version = re.search(r"<span>([^<]*)</span>", tds[2])
        packages.append({
            "pkg": html.unescape(name.group(1)),
            "version": version.group(1) if version else None,
            "cells": [re.findall(r'<a class="([a-z]*)"', td) for td in tds[meta:]],
        })
    return columns, templates, packages


class RepoStatusCollector(Collector):
    type = "repo_status"
    schema = SCHEMA
    retention = (Retention("health_pkg_failure", "resolved", 120),)

    @property
    def name(self) -> str:
        return f"repo_status:{self.distro}"

    def __init__(self, distro: str, base_url: str = "https://repo.ros2.org/status_page",
                 jenkins_url: str = "https://build.ros2.org", user_env: str = "JENKINS_BUILD_USER",
                 token_env: str = "JENKINS_BUILD_TOKEN", client: JsonClient | None = None,
                 page_fetch: Callable[[str], str] = fetch):
        self.distro = distro
        self.url = f"{base_url}/ros_{distro}_default.html"
        self.jenkins_url = jenkins_url
        self.user_env, self.token_env = user_env, token_env
        self._client = client
        self.page_fetch = page_fetch

    @property
    def client(self) -> JsonClient:
        if self._client is None:
            self._client = Jenkins(self.jenkins_url, self.user_env, self.token_env)
        return self._client

    def _job_results(self, template: str) -> dict[str, str]:
        """job name -> result for every job in the template's Jenkins view."""
        view = re.search(r"/view/([^/]+)/job/", template)
        if not view:
            return {}
        data = self.client.json(f"/view/{view.group(1)}/api/json?tree=jobs[name,color]") or {}
        return {
            j["name"]: COLOR.get(j.get("color", "").removesuffix("_anime"), "UNKNOWN")
            for j in data.get("jobs", [])
        }

    def collect(self) -> list[Record]:
        page = self.page_fetch(self.url)
        columns, templates, packages = parse(page)
        if not columns or len(templates) != len(columns) or not packages:
            raise RuntimeError(f"unexpected status page layout at {self.url}")

        obs: list[Record] = []
        failures: list[PkgFailure] = []
        generated = page_time(page)
        if generated is not None:  # page-level, so no platform column
            obs.append(Observation("repo_status", "page_generated_ts", generated,
                                   {"distro": self.distro, "column": ""}))
        for idx, (short, _title) in enumerate(columns):
            results = self._job_results(templates[idx])
            total = unbuilt = failed = 0
            for p in packages:
                cells = p["cells"][idx]
                if any(c in ("e", "h") for c in cells):  # current version available somewhere
                    total += 1
                    continue
                if any(c in ("i", "o") for c in cells):  # intentionally missing / obsolete
                    continue
                total += 1
                unbuilt += 1
                state = "stale" if "l" in cells else "missing"
                url = templates[idx].replace("{pkg}", p["pkg"])
                job = url.rsplit("/job/", 1)[1]
                result = results.get(job)
                failed += result == "FAILURE"
                failures.append(PkgFailure(self.distro, short, p["pkg"], state, url,
                                           result, p["version"]))
            labels = {"distro": self.distro, "column": short}
            obs += [
                Observation("repo_status", "pkgs_total", total, labels),
                Observation("repo_status", "pkgs_unbuilt", unbuilt, labels),
                Observation("repo_status", "pkgs_failed", failed, labels),
            ]
        return [*obs, FailureSnapshot(self.distro, failures)]
