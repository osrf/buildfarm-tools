"""Threshold checks over what is already in the store. Evaluated at render time, so changing a
threshold in config.toml takes effect on the next run without re-collecting anything."""

import statistics
from collections.abc import Collection, Sequence
from dataclasses import dataclass, fields
from typing import Any

from .layout import BUILD_SERVER, CI_SERVER, Distro, tab_for
from .store import Store

SEVERITY = {"bad": 0, "warn": 1}


@dataclass
class Thresholds:
    # rosdistro: PRs should keep merging.
    rosdistro_days_since_merge_warn: float = 1.0
    rosdistro_days_since_merge_bad: float = 3.0
    rosdistro_merge_rate_warn: float = 0.5   # merged_7d below this share of the 30-day weekly average
    rosdistro_merge_rate_bad: float = 0.25
    # nightlies: consecutive FAILURE builds (UNSTABLE is test failures and is normal), and jobs
    # that stopped running.
    nightly_consecutive_failures_warn: int = 2
    nightly_consecutive_failures_bad: int = 4
    nightly_stale_factor: float = 2.5        # no build for this many typical gaps...
    nightly_stale_min_hours: float = 36.0    # ...and at least this long
    # packages: jobs that turned red recently, per distro.
    packages_new_failures_24h_warn: int = 5
    packages_new_failures_24h_bad: int = 15
    # collectors: a source that could not be read (e.g. build.ros2.org down), so its data is stale.
    collector_failing_warn_hours: float = 0.0  # warn from the first failed run
    collector_failing_bad_hours: float = 12.0

    @classmethod
    def from_config(cls, section: dict[str, Any] | None) -> "Thresholds":
        known = {f.name for f in fields(cls)}
        unknown = set(section or {}) - known
        if unknown:
            raise ValueError(f"unknown [alerts] keys: {sorted(unknown)}; known: {sorted(known)}")
        return cls(**(section or {}))


@dataclass(frozen=True)
class Alert:
    severity: str   # 'bad' | 'warn'
    tab: str
    title: str
    detail: str = ""
    url: str | None = None
    key: str = ""   # stable identity for dismissal; the title often contains changing numbers


def _level(value: float, warn: float, bad: float, higher_is_worse: bool = True) -> str | None:
    if higher_is_worse:
        return "bad" if value >= bad else "warn" if value >= warn else None
    return "bad" if value <= bad else "warn" if value <= warn else None


def _rosdistro(store: Store, t: Thresholds) -> list[Alert]:
    latest: dict[str, float] = {}
    for r in store.query(
        "SELECT metric, value FROM health_observation WHERE source = 'rosdistro' AND ts = "
        "(SELECT MAX(ts) FROM health_observation WHERE source = 'rosdistro')"):
        latest[r["metric"]] = r["value"]
    out: list[Alert] = []
    days = latest.get("days_since_last_merge")
    if days is not None and (lvl := _level(days, t.rosdistro_days_since_merge_warn,
                                           t.rosdistro_days_since_merge_bad)):
        out.append(Alert(lvl, "github", "rosdistro has stopped merging",
                         f"last merge {days:.1f} days ago", "https://github.com/ros/rosdistro/pulls?q=is%3Amerged",
                         "rosdistro:stopped"))
    if "merged_7d" in latest and latest.get("merged_30d"):
        weekly = latest["merged_30d"] * 7 / 30
        ratio = latest["merged_7d"] / weekly
        if lvl := _level(ratio, t.rosdistro_merge_rate_warn, t.rosdistro_merge_rate_bad, False):
            out.append(Alert(lvl, "github", "rosdistro merge rate is down",
                             f"{latest['merged_7d']:.0f} merged in 7 days vs a {weekly:.0f}/week average",
                             "https://github.com/ros/rosdistro/pulls?q=is%3Amerged", "rosdistro:rate"))
    return out


def _nightlies(store: Store, now: float, distros: Sequence[Distro], t: Thresholds) -> list[Alert]:
    jobs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in store.query(
        "SELECT b.server, b.grp, b.job, b.number, b.ts, b.result, b.url, c.kind, c.reason FROM health_build b "
        "LEFT JOIN health_build_class c USING (server, job, number) ORDER BY b.server, b.job, b.ts"):
        jobs.setdefault((r["server"], r["grp"], r["job"]), []).append(r)
    out: list[Alert] = []
    views = {d.view for d in distros}
    for (server, grp, job), builds in jobs.items():
        if server == BUILD_SERVER and grp not in views:
            continue
        tab = tab_for(server, grp, distros)
        job_url = builds[-1]["url"].rstrip("/").rsplit("/", 1)[0] + "/"
        done = [b for b in builds if b["result"] != "RUNNING"]

        streak = 0
        for b in reversed(done):
            if b["kind"] == "infra":  # says nothing about the code: neither extends nor breaks a streak
                continue
            if b["result"] != "FAILURE":
                break
            streak += 1
        if lvl := _level(streak, t.nightly_consecutive_failures_warn, t.nightly_consecutive_failures_bad):
            why = next((b["reason"] for b in reversed(done)
                        if b["result"] == "FAILURE" and b["kind"] == "code" and b["reason"]), "")
            out.append(Alert(lvl, tab, f"{job} failed {streak} builds in a row",
                             f"{server} · {why}" if why else server, builds[-1]["url"], f"streak:{server}:{job}"))

        if len(builds) >= 3:
            recent = [b["ts"] for b in builds[-10:]]
            gap = statistics.median(b - a for a, b in zip(recent, recent[1:]))
            allowed = max(t.nightly_stale_min_hours * 3600, t.nightly_stale_factor * gap)
            silent = now - builds[-1]["ts"]
            if silent > allowed:
                out.append(Alert("warn", tab, f"{job} has not run for {silent / 86400:.1f} days",
                                 f"usually every {gap / 86400:.1f} days", job_url, f"stale:{server}:{job}"))
    return out


def _packages(store: Store, now: float, distros: Sequence[Distro], t: Thresholds) -> list[Alert]:
    out: list[Alert] = []
    names = {d.name for d in distros}
    for r in store.query(
        "SELECT p.distro, COUNT(*) n FROM health_pkg_failure p WHERE p.resolved IS NULL AND p.jenkins = 'FAILURE' "
        "AND p.first_seen >= ? GROUP BY p.distro", [int(now) - 86400]):
        # The first snapshot marks everything as new; only trust this once there is a day of history.
        oldest = store.query("SELECT MIN(ts) m FROM health_observation WHERE source = 'repo_status' "
                             "AND json_extract(labels, '$.distro') = ?", [r["distro"]])[0]["m"]
        if r["distro"] not in names or oldest is None or now - oldest < 86400:
            continue
        if lvl := _level(r["n"], t.packages_new_failures_24h_warn, t.packages_new_failures_24h_bad):
            out.append(Alert(lvl, r["distro"], f"{r['n']} packages started failing in {r['distro']} in the last 24h",
                             key=f"pkgs:{r['distro']}"))
    return out


def _collector_tab(name: str, distros: Sequence[Distro]) -> str:
    """The tab whose data a collector feeds."""
    kind, _, arg = name.partition(":")
    if kind == "repo_status":
        return arg
    if kind == "release_status":
        return f"{arg}/release"
    if kind == "jenkins_builds" and arg == CI_SERVER:
        return "ci"
    if kind in ("jenkins_builds", "build_queue") and distros:  # build.ros2.org feeds every distro tab
        return distros[0].name
    if kind == "ros2_repos":
        return "repos"
    return "github"


def _collectors(store: Store, now: float, distros: Sequence[Distro], t: Thresholds,
                configured: Collection[str] | None) -> list[Alert]:
    out: list[Alert] = []
    for r in store.query(
        "SELECT r.collector name, r.ok, "
        "(SELECT MAX(ts) FROM health_run p WHERE p.collector = r.collector AND p.ok = 1) last_ok, "
        "(SELECT MIN(ts) FROM health_run p WHERE p.collector = r.collector) first_ts "
        "FROM health_run r WHERE r.ts = (SELECT MAX(ts) FROM health_run p WHERE p.collector = r.collector)"):
        if r["ok"] or (configured is not None and r["name"] not in configured):
            continue
        since = r["last_ok"] or r["first_ts"]
        hours = (now - since) / 3600
        if lvl := _level(hours, t.collector_failing_warn_hours, t.collector_failing_bad_hours):
            what = f"no successful run since {hours:.0f}h ago" if r["last_ok"] else "has never succeeded"
            out.append(Alert(lvl, _collector_tab(r["name"], distros), f"{r['name']} collector is failing",
                             f"{what}; data shown is stale", key=f"collector:{r['name']}"))
    return out


def evaluate(store: Store, now: float, distros: Sequence[Distro], thresholds: Thresholds | None = None,
             collectors: Collection[str] | None = None) -> list[Alert]:
    t = thresholds or Thresholds()
    alerts = [*_rosdistro(store, t), *_nightlies(store, now, distros, t), *_packages(store, now, distros, t),
              *_collectors(store, now, distros, t, collectors)]
    return sorted(alerts, key=lambda a: (SEVERITY[a.severity], a.tab, a.title))
