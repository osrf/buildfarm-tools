"""A source being down (build.ros2.org returning 500s) must not stop the run."""

import io
import urllib.error

import pytest

from buildfarm_health.clients import jenkins


@pytest.fixture(autouse=True)
def fresh_hosts(monkeypatch):
    monkeypatch.setattr(jenkins, "_down", {})
    monkeypatch.setattr(jenkins.time, "sleep", lambda s: None)
    monkeypatch.setenv("U", "u")
    monkeypatch.setenv("T", "t")


def test_down_host_fails_fast_for_every_later_client(monkeypatch):
    calls = []

    def urlopen(req, timeout):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, io.BytesIO())

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError):
        jenkins.Jenkins("https://build.example", "U", "T").json("/api/json")
    assert len(calls) == jenkins.MAX_ATTEMPTS
    with pytest.raises(jenkins.HostDown):
        jenkins.Jenkins("https://build.example/", "U", "T").json("/queue/api/json")
    assert len(calls) == jenkins.MAX_ATTEMPTS  # no further requests to the down host


def test_connection_errors_also_mark_the_host_down(monkeypatch):
    def urlopen(req, timeout):
        raise urllib.error.URLError("Name or service not known")

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.URLError):
        jenkins.Jenkins("https://build.example", "U", "T").json("/api/json")
    with pytest.raises(jenkins.HostDown, match="Name or service not known"):
        jenkins.Jenkins("https://build.example", "U", "T").json("/api/json")


def test_404_does_not_mark_the_host_down(monkeypatch):
    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO())

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    assert jenkins.Jenkins("https://build.example", "U", "T").json("/job/x/api/json") is None
    assert jenkins._down == {}


class Response(io.BytesIO):
    def __init__(self, body=b"", headers=None):
        super().__init__(body)
        self.headers = headers or {}


def test_json_sends_basic_auth(monkeypatch):
    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        return Response(b'{"jobs": []}')

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    assert jenkins.Jenkins("https://build.example", "U", "T").json("/api/json") == {"jobs": []}
    assert requests[0].get_header("Authorization") == "Basic dTp0"  # u:t


@pytest.mark.parametrize("size, start", [("100000", 60000), ("10", 0)])
def test_console_tail_downloads_only_the_end(monkeypatch, size, start):
    requests = []

    def urlopen(req, timeout):
        requests.append((req.get_method(), req.full_url))
        return Response(b"tail", {"X-Text-Size": size})

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    assert jenkins.Jenkins("https://build.example", "U", "T").console_tail("j", 3) == "tail"
    assert [m for m, _ in requests] == ["HEAD", "GET"]
    assert requests[1][1].endswith(f"?start={start}")


def test_console_tail_without_a_size_downloads_nothing(monkeypatch):
    methods = []

    def urlopen(req, timeout):
        methods.append(req.get_method())
        return Response()

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    assert jenkins.Jenkins("https://build.example", "U", "T").console_tail("j", 3) is None
    assert methods == ["HEAD"]


def test_transient_errors_are_retried(monkeypatch):
    attempts = []

    def urlopen(req, timeout):
        attempts.append(1)
        if len(attempts) == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO())
        return Response(b"{}")

    monkeypatch.setattr(jenkins.urllib.request, "urlopen", urlopen)
    assert jenkins.Jenkins("https://build.example", "U", "T").json("/api/json") == {}
    assert len(attempts) == 2 and jenkins._down == {}
