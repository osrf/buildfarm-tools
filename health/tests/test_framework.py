import pytest

from buildfarm_health import cli, collector
from buildfarm_health.collector import Collector, Retention, build, discover
from buildfarm_health.records import Observation
from buildfarm_health.runner import run
from buildfarm_health.store import DAY, Store

NOW = 1_800_000_000


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "t.db"))


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    """Collectors defined by one test must not leak into the next."""
    discover()
    monkeypatch.setattr(collector, "REGISTRY", dict(collector.REGISTRY))


class Ok(Collector):
    def collect(self):
        return [Observation("s", "m", 3)]

    name = "ok"


class Broken(Collector):
    name = "broken"

    def collect(self):
        raise RuntimeError("HTTP Error 500")


def runs(store):
    return {r["collector"]: (r["ok"], r["error"]) for r in store.query("SELECT * FROM health_run")}


def test_one_failure_does_not_stop_the_others(store):
    assert run(store, [Broken(), Ok()], ts=NOW) == {"broken": "HTTP Error 500"}
    assert store.query("SELECT value FROM health_observation") == [{"value": 3}]
    assert runs(store) == {"broken": (0, "HTTP Error 500"), "ok": (1, None)}


def test_a_failed_write_stores_nothing_from_that_collector(store):
    class Bad(Observation):
        def statements(self, store, ts):
            return [("INSERT INTO no_such_table VALUES (1)", [])]

    class HalfBad(Collector):
        name = "half"

        def collect(self):
            return [Observation("s", "m", 1), Bad("s", "m", 2)]

    assert "no_such_table" in run(store, [HalfBad()], ts=NOW)["half"]
    assert store.query("SELECT * FROM health_observation") == []


def test_a_failed_run_is_retried_before_the_interval(store):
    class Daily(Collector):
        name, interval_s, calls = "daily", DAY, 0

        def collect(self):
            Daily.calls += 1
            if Daily.calls == 1:
                raise RuntimeError("down")
            return []

    for hour in range(3):
        run(store, [Daily()], ts=NOW + hour * 3600)
    assert Daily.calls == 2  # failed, retried, then not due


def test_retention_applies_to_core_and_collector_tables(store):
    class Events(Collector):
        name = "events"
        schema = "CREATE TABLE IF NOT EXISTS health_event (ts INTEGER);"
        retention = (Retention("health_event", "ts", 1),)

        def collect(self):
            return [Observation("s", "m", 1)]

    run(store, [Events()], ts=NOW - 200 * DAY)
    store.execute([("INSERT INTO health_event VALUES (?)", [NOW - 2 * DAY]),
                   ("INSERT INTO health_event VALUES (?)", [NOW])])
    run(store, [Events()], ts=NOW)
    assert store.query("SELECT ts FROM health_event") == [{"ts": NOW}]
    assert store.query("SELECT ts FROM health_observation") == [{"ts": NOW}]


def test_defining_a_subclass_registers_it():
    class Widgets(Collector):
        type = "widgets"

        def __init__(self, url):
            self.url = url

    [built] = build([{"type": "widgets", "url": "u"}])
    assert (built.name, built.url) == ("widgets", "u")
    with pytest.raises(ValueError, match="duplicate collector type"):
        type("Other", (Collector,), {"type": "widgets"})


def test_unknown_type_and_duplicate_names_are_errors():
    with pytest.raises(ValueError, match="unknown collector type"):
        build([{"type": "nope"}])
    with pytest.raises(ValueError, match="must be unique"):
        build([{"type": "ros2_repos"}, {"type": "ros2_repos"}])


def test_shipped_config_builds(monkeypatch):
    for var in ("JENKINS_CI_USER", "JENKINS_CI_TOKEN", "JENKINS_BUILD_USER", "JENKINS_BUILD_TOKEN"):
        monkeypatch.setenv(var, "x")
    built = build(cli.load_config(cli.DEFAULT_CONFIG)["collectors"])
    assert {c.type for c in built} == set(discover())


def test_missing_credentials_fail_the_collector_not_the_run(tmp_path, monkeypatch):
    """Credential checks happen while collecting, so other collectors still run."""
    for var in ("JENKINS_CI_USER", "JENKINS_CI_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    [c] = build([{"type": "jenkins_builds", "label": "ci", "base_url": "https://ci.example",
                  "user_env": "JENKINS_CI_USER", "token_env": "JENKINS_CI_TOKEN"}])
    assert "set JENKINS_CI_USER" in run(Store(str(tmp_path / "t.db")), [c], ts=NOW)[c.name]


@pytest.mark.parametrize("collectors, code", [([Broken(), Ok()], 0), ([Broken()], 1)])
def test_exit_code_and_ci_warnings(monkeypatch, tmp_path, capsys, collectors, code):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(cli, "build", lambda entries: collectors)
    monkeypatch.setattr(cli, "load_config", lambda path: {"collectors": [{"type": "x"}]})
    assert cli.collect("unused", str(tmp_path / "t.db")) == code
    assert "::warning title=collector broken failed::HTTP Error 500" in capsys.readouterr().out


def test_list_describes_every_type(capsys):
    assert cli.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert {line.split()[0] for line in lines} == set(discover())
    assert all(len(line.split()) > 1 for line in lines)


def test_only_selects_types_from_the_config(tmp_path, monkeypatch):
    built = []
    monkeypatch.setattr(cli, "build", lambda entries: built.extend(entries) or [Ok()])
    config = tmp_path / "c.toml"
    config.write_text('[[collectors]]\ntype = "a"\n[[collectors]]\ntype = "b"\n')
    db = str(tmp_path / "t.db")
    assert cli.main(["collect", "--config", str(config), "--db", db, "--only", "b"]) == 0
    assert built == [{"type": "b"}]
    with pytest.raises(SystemExit, match="no collectors configured of type"):
        cli.main(["collect", "--config", str(config), "--db", db, "--only", "zzz"])
