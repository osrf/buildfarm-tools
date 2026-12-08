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
