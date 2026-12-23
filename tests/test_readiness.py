"""Synthetic runtime, capacity and forge. Only PostgreSQL is real."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agent_factory import flow, kora, readiness, slack
from agent_factory.db import connect


@pytest.fixture
def waiting(client, monkeypatch):
    monkeypatch.setenv("CAPACITY_URL", "https://capacity.invalid")
    monkeypatch.setenv("CAPACITY_TOKEN", "fixture")
    monkeypatch.setenv("CAPACITY_PROFILES", json.dumps({
        alias: {"profile": "shared", "revision": "r1", "max_wait_seconds": 600}
        for alias in ("builder", "reviewer")
    }))
    monkeypatch.setenv("KORA_AGENTS", '{"planner":"p","builder":"b","reviewer":"r"}')
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"]
    }))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        "app": {"provider": "gitlab", "id": 1, "path": "example/app", "checks": ["unit"]}
    }))
    monkeypatch.setenv("FACTORY_TOKEN", "fixture")
    client.headers.update({"Authorization": "Bearer fixture", "Idempotency-Key": "plan"})
    spec = {"runtime": "kora", "max_cost_cents": 200,
            "tasks": [{"id": "one", "project": "app", "request": "private text"}]}
    path = client.post("/v1/factory/plans", json=spec).json()["status_url"]
    assert client.post(path + "/decisions", json={"action": "approve", "revision": 1}).is_success

    state = {"requests": [], "starts": [], "phase": "warming", "base": "a" * 40,
             "path": path, "checks": "passed"}

    class Repo:
        def __init__(self, *args):
            self.http = self

        def close(self):
            pass

        def head(self, branch):
            return state["base"] if branch == "main" else "b" * 40

        def draft(self, *args):
            return "https://example.invalid/draft"

        def checks(self, *args):
            return state["checks"]

    monkeypatch.setattr(flow, "Forge", Repo)
    monkeypatch.setattr(readiness, "Forge", Repo)

    def runtime(req):
        if req.method == "GET":
            return httpx.Response(200, json={"id": req.url.path.split("/")[-1],
                                            "budget": {"per_run_limit_usd": 1}})
        state["starts"].append(json.loads(req.content)["agent_type_id"])
        if state.get("lost"):
            raise httpx.ReadTimeout("unknown")
        return httpx.Response(201, json={"id": "abc"})

    def capacity(req):
        state["requests"].append((req.method, req.url.path))
        if req.method == "DELETE":
            return httpx.Response(204)
        if state.get("hook"):
            state.pop("hook")()
        if state.get("unavailable"):
            raise httpx.ReadTimeout("connection lost")
        return httpx.Response(state.get("status", 200), json={
            "state": state["phase"], "profile": "shared", "revision": state.get("rev", "r1"),
            "expires_at": (datetime.now(timezone.utc) + timedelta(
                seconds=state.get("ttl", 180))).isoformat(),
        })

    state["transport"] = httpx.MockTransport(capacity)
    state["runtime"] = kora.Kora("https://runtime.invalid", "fixture", httpx.MockTransport(runtime))
    assert flow.tick()
    with connect() as db:
        db.execute("UPDATE turns SET reply='plan'")
        db.execute("UPDATE plans SET wake_at=now()")
    assert flow.tick()
    assert kora.advance(state["runtime"])
    assert state["starts"] == []
    yield state
    state["runtime"].http.close()


def retry(state):
    with connect() as db:
        db.execute("UPDATE work SET poll_after=now()")
    return kora.advance(state["runtime"])


def poll(state):
    with connect() as db:
        db.execute("UPDATE capacity_leases SET due=now()")
    assert readiness.reconcile(state["transport"])


def tick():
    with connect() as db:
        db.execute("UPDATE plans SET wake_at=now()")
    assert flow.tick()


def test_warm_restart_renew_and_review(waiting, client, monkeypatch):
    s = waiting
    s["unavailable"] = True
    poll(s)
    s["unavailable"] = False
    poll(s)
    assert retry(s) and not s["starts"]
    s["phase"] = "ready"
    poll(s)
    assert retry(s) and s["starts"] == ["b"]
    poll(s)
    assert [method for method, _ in s["requests"]] == ["PUT", "PUT", "GET", "PUT"]
    assert len({path for _, path in s["requests"]}) == 1
    assert client.get(s["path"]).json()["reserved_cost_cents"] == 100
    with connect() as db:
        db.execute("UPDATE turns SET reply='built' WHERE reply IS NULL")
    monkeypatch.setattr(flow, "writer_stopped", lambda *args: True)
    tick()
    poll(s)
    assert s["requests"][-1][0] == "DELETE"
    tick()
    assert retry(s)
    poll(s)
    assert s["requests"][-1][1] != s["requests"][0][1]
    assert retry(s) and s["starts"] == ["b", "r"]
    with connect() as db:
        db.execute("UPDATE turns SET reply='APPROVE' WHERE reply IS NULL")
    tick()
    poll(s)
    assert s["requests"][-1][0] == "DELETE"
    tick()
    report = client.get(s["path"]).json()
    assert report["phase"] == "complete" and report["runs"] == 3
    assert report["reserved_cost_cents"] == 200


@pytest.mark.parametrize("change", ["expiry", "denied", "moved", "revision", "timeout", "failed"])
def test_fail_closed(waiting, change, client):
    s = waiting
    s["phase"] = "ready"
    if change == "expiry":
        s["ttl"] = -1
    elif change == "denied":
        s["status"] = 403
    elif change == "moved":
        s["base"] = "f" * 40
    elif change == "revision":
        s["rev"] = "other"
    elif change == "timeout":
        with connect() as db:
            db.execute("UPDATE capacity_leases SET deadline=now()")
    else:
        s["phase"] = "failed"
    poll(s)
    retry(s)
    tick()
    assert client.get(s["path"]).json()["phase"] == "blocked"
    assert not s["starts"]
    poll(s)
    assert s["requests"][-1][0] == "DELETE"


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_late_response(waiting, client, action):
    s = waiting
    s["phase"] = "ready"

    def during_put():
        # A second worker cannot claim the same lease and no lock prevents cancellation.
        assert not readiness.reconcile(s["transport"])
        assert client.post(s["path"] + "/decisions",
                           json={"action": action, "revision": 2}).is_success

    s["hook"] = during_put
    poll(s)
    poll(s)
    assert s["requests"][-1][0] == "DELETE"
    assert not retry(s) and not s["starts"]
    if action == "pause":
        assert client.post(s["path"] + "/decisions",
                           json={"action": "resume", "revision": 3}).is_success
        retry(s)
        poll(s)
        retry(s)
        assert s["starts"] == ["b"]
        assert s["requests"][-1][1] != s["requests"][0][1]
        assert client.get(s["path"]).json()["reserved_cost_cents"] == 100


def test_unknown_start_is_never_replayed(waiting):
    waiting.update(phase="ready", lost=True)
    poll(waiting)
    retry(waiting)
    poll(waiting)
    assert not retry(waiting) and waiting["starts"] == ["b"]
    with connect() as db:
        assert db.execute("SELECT hold FROM work WHERE agent='builder'").fetchone()[
            "hold"] == "reconcile dispatch"
        assert db.execute("SELECT count(*) AS n FROM writers").fetchone()["n"] == 1
