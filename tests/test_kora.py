import json

import httpx
import pytest

from agent_factory.api import ROOT
from agent_factory.db import connect
from agent_factory.kora import Kora, advance, continuation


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
    starts = []

    def handler(request):
        assert request.headers["authorization"] == "Bearer fake"
        calls.append(request.url.path)
        if request.url.path.endswith("/runs"):
            starts.append(json.loads(request.content)["initial_message"])
            return httpx.Response(201, json={"id": f"run-{len(starts)}"})
        if request.url.path.endswith("/messages"):
            return httpx.Response(204)
        if request.url.path.endswith("/events"):
            seq = int(request.url.params["after_seq"])
            event = {"sequence_no": seq + 1, "event_type": "message_complete",
                     "payload": {"text": f"reply {seq}", "thinking": "private"}}
            return httpx.Response(200, json={"events": [event], "has_more": False})
        return httpx.Response(200, json={"state": state, "id": f"run-{len(starts)}",
                                         "agent_type_id": "agent-1"})

    kora = Kora("https://example.org", "fake", httpx.MockTransport(handler))
    assert run(kora) and run(kora)
    assert calls[0] == "/api/v1/runs"
    for state in ("idle", "completed"):
        client.post(path + "/messages", headers={"Idempotency-Key": state}, json={"content": state})
        assert run(kora) and run(kora)
    result = client.get(path).json()
    assert [(t["remote_run_id"], t["reply_seq"]) for t in result["turns"]] == [
        ("run-1", 1), ("run-1", 2), ("run-2", 1)
    ]
    assert '"run": "run-1"' in starts[1] and '"sequence": 2' in starts[1]
    assert "reply 1" in starts[1] and "private" not in starts[1]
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
        return httpx.Response(200, json={"id": "r", "agent_type_id": "a", "state": "idle", "events": [
            {"sequence_no": 2, "event_type": "message_complete",
             "payload": {"text": "partial", "interrupted": True}}]})

    kora = Kora("https://example.org", "fake", httpx.MockTransport(interrupted))
    assert kora.read("r", 1, "a") == (2, None, "incomplete answer")


def test_json_poll_survives_replay_and_sparse_pages(client, monkeypatch):
    path = setup(client, monkeypatch)
    cursors = []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(201, json={"id": "reader-run"})
        if not request.url.path.endswith("/events"):
            return httpx.Response(200, json={"id": "reader-run", "agent_type_id": "agent-1", "state": "active"})
        assert request.headers["accept"] == "application/json"
        cursor = int(request.url.params["after_seq"])
        cursors.append(cursor)
        if len(cursors) == 1:
            data = [{"sequence_no": 7, "event_type": "run_state"}]
        elif len(cursors) == 2:
            raise httpx.ReadTimeout("page interrupted")
        else:
            data = [{"sequence_no": 7, "event_type": "message_complete",
                     "payload": {"text": "duplicate"}},
                    {"sequence_no": 11, "event_type": "message_complete",
                     "payload": {"text": "answer"}}]
        return httpx.Response(200, json={"events": data, "has_more": len(cursors) == 1})

    transport = httpx.MockTransport(handler)
    for _ in range(4):
        # Each worker must recover the persisted cursor independently.
        runtime = Kora("https://test.invalid", "fixture", transport)
        assert run(runtime)
        runtime.http.close()
    assert cursors == [0, 7, 7]
    assert client.get(path).json()["turns"][0]["reply"] == "answer"


def test_provider_budget_stops_polling(client, monkeypatch):
    path = setup(client, monkeypatch)

    def handler(request):
        if request.method == "POST":
            return httpx.Response(201, json={"id": "limited"})
        assert request.url.path.endswith("/limited")
        return httpx.Response(200, json={"id": "limited", "agent_type_id": "agent-1", "state": "budget_exhausted"})

    runtime = Kora("https://test.invalid", "fixture", httpx.MockTransport(handler))
    assert run(runtime) and run(runtime) and not run(runtime)
    assert client.get(path).json()["hold"] == "budget_exhausted"


def test_concurrent_worker_cannot_replace_pending_dispatch(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = setup(client, monkeypatch)
    received, release = Event(), Event()

    def pending(request):
        assert request.method == "POST"
        received.set()
        assert release.wait(timeout=10)
        return httpx.Response(201, json={"id": "one-run"})

    runtime = Kora("https://test.invalid", "fixture", httpx.MockTransport(pending))
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(run, runtime)
        try:
            assert received.wait(timeout=5)
            assert not run(runtime)
            assert client.get(path).json()["hold"] == "reconcile dispatch"
        finally:
            release.set()
        assert first.result(timeout=5)
    assert client.get(path).json()["remote_id"] == "one-run"


def test_continuation_context_is_bounded_and_valid_json():
    prior = {"remote_run_id": "run-1", "reply_seq": 43, "content": "x" * 8000,
             "reply": '"\n' * 8000}
    prompt = continuation(prior, "new question")
    context = prompt.split(": ", 1)[1].split("\nNew request: ")[0]
    assert len(context) <= 4000
    data = json.loads(context)
    assert data["content"] and data["reply"] and data["sequence"] == 43
    assert prompt.endswith("new question")


@pytest.mark.parametrize("case", ["starting", "wrong_agent", "wrong_run", "missing_evidence"])
def test_followup_only_on_verified_run(client, monkeypatch, case):
    path = setup(client, monkeypatch)
    state = "active"
    posts = []

    def handler(request):
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(201, json={"id": "live"})
        if request.url.path.endswith("/events"):
            event = {"event_type": "message_complete", "sequence_no": 9,
                     "payload": {"text": "ready"}}
            return httpx.Response(200, json={"events": [event], "has_more": False})
        return httpx.Response(200, json={
            "id": "other" if state != "active" and case == "wrong_run" else "live",
            "agent_type_id": "other" if state != "active" and case == "wrong_agent" else "agent-1",
            "state": state,
        })

    runtime = Kora("https://test.invalid", "fixture", httpx.MockTransport(handler))
    assert run(runtime)
    assert client.post(path + "/messages", json={"content": "follow"}).is_success
    assert run(runtime)
    state = "starting"
    if case == "missing_evidence":
        state = "completed"
        with connect() as db:
            db.execute("UPDATE turns SET reply_seq=NULL WHERE position=1")
    assert run(runtime)
    assert posts == ["/api/v1/runs"]
    result = client.get(path).json()
    if case == "starting":
        assert result["state"] == "queued"
        state = "idle"
        assert run(runtime)
        assert posts[-1] == "/api/v1/runs/live/messages"
    else:
        expected = "missing reply evidence" if case == "missing_evidence" else "run identity mismatch"
        assert result["hold"] == expected
        assert not run(runtime)


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_dispatch_reports_access_failure(client, monkeypatch, status):
    path = setup(client, monkeypatch)
    runtime = Kora("https://test.invalid", "fixture",
                   httpx.MockTransport(lambda req: httpx.Response(status, text="private detail")))
    assert run(runtime) and not run(runtime)
    assert client.get(path).json()["hold"] == "Kora access denied"


@pytest.mark.parametrize("identity", [{"id": "another", "agent_type_id": "a"},
                                      {"id": "r", "agent_type_id": "another"}, {}])
def test_unverified_run_does_not_read_events(identity):
    def handler(req):
        assert req.url.path == "/api/v1/runs/r"
        return httpx.Response(200, json={**identity, "state": "idle"})

    runtime = Kora("https://test.invalid", "fixture", httpx.MockTransport(handler))
    assert runtime.read("r", 17, "a") == (17, None, "run identity mismatch")
