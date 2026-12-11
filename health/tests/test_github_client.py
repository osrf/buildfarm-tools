import io
import json

import pytest

from buildfarm_health.clients import github


def respond(monkeypatch, body):
    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(github.urllib.request, "urlopen", urlopen)
    return requests


def test_sends_token_and_variables(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    requests = respond(monkeypatch, {"data": {"ok": 1}})
    assert github.graphql("query", {"a": "b"}) == {"ok": 1}
    assert requests[0].get_header("Authorization") == "Bearer secret"
    assert json.loads(requests[0].data) == {"query": "query", "variables": {"a": "b"}}


def test_graphql_errors_raise(monkeypatch):
    respond(monkeypatch, {"errors": [{"message": "nope"}]})
    with pytest.raises(RuntimeError, match="nope"):
        github.graphql("query", {}, token="t")


def test_token_is_required(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        github.graphql("query", {})
