import httpx

from agent_factory.api import ROOT
from agent_factory.db import connect
from agent_factory.kora import Kora, advance


def setup(client, monkeypatch):
    monkeypatch.setenv("KORA_AGENTS", '{"reader":"agent-1"}')
    monkeypatch.setenv("FACTORY_TOKEN", "test-only")
    assert client.get(ROOT).status_code == 401
    client.headers.update({"Authorization": "Bearer test-only", "Idempotency-Key": "first"})
    assert client.post(ROOT, json={"agent": "other", "request": "test"}).status_code == 403
    return client.post(ROOT, json={"agent": "reader", "request": "test"}).json()["status_url"]


def run(kora):
    with connect() as db:
        db.execute("UPDATE work SET poll_after=now()")
    return advance(kora)


def test_replay_and_expiration(client, monkeypatch):
    path = setup(client, monkeypatch)
    calls = []
    state = "idle"

    def handler(request):
        assert request.headers["authorization"] == "Bearer fake"
        calls.append(request.url.path)
        if request.url.path.endswith("/runs"):
            return httpx.Response(201, json={"id": f"run-{len(calls)}"})
        if request.url.path.endswith("/messages"):
            return httpx.Response(204)
        if request.url.path.endswith("/events"):
            seq = int(request.url.params["after_seq"])
            event = {"sequence_no": seq + 1, "event_type": "message_complete",
                     "payload": {"text": f"reply {seq}", "thinking": "private"}}
            return httpx.Response(200, json={"events": [event], "has_more": False})
        return httpx.Response(200, json={"state": state})

    kora = Kora("https://example.org", "fake", httpx.MockTransport(handler))
    assert run(kora) and run(kora)
    assert calls[0] == "/api/v1/runs"
    for state in ("idle", "completed"):
        client.post(path + "/messages", headers={"Idempotency-Key": state}, json={"content": state})
        assert run(kora) and run(kora)
    result = client.get(path).json()
    assert calls.count("/api/v1/runs") == 2
    assert calls.count("/api/v1/runs/run-1/messages") == 1
    assert [t["reply"] for t in result["turns"]] == ["reply 0", "reply 1", "reply 0"]


def test_ambiguous_post_never_retries(client, monkeypatch):
    path = setup(client, monkeypatch)
    calls = []

    def timeout(request):
        calls.append(request)
        raise httpx.ReadTimeout("response lost")

    kora = Kora("https://example.org", "fake", httpx.MockTransport(timeout))
    assert run(kora)
    assert not run(kora)
    assert len(calls) == 1
    assert client.get(path).json()["hold"] == "reconcile dispatch"


def test_partial_response():
    def interrupted(request):
        return httpx.Response(200, json={"state": "idle", "events": [
            {"sequence_no": 2, "event_type": "message_complete",
             "payload": {"text": "partial", "interrupted": True}}]})

    kora = Kora("https://example.org", "fake", httpx.MockTransport(interrupted))
    assert kora.read("r", 1) == (2, None, "incomplete answer")
