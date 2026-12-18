"""Build queue depth per distro on a Jenkins server (one request to /queue/api/json per run).

Job names start with the distro's view letter (Rbin_..., Lrel_..., Jci_...), so each queued item is
attributed to a distro by that prefix. `buildable` items only wait for a free executor; `blocked`
items wait for an upstream job, which is what a large release cascade looks like.
"""

import re
import time
from collections.abc import Callable, Mapping
from typing import TypedDict

from ..clients.jenkins import Jenkins, JsonClient
from ..collector import Collector
from ..records import Observation

PREFIX = re.compile(r"^([A-Z])[a-z]+_")


class Task(TypedDict, total=False):
    name: str


class QueueItem(TypedDict, total=False):
    task: Task
    inQueueSince: int  # milliseconds
    buildable: bool
    blocked: bool


class BuildQueueCollector(Collector):
    """`distros` maps a job-name prefix letter to its distro, e.g. {"R": "rolling"}."""

    type = "build_queue"

    def __init__(self, distros: Mapping[str, str], base_url: str = "https://build.ros2.org",
                 user_env: str = "JENKINS_BUILD_USER", token_env: str = "JENKINS_BUILD_TOKEN",
                 client: JsonClient | None = None, clock: Callable[[], float] = time.time):
        self.distros = dict(distros)
        self.base_url = base_url
        self.user_env, self.token_env = user_env, token_env
        self._client = client
        self.clock = clock

    @property
    def client(self) -> JsonClient:
        if self._client is None:
            self._client = Jenkins(self.base_url, self.user_env, self.token_env)
        return self._client

    def collect(self) -> list[Observation]:
        data = self.client.json("/queue/api/json?tree=items[task[name],inQueueSince,buildable,blocked]")
        if data is None:
            raise RuntimeError(f"no build queue at {self.base_url}")
        distro_of = self.distros
        # Every distro gets a row each run, so a drained queue shows as 0 rather than a gap.
        counts = {d: {"queue_total": 0, "queue_buildable": 0, "queue_blocked": 0} for d in distro_of.values()}
        oldest = {d: 0.0 for d in distro_of.values()}
        now = self.clock()
        items: list[QueueItem] = data.get("items", [])
        for item in items:
            m = PREFIX.match((item.get("task") or {}).get("name", ""))
            distro = distro_of.get(m.group(1)) if m else None
            if distro is None:
                continue
            c = counts[distro]
            c["queue_total"] += 1
            if item.get("buildable"):
                c["queue_buildable"] += 1
            elif item.get("blocked"):
                c["queue_blocked"] += 1
            if since := item.get("inQueueSince"):
                oldest[distro] = max(oldest[distro], now - since / 1000)
        obs: list[Observation] = []
        for distro, c in counts.items():
            labels = {"distro": distro}
            obs += [Observation("build_queue", metric, value, labels) for metric, value in c.items()]
            obs.append(Observation("build_queue", "queue_oldest_s", round(oldest[distro]), labels))
        return obs
