"""Recent builds of selected Jenkins jobs, for the nightly status matrix."""

import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from ..clients.jenkins import Jenkins, JenkinsClient
from ..collector import Collector, Retention
from ..records import Record, Statement
from ..store import Store

@dataclass(frozen=True)
class Build(Record):
    server: str
    grp: str
    job: str
    number: int
    ts: int
    result: str
    duration_s: int
    url: str
    fail: int | None = None
    skip: int | None = None
    total: int | None = None

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.server, self.job, self.number)

    def statements(self, store: Store, ts: int) -> list[Statement]:
        return [("INSERT OR REPLACE INTO health_build (server, grp, job, number, ts, result, duration_s, "
                 "fail, skip, total, url) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 [self.server, self.grp, self.job, self.number, self.ts, self.result, self.duration_s,
                  self.fail, self.skip, self.total, self.url])]


@dataclass(frozen=True)
class TestFailures(Record):
    """The failing tests of one build. An empty `cases` still records that the report was read."""

    __test__ = False  # not a pytest class

    server: str
    job: str
    number: int
    ts: int
    cases: list[tuple[str, str, int | None, int | None]]  # (class, name, age, since)

    def statements(self, store: Store, ts: int) -> list[Statement]:
        fetch = ("INSERT OR REPLACE INTO health_test_fetch (server, job, number, ts) VALUES (?, ?, ?, ?)",
                 [self.server, self.job, self.number, self.ts])
        return [fetch] + [
            ("INSERT OR REPLACE INTO health_test_failure (server, job, number, ts, class, name, age, since) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
             [self.server, self.job, self.number, self.ts, cls, name, age, since])
            for cls, name, age, since in self.cases]


@dataclass(frozen=True)
class BuildClass(Record):
    """Classification of a FAILURE build: infrastructure vs. a real failure."""

    server: str
    job: str
    number: int
    ts: int
    kind: str  # 'infra' | 'code' | 'unknown'
    reason: str = ""

    def statements(self, store: Store, ts: int) -> list[Statement]:
        return [("INSERT OR REPLACE INTO health_build_class (server, job, number, ts, kind, reason) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 [self.server, self.job, self.number, self.ts, self.kind, self.reason])]


SCHEMA = """
-- One row per Jenkins build: enough to draw the nightly matrix and link back.
-- Only recent builds are kept by the collector; this is not a build archive.
CREATE TABLE IF NOT EXISTS health_build (
  server      TEXT    NOT NULL,   -- e.g. 'ci.ros2.org'
  grp         TEXT    NOT NULL,   -- matrix section, e.g. 'nightly' or 'Rci'
  job         TEXT    NOT NULL,
  number      INTEGER NOT NULL,
  ts          INTEGER NOT NULL,   -- build start, unix seconds
  result      TEXT    NOT NULL,   -- SUCCESS | UNSTABLE | FAILURE | ABORTED | NOT_BUILT | RUNNING
  duration_s  INTEGER NOT NULL,
  fail        INTEGER,            -- failed tests, NULL when the build has no test report
  skip        INTEGER,
  total       INTEGER,
  url         TEXT    NOT NULL,
  PRIMARY KEY (server, job, number)
);
CREATE INDEX IF NOT EXISTS health_build_ts ON health_build (ts);
-- Failing tests only (never passes), for recent builds on servers that expose test reports.
CREATE TABLE IF NOT EXISTS health_test_failure (
  server  TEXT    NOT NULL,
  job     TEXT    NOT NULL,
  number  INTEGER NOT NULL,   -- build number
  ts      INTEGER NOT NULL,   -- build start, unix seconds
  class   TEXT    NOT NULL,
  name    TEXT    NOT NULL,
  age     INTEGER,            -- consecutive builds this test has been failing, as of this build
  since   INTEGER,            -- build number it started failing in
  PRIMARY KEY (server, job, number, class, name)
);
CREATE INDEX IF NOT EXISTS health_test_failure_ts ON health_test_failure (ts);

-- Builds whose test report has been fetched, including ones with no failing tests.
CREATE TABLE IF NOT EXISTS health_test_fetch (
  server  TEXT    NOT NULL,
  job     TEXT    NOT NULL,
  number  INTEGER NOT NULL,
  ts      INTEGER NOT NULL,
  PRIMARY KEY (server, job, number)
);
-- Why a FAILURE build failed, when we could tell. Absence means "treat as a real failure".
CREATE TABLE IF NOT EXISTS health_build_class (
  server  TEXT    NOT NULL,
  job     TEXT    NOT NULL,
  number  INTEGER NOT NULL,
  ts      INTEGER NOT NULL,   -- build start, unix seconds (for retention)
  kind    TEXT    NOT NULL,   -- 'infra' | 'code' (console checked, no infra signature) | 'unknown'
  reason  TEXT,
  PRIMARY KEY (server, job, number)
);
"""


BUILD_TREE = (
    "builds[number,result,timestamp,duration,url,"
    "actions[failCount,skipCount,totalCount,executingTimeMillis]]{{0,{n}}}"
)


class Action(TypedDict, total=False):
    failCount: int
    skipCount: int
    totalCount: int
    executingTimeMillis: int


class BuildJson(TypedDict):
    number: int
    result: str | None  # None while running
    timestamp: int  # milliseconds
    duration: int  # milliseconds
    url: str
    actions: list[Action]


BuildKey = tuple[str, str, int]  # (server, job, number)


def _tests(actions: list[Action]) -> tuple[int | None, int | None, int | None]:
    for a in actions:
        if "totalCount" in a:
            return a.get("failCount"), a.get("skipCount"), a["totalCount"]
    return None, None, None


FAILED_CASES = ("/job/{job}/{number}/testReport/api/xml"
                "?xpath=//case[status='FAILED' or status='REGRESSION']&wrapper=cases")


# Well-known Jenkins/infrastructure failure signatures, matched against the end of the console.
# Anything that matches none of these is treated as a real failure. Extend via `infra_patterns`.
INFRA_PATTERNS = [
    # Deliberately no mail signature: Jenkins mails every failed build, so an unreachable SMTP server
    # puts a MailSender stack trace at the end of *every* failing console and says nothing about
    # why the build failed (nightly_linux-rhel_release #2863 really failed fetching ros2.repos).
    (r"curl: \((?:6|7|18|28|35|52|55|56)\)", "download failed (curl network error)"),
    (r"curl: \(22\) The requested URL returned error: 5\d\d", "download failed (server error)"),
    (r"ChannelClosedException|Channel is already closed|Connection was broken|ClosedChannelException",
     "agent connection lost"),
    (r"was marked offline|Agent went offline during the build|was removed|Remote call on .* failed|"
     r"Unable to create live FilePath", "agent lost"),
    (r"[Nn]o space left on device", "disk full"),
    (r"Killed signal terminated program|internal compiler error: Killed|virtual memory exhausted|"
     r"std::bad_alloc|Cannot allocate memory", "out of memory"),
    (r"Cannot connect to the Docker daemon|docker: Error response from daemon", "docker daemon error"),
    (r"Could not resolve host|Temporary failure in name resolution|UnknownHostException", "network/DNS failure"),
    # ros_buildfarm's create_workspace.py could not clone the sources, so nothing was built or tested.
    (r"Command '\['vcs', 'import'.*returned non-zero exit status", "source checkout failed (vcs import)"),
    # apt could not download a package (mirror mid-sync 404, hash mismatch, network). A wrong package
    # name fails earlier with "Unable to locate package", which this does not match.
    (r"E: Failed to fetch \S+|E: Unable to fetch some archives|Hash Sum mismatch",
     "apt package download failed (mirror out of sync)"),
]


# colcon's end-of-build summary ("  1 package failed: ros2_transport") and per-package failure lines.
_FAILED_SUMMARY = re.compile(r"\d+ packages? failed:[ \t]*([^\n]+)")
_FAILED_LINE = re.compile(r"Failed\s+<<<\s+(\S+)")


def breadcrumb(console_tail: str) -> str:
    """Which package(s) failed to build, as a short phrase; empty when the console does not say."""
    found = _FAILED_SUMMARY.findall(console_tail)
    names = found[-1].split() if found else list(dict.fromkeys(_FAILED_LINE.findall(console_tail)))
    if not names:
        return ""
    more = f" (+{len(names) - 3} more)" if len(names) > 3 else ""
    return f"build failed: {', '.join(names[:3])}{more}"


def _executing_ms(actions: list[Action]) -> int | None:
    for a in actions:
        if "executingTimeMillis" in a:
            return a["executingTimeMillis"]
    return None


def _int(el: ET.Element, tag: str) -> int | None:
    text = el.findtext(tag)
    return int(text) if text and text.lstrip("-").isdigit() else None


class JenkinsCollector(Collector):
    """Options:
    label       display name of the server, e.g. "ci.ros2.org"
    base_url    Jenkins root
    user_env / token_env   names of the env vars holding credentials
    views       optional list of views; each becomes a matrix section. Without it,
                jobs come from the server root and form one section named `group`.
    match       regex a job name must match (search, not full match)
    days        only keep builds started within this many days
    history     max builds fetched per job
    tests       also record the failing tests of completed builds (servers that serve test
                reports; build.ros2.org does not)
    test_days   only fetch test reports of builds this recent (days). The default of 1 is
                "last night": older builds are never fetched, to go easy on Jenkins
    max_test_fetches   cap per run: each report costs Jenkins seconds to render, so a backfill
                catches up over several runs, newest builds first
    classify_console   tell infrastructure failures from real ones by reading the end of the console
                of new FAILURE builds (servers that allow it; build.ros2.org does not, but there a build
                that never got executor time is recognised from the JSON we already fetch)
    classify_days / max_classify   same kind of limits as for test reports
    infra_patterns   extra regexes that mark a console as an infrastructure failure
    infra_builds     {"job#number": reason} for failures diagnosed by hand, e.g. on build.ros2.org,
                     whose consoles sit behind a bot challenge and cannot be classified automatically
    """

    type = "jenkins_builds"
    schema = SCHEMA
    retention = tuple(Retention(f"health_{table}", "ts", 45)
                      for table in ("build", "build_class", "test_failure", "test_fetch"))

    @property
    def name(self) -> str:
        return f"jenkins_builds:{self.label}"

    def __init__(self, label: str, base_url: str, user_env: str, token_env: str,
                 views: list[str] | None = None, group: str = "nightly", match: str = "nightly",
                 days: float = 30, history: int = 40, tests: bool = False, test_days: float = 1,
                 max_test_fetches: int = 20, classify_console: bool = False, classify_days: float = 1,
                 max_classify: int = 10, infra_patterns: Sequence[str] = (),
                 infra_builds: Mapping[str, str] | None = None, client: JenkinsClient | None = None):
        self.label = label
        self.views = views
        self.group = group
        self.match = re.compile(match)
        self.days = days
        self.history = history
        self._client = client
        self._connect = (base_url, user_env, token_env)
        self.tests, self.test_days, self.max_test_fetches = tests, test_days, max_test_fetches
        self.fetched: set[BuildKey] = set()
        self.classify_console, self.classify_days, self.max_classify = classify_console, classify_days, max_classify
        self.patterns = [(re.compile(p), r) for p, r in INFRA_PATTERNS] + [
            (re.compile(p), "matched a custom infra pattern") for p in infra_patterns]
        self.classified: set[BuildKey] = set()
        self.infra_builds = dict(infra_builds or {})

    @property
    def client(self) -> JenkinsClient:
        if self._client is None:
            self._client = Jenkins(*self._connect)
        return self._client

    def prepare(self, store: Store) -> None:
        """Learn which builds already have their test report stored."""
        if self.tests:
            self.fetched = {(r["server"], r["job"], r["number"]) for r in store.query(
                "SELECT server, job, number FROM health_test_fetch")}
        if self.classify_console:
            self.classified = {(r["server"], r["job"], r["number"]) for r in store.query(
                "SELECT server, job, number FROM health_build_class")}

    def _classify_console(self, b: Build) -> BuildClass:
        tail = self.client.console_tail(b.job, b.number)
        if tail is None:
            return BuildClass(b.server, b.job, b.number, b.ts, "unknown", "console size unavailable")
        crumb = breadcrumb(tail)
        for pattern, reason in self.patterns:
            if pattern.search(tail):
                return BuildClass(b.server, b.job, b.number, b.ts, "infra", f"{reason}; {crumb}" if crumb else reason)
        return BuildClass(b.server, b.job, b.number, b.ts, "code", crumb)

    def _failing_tests(self, b: Build) -> TestFailures | None:
        text = self.client.text(FAILED_CASES.format(job=b.job, number=b.number))
        if text is None:
            return None
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            # Not XML: a bot challenge or login page. Do not keep hammering it.
            raise PermissionError(f"{self.label} did not return a test report for {b.job} #{b.number}")
        cases = [(c.findtext("className") or "", c.findtext("name") or "", _int(c, "age"),
                  _int(c, "failedSince")) for c in root.iter("case")]
        return TestFailures(b.server, b.job, b.number, b.ts, cases)

    def _jobs(self) -> list[tuple[str, str]]:
        """(section, job name) pairs."""
        sources = [(v, f"/view/{v}") for v in self.views] if self.views else [(self.group, "")]
        out = []
        for section, prefix in sources:
            data = self.client.json(f"{prefix}/api/json?tree=jobs[name]") or {}
            out += [(section, j["name"]) for j in data.get("jobs", []) if self.match.search(j["name"])]
        if not out:
            # An anonymous or degraded session lists no jobs with a 200; do not report that as success.
            raise RuntimeError(f"{self.label}: no jobs matched {self.match.pattern!r} (credentials rejected?)")
        return out

    def collect(self) -> list[Record]:
        cutoff = time.time() - self.days * 86400
        builds: list[Build] = []
        classes: list[BuildClass] = []
        for section, job in self._jobs():
            path = f"/job/{job}/api/json?tree=" + BUILD_TREE.format(n=self.history)
            data: dict[str, Any] = self.client.json(path) or {}
            found: list[BuildJson] = data.get("builds", [])
            for b in found:
                ts = b["timestamp"] // 1000
                if ts < cutoff:
                    continue
                fail, skip, total = _tests(b.get("actions", []))
                if b["result"] == "FAILURE" and b["duration"] > 0 and _executing_ms(b.get("actions", [])) == 0:
                    classes.append(BuildClass(self.label, job, b["number"], ts, "infra",
                                              "agent lost (no executor time)"))
                builds.append(Build(
                    server=self.label, grp=section, job=job, number=b["number"], ts=ts,
                    result=b["result"] or "RUNNING", duration_s=b["duration"] // 1000,
                    url=b["url"], fail=fail, skip=skip, total=total,
                ))
        # Hand-diagnosed builds come last so they win over any automatic classification.
        classes += [BuildClass(b.server, b.job, b.number, b.ts, "infra", reason) for b in builds
                    if (reason := self.infra_builds.get(f"{b.job}#{b.number}"))]
        return [*builds, *classes, *self._classify(builds, classes), *self._collect_tests(builds)]

    def _classify(self, builds: list[Build], known: list[BuildClass]) -> list[BuildClass]:
        if not self.classify_console:
            return []
        done = {(c.server, c.job, c.number) for c in known} | self.classified
        recent = time.time() - self.classify_days * 86400
        todo = sorted((b for b in builds if b.result == "FAILURE" and b.ts >= recent and b.key not in done),
                      key=lambda b: -b.ts)[: self.max_classify]
        out = []
        for b in todo:
            try:
                out.append(self._classify_console(b))
            except Exception as e:  # one unreadable console must not lose the rest
                print(f"  {self.name}: could not classify {b.job} #{b.number}: {e}")
        return out

    def _collect_tests(self, builds: list[Build]) -> list[TestFailures]:
        if not self.tests:
            return []
        recent = time.time() - self.test_days * 86400
        todo = sorted((b for b in builds if b.result != "RUNNING" and b.fail and b.ts >= recent
                       and b.key not in self.fetched), key=lambda b: -b.ts)
        out = []
        for b in todo[: self.max_test_fetches]:
            try:
                tf = self._failing_tests(b)
            except PermissionError as e:
                print(f"  {e}; skipping test reports this run")
                break
            if tf:
                out.append(tf)
        if len(todo) > len(out):
            print(f"  {self.name}: {len(todo) - len(out)} test reports still to fetch")
        return out
