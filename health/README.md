# ROS health

Collects top-line health data about the ROS 2 project into SQLite and renders it as one page.

| Collector        | What it records | Credentials |
|------------------|-----------------|-------------|
| `github_repo`    | PR and issue queue health of a repository | `GITHUB_TOKEN` |
| `jenkins_builds` | Nightly build results, infrastructure failures, failing tests | Jenkins |
| `repo_status`    | Missing or outdated packages per distro and platform | Jenkins |
| `build_queue`    | build.ros2.org queue depth per distro | Jenkins |
| `ros2_repos`     | Open and closed PRs and issues of everything in `ros2.repos` (daily) | `GITHUB_TOKEN` |
| `release_status` | Unreleased commits per repository and distro (daily) | `GITHUB_TOKEN` |

Jenkins credentials are `JENKINS_CI_USER`/`JENKINS_CI_TOKEN` (ci.ros2.org) and
`JENKINS_BUILD_USER`/`JENKINS_BUILD_TOKEN` (build.ros2.org).

## Usage

```bash
cd health
python3 -m pip install -e '.[test]'
GITHUB_TOKEN=$(gh auth token) buildfarm-health collect --only github_repo
buildfarm-health render --out site   # then open site/index.html
buildfarm-health alerts              # exit status 2 if any are bad
buildfarm-health list
pytest
mypy
```

Data goes to `health.db` unless `--db` says otherwise. A collector that fails does not stop the
others; each outcome is recorded in `health_run`.

## Publishing

`Health collect` runs hourly and the dashboard's Pages deployment renders the page to
`dashboard/health/`. Both stay off until a maintainer:

1. adds the secrets `JENKINS_CI_USER`, `JENKINS_CI_TOKEN`, `JENKINS_BUILD_USER` and
   `JENKINS_BUILD_TOKEN`;
2. sets the repository variable `HEALTH_ENABLED` to `true`.

The database is not in git. Each run saves it as a new asset on the `health-data` prerelease
(created on the first run) and keeps the newest 24, so `Health collect` needs `contents: write`.
To look at the live data, download the newest asset, or run `health/db_release.sh download health.db`.

## Adding a collector

Create a module in `buildfarm_health/collectors/`:

```python
"""Number of widgets."""

from ..collector import Collector
from ..records import Observation


class WidgetCollector(Collector):
    type = "widgets"

    def __init__(self, url: str):
        self.url = url

    def collect(self) -> list[Observation]:
        return [Observation("widgets", "count", fetch_count(self.url))]
```

and enable it in `config.toml`:

```toml
[[collectors]]
type = "widgets"
url = "https://example.org/widgets"
```

That is all; there is nothing to register, and the page shows its metrics in a tab of their own. CI runs `mypy --strict`, so annotate it, and add
`tests/test_<module>.py` with stubbed clients (no network). When needed:

* Override `name` if the type can be configured more than once.
* Set `interval_s` to run less often than the schedule.
* Override `prepare(store)` to skip fetching what is already stored.
* If a time series is not enough, set `schema` (`CREATE ... IF NOT EXISTS`, tables prefixed
  `health_`), set `retention`, and return your own `Record` subclasses.
  `jenkins_builds` and `repo_status` are examples.

Schema changes must be additive: there are no migrations yet.
