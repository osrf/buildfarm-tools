import pytest

from buildfarm_health.collectors.build_queue import BuildQueueCollector

NOW = 1_800_000_000.0
DISTROS = {"R": "rolling", "L": "lyrical", "J": "jazzy", "H": "humble"}


class Client:
    def json(self, path):
        assert path.startswith("/queue/api/json")
        ms = lambda age_s: (NOW - age_s) * 1000
        return {"items": [
            {"task": {"name": "Rbin_uR64__rclcpp__ubuntu_resolute_amd64__binary"}, "inQueueSince": ms(600),
             "buildable": True, "blocked": False},
            {"task": {"name": "Rbin_uR64__rclcpp_action__ubuntu_resolute_amd64__binary"},
             "inQueueSince": ms(3600), "buildable": False, "blocked": True},
            {"task": {"name": "Rrel_sync-packages-to-testing_resolute_amd64"}, "inQueueSince": ms(60),
             "buildable": False, "blocked": False},
            {"task": {"name": "Lci__nightly-release_ubuntu_resolute_amd64"}, "inQueueSince": ms(120),
             "buildable": True, "blocked": False},
            {"task": {"name": "some_unrelated_job"}, "inQueueSince": ms(9999), "buildable": True},
        ]}


def metrics():
    obs = BuildQueueCollector(DISTROS, client=Client(), clock=lambda: NOW).collect()
    return {(o.labels["distro"], o.metric): o.value for o in obs}


def test_counts_per_distro():
    m = metrics()
    assert (m[("rolling", "queue_total")], m[("rolling", "queue_buildable")],
            m[("rolling", "queue_blocked")], m[("rolling", "queue_oldest_s")]) == (3, 1, 1, 3600)
    assert m[("lyrical", "queue_total")] == 1 and m[("lyrical", "queue_oldest_s")] == 120
    # distros with nothing queued still report 0, and unattributable jobs are ignored
    assert m[("humble", "queue_total")] == 0 and m[("humble", "queue_oldest_s")] == 0
    assert {d for d, _ in m} == {"rolling", "lyrical", "jazzy", "humble"}


def test_missing_queue_is_an_error():
    class Gone:
        def json(self, path):
            return None

    with pytest.raises(RuntimeError, match="no build queue"):
        BuildQueueCollector(DISTROS, client=Gone()).collect()
