import time

from buildfarm_health.collectors.jenkins_builds import BuildClass, JenkinsCollector, TestFailures, breadcrumb
from buildfarm_health.runner import run
from buildfarm_health.store import Store


class StubClient:
    def __init__(self, responses):
        self.responses = responses

    def json(self, path):
        return self.responses.get(path.split("?")[0])


def build_json(number, result, age_days, fail=None, total=None):
    actions = [{}, {"failCount": fail, "skipCount": 1, "totalCount": total}] if total else [{}]
    return {
        "number": number,
        "result": result,
        "timestamp": int((time.time() - age_days * 86400) * 1000),
        "duration": 3_600_000,
        "url": f"https://ci.example/job/nightly_a/{number}/",
        "actions": actions,
    }


def collector(**kw):
    client = StubClient({
        "/api/json": {"jobs": [{"name": "nightly_a"}, {"name": "ci_linux"}]},
        "/job/nightly_a/api/json": {"builds": [
            build_json(3, None, 0.1),
            build_json(2, "UNSTABLE", 2, fail=5, total=100),  # 2: never the same UTC day as 3
            build_json(1, "SUCCESS", 90),  # outside the retention window
        ]},
    })
    return JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T",
                            match="^nightly_", client=client, **kw)


def test_collect_filters_jobs_and_window():
    builds = collector().collect()
    assert [(b.job, b.number, b.result) for b in builds] == [
        ("nightly_a", 3, "RUNNING"), ("nightly_a", 2, "UNSTABLE")]
    assert (builds[1].fail, builds[1].total) == (5, 100)
    assert builds[0].total is None


def test_views_become_sections():
    client = StubClient({
        "/view/Rci/api/json": {"jobs": [{"name": "nightly_a"}]},
        "/job/nightly_a/api/json": {"builds": [build_json(1, "SUCCESS", 1)]},
    })
    c = JenkinsCollector(label="b", base_url="x", user_env="U", token_env="T",
                         views=["Rci"], match="nightly", client=client)
    assert [b.grp for b in c.collect()] == ["Rci"]


def test_empty_job_list_is_an_error():
    import pytest

    client = StubClient({"/api/json": {"jobs": []}})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T",
                         match="^nightly_", client=client)
    with pytest.raises(RuntimeError, match="no jobs matched"):
        c.collect()


# ---- infrastructure vs. real failures (stubs only: no Jenkins calls) ----

class ConsoleClient(StubClient):
    def __init__(self, responses, tails):
        super().__init__(responses)
        self.tails, self.calls = tails, []

    def console_tail(self, job, number, nbytes=12000):
        self.calls.append(number)
        return self.tails.get(number)


def failing_job_client(tails):
    def b(number, executing=None, age=0.1):
        actions = [{"executingTimeMillis": executing}] if executing is not None else []
        return {**build_json(number, "FAILURE", age), "actions": actions}
    return ConsoleClient({
        "/api/json": {"jobs": [{"name": "nightly_a"}]},
        "/job/nightly_a/api/json": {"builds": [b(5), b(4), b(3), b(2, executing=0), b(1, executing=5000)]},
    }, tails)


def classes(records):
    return {c.number: (c.kind, c.reason) for c in records if isinstance(c, BuildClass)}


def test_console_patterns_classify_failures():
    client = failing_job_client({
        5: "curl: (7) Failed to connect to raw.githubusercontent.com port 443\nBuild step failed\n"
           "at hudson.tasks.MailSender.run\nCaused by: java.net.ConnectException: Connection refused",
        4: "colcon test failed: 3 tests failed",
        3: None,  # console size unavailable: never download the whole log
    })
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=client)
    got = classes(c.collect())
    assert got[5] == ("infra", "download failed (curl network error)")
    assert got[4] == ("code", "")
    assert got[3][0] == "unknown"
    assert got[2] == ("infra", "agent lost (no executor time)")  # from the JSON, no console needed
    assert 2 not in client.calls   # already classified from the JSON: no console fetch
    assert 1 in client.calls and got[1][0] == "unknown"  # real executor time: console is checked


def test_classification_is_bounded_and_not_repeated(tmp_path):
    client = failing_job_client({n: "build failed" for n in (3, 4, 5)})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, max_classify=2, client=client)
    c.collect()
    assert len(client.calls) == 2 and client.calls == [5, 4]  # newest first, capped

    store = Store(str(tmp_path / "t.db"))
    assert run(store, [c]) == {}
    again = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                             classify_console=True, client=failing_job_client({}))
    again.prepare(store)
    assert {(k[1], k[2]) for k in again.classified} >= {("nightly_a", 5), ("nightly_a", 4)}


def test_custom_patterns_extend_the_defaults():
    client = failing_job_client({5: "license server timed out", 4: "x", 3: "x"})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, infra_patterns=["license server"], client=client)
    assert classes(c.collect())[5][0] == "infra"


def test_a_mailer_stack_trace_alone_is_not_an_infra_failure():
    # Every failed build tries to send mail, so with SMTP down this trace ends every failing console.
    mail_noise = ("colcon test: 3 tests failed\nat hudson.tasks.MailSender.run(MailSender.java:131)\n"
                  "Caused by: java.net.ConnectException: Connection refused\nFinished: FAILURE")
    client = failing_job_client({5: mail_noise, 4: mail_noise, 3: mail_noise, 1: mail_noise})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=client)
    assert classes(c.collect())[5] == ("code", "")


def test_server_side_download_errors_are_infra():
    client = failing_job_client({5: "curl: (22) The requested URL returned error: 503", 4: "curl: (22) The requested URL "
                                 "returned error: 404", 3: "x", 1: "x"})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=client)
    got = classes(c.collect())
    assert got[5][0] == "infra" and got[4][0] == "code"   # a 404 is a bad URL, not flaky infrastructure


def test_breadcrumb_names_the_failed_packages():
    summary = "Summary: 306 packages finished [1h 1min]\n  1 package failed: ros2_transport\n  3 packages had stderr output: a b c"
    assert breadcrumb(summary) == "build failed: ros2_transport"
    assert breadcrumb("  5 packages failed: a b c d e") == "build failed: a, b, c (+2 more)"
    # no summary (cut off): fall back to the per-package failure lines, deduplicated
    assert breadcrumb("Failed   <<< ros2_transport [ 16.2s, exited with code 2 ]\nFailed   <<< ros2_transport [x]") \
        == "build failed: ros2_transport"
    assert breadcrumb("colcon test: 3 tests failed") == ""


def test_real_failures_get_a_breadcrumb_and_oom_is_infra():
    oom = ("c++: fatal error: Killed signal terminated program cc1plus\n"
           "Failed   <<< ros2_transport [ 3min, exited with code 2 ]\n  1 package failed: ros2_transport")
    plain = "error: expected ';'\nFailed   <<< ros2_transport [ 3min, exited with code 2 ]\n  1 package failed: ros2_transport"
    client = failing_job_client({5: oom, 4: plain, 3: "x", 1: "x"})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=client)
    got = classes(c.collect())
    assert got[5] == ("infra", "out of memory; build failed: ros2_transport")
    assert got[4] == ("code", "build failed: ros2_transport")


def test_vcs_import_failure_is_infra():
    tail = ("subprocess.CalledProcessError: Command '['vcs', 'import', '/tmp/ws/src', '--force', '--retry', "
            "'5', '--input', '/tmp/ws/0.repos']' returned non-zero exit status 1.")
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=failing_job_client({5: tail}))
    assert classes(c.collect())[5] == ("infra", "source checkout failed (vcs import)")


def test_apt_mirror_fetch_failure_is_infra():
    # nightly_linux_release #4074: the docker image build hit a mirror mid-sync; SMTP noise follows.
    tail = ("E: Failed to fetch http://security.ubuntu.com/ubuntu/pool/main/p/perl/perl-base_5.40.1-7ubuntu0.4"
            "_amd64.deb  404  Not Found [IP: 91.189.91.82 80]\nE: Unable to fetch some archives, maybe run apt "
            "update or try with --fix-missing?\nBuild step 'Execute shell' marked build as failure\n"
            "at hudson.tasks.MailSender.run(MailSender.java:131)\nFinished: FAILURE")
    client = failing_job_client({5: tail, 4: "E: Unable to locate package python3-nope", 3: "x", 1: "x"})
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=client)
    got = classes(c.collect())
    assert got[5] == ("infra", "apt package download failed (mirror out of sync)")
    assert got[4][0] == "code"   # a missing package is a real error


def test_hand_diagnosed_builds_are_infra_without_reading_consoles():
    client = failing_job_client({})
    c = JenkinsCollector(label="b", base_url="x", user_env="U", token_env="T", match="^nightly_", client=client,
                         infra_builds={"nightly_a#4": "source checkout failed", "nightly_a#2": "by hand"})
    got = classes(c.collect())
    assert got[4] == ("infra", "source checkout failed")
    assert got[2] == ("infra", "by hand")  # wins over the automatic no-executor-time class
    assert 5 not in got and client.calls == []


def test_builds_and_test_failures_are_stored(tmp_path):
    client = StubClient({
        "/api/json": {"jobs": [{"name": "nightly_a"}]},
        "/job/nightly_a/api/json": {"builds": [build_json(2, "UNSTABLE", 0.1, fail=1, total=10)]},
    })
    client.text = lambda path: ("<cases><case><className>pkg.TestA</className><name>does_a_thing</name>"
                                "<age>1</age><failedSince>2</failedSince></case></cases>")
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         tests=True, client=client)
    store = Store(str(tmp_path / "t.db"))
    assert run(store, [c]) == {}
    assert run(store, [c]) == {}  # a second run neither duplicates rows nor refetches the report
    assert [r["number"] for r in store.query("SELECT number FROM health_build")] == [2]
    assert [r["name"] for r in store.query("SELECT name FROM health_test_failure")] == ["does_a_thing"]
    assert c.fetched == {("ci.example", "nightly_a", 2)}


def unstable_job(report):
    client = StubClient({
        "/api/json": {"jobs": [{"name": "nightly_a"}]},
        "/job/nightly_a/api/json": {"builds": [
            build_json(n, "UNSTABLE", 0.1 * (4 - n), fail=1, total=10) for n in (3, 2, 1)]},
    })
    client.requests = []

    def text(path):
        client.requests.append(path)
        return report

    client.text = text
    return client


def report_collector(client, **kw):
    return JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T",
                            match="^nightly_", tests=True, client=client, **kw)


def test_a_login_page_instead_of_a_report_stops_further_requests(capsys):
    client = unstable_job("<!DOCTYPE html><p>challenge")
    records = report_collector(client).collect()
    assert len(client.requests) == 1
    assert not any(isinstance(r, TestFailures) for r in records)
    assert "skipping test reports this run" in capsys.readouterr().out


def test_report_fetches_are_capped_newest_first(capsys):
    client = unstable_job("<cases/>")
    report_collector(client, max_test_fetches=2).collect()
    assert [p.split("/")[3] for p in client.requests] == ["3", "2"]
    assert "1 test reports still to fetch" in capsys.readouterr().out


def test_missing_report_is_not_recorded_as_fetched():
    records = report_collector(unstable_job(None)).collect()
    assert not any(isinstance(r, TestFailures) for r in records)


def test_one_unreadable_console_does_not_lose_the_others(capsys):
    client = failing_job_client({4: "build failed"})
    original = client.console_tail

    def console_tail(job, number):
        if number == 5:
            raise OSError("reset")
        return original(job, number)

    client.console_tail = console_tail
    c = JenkinsCollector(label="ci.example", base_url="x", user_env="U", token_env="T", match="^nightly_",
                         classify_console=True, client=client)
    got = classes(c.collect())
    assert 5 not in got and got[4][0] == "code"
    assert "could not classify nightly_a #5: reset" in capsys.readouterr().out
