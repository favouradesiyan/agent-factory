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
            return state["published"]

        def checks(self, *args):
            return state["checks"]

    monkeypatch.setattr(flow, "Forge", Repo)
    monkeypatch.setattr(readiness, "Forge", Repo)

    def runtime(req):
        if req.method == "GET":
            return httpx.Response(200, json={"id": req.url.path.split("/")[-1],
                                            "budget": {"per_run_limit_usd": state.get("cost", 1)}})
        state["starts"].append(json.loads(req.content)["agent_type_id"])
        if state.get("lost"):
            raise httpx.ReadTimeout("unknown")
        if state["starts"][-1] == "b":
            state["published"] = {"number": 1, "url": "https://example.invalid/draft"}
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
            "state": state["phase"], "profile": state.get("profile", "shared"),
            "revision": state.get("rev", "r1"),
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


@pytest.mark.parametrize("change", ["expiry", "denied", "moved", "revision", "profile", "timeout", "failed"])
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
    elif change == "profile":
        s["profile"] = "other"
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


def test_ready_evidence_is_fenced_after_transport_error(waiting):
    waiting["phase"] = "ready"
    poll(waiting)
    waiting["unavailable"] = True
    poll(waiting)
    retry(waiting)
    assert not waiting["starts"]


def test_two_plans_release_only_cancelled_consumer(waiting, client):
    s = waiting
    first = client.get(s["path"]).json()
    second = client.post("/v1/factory/plans", json=first["spec"],
                         headers={"Idempotency-Key": "other"}).json()["status_url"]
    assert client.post(second + "/decisions", json={"action": "approve", "revision": 1}).is_success
    # Select the new plan while the original builder is waiting.
    with connect() as db:
        db.execute("UPDATE plans SET wake_at=now()+interval '1 hour' WHERE id=%s", (first["id"],))
    assert flow.tick()
    with connect() as db:
        db.execute("UPDATE turns SET reply='plan' WHERE work_id IN "
                   "(SELECT id FROM work WHERE agent='planner')")
        db.execute("UPDATE plans SET wake_at=now() WHERE id<>%s", (first["id"],))
        db.execute("UPDATE work SET poll_after=now()+interval '1 hour' WHERE owner_plan=%s",
                   (first["id"],))
    assert flow.tick()
    assert kora.advance(s["runtime"])
    with connect() as db:
        leases = db.execute("SELECT l.lease_id,w.owner_plan FROM capacity_leases l "
                            "JOIN work w ON w.id=l.work_id").fetchall()
    assert len({r["lease_id"] for r in leases}) == 2
    first_id = next(r["lease_id"] for r in leases if str(r["owner_plan"]) == first["id"])
    assert readiness.reconcile(s["transport"])
    assert readiness.reconcile(s["transport"])
    assert client.post(s["path"] + "/decisions", json={"action": "cancel", "revision": 2}).is_success
    with connect() as db:
        db.execute("UPDATE capacity_leases SET due=now()-interval '1 hour' WHERE lease_id=%s", (first_id,))
    assert readiness.reconcile(s["transport"])
    assert s["requests"][-1] == ("DELETE", f"/v1/leases/{first_id}")
    assert client.get(second).json()["capacity"][0]["state"] == "warming"


def test_stale_review_is_not_started(waiting, client, monkeypatch):
    s = waiting
    s["phase"] = "ready"
    poll(s)
    retry(s)
    with connect() as db:
        db.execute("UPDATE turns SET reply='built' WHERE reply IS NULL")
    monkeypatch.setattr(flow, "writer_stopped", lambda *args: True)
    tick()
    poll(s)
    tick()
    retry(s)
    s["checks"] = "failed"
    poll(s)
    retry(s)
    tick()
    assert s["starts"] == ["b"]
    assert client.get(s["path"]).json()["phase"] == "blocked"


def test_slack_uses_frozen_approval_and_reports_wait(waiting, client):
    report = client.get(waiting["path"]).json()
    assert report["capacity"][0]["state"] == "requested"
    with connect() as db:
        db.execute("INSERT INTO slack_threads(id,team,channel,root,owner_id,plan_id) "
                   "VALUES (gen_random_uuid(),'T','C','1','U',%s)", (report["id"],))
        slack.collect(db)
        slack.collect(db)
        notes = [r["body"] for r in db.execute("SELECT body FROM outbox")]
    assert sum("capacity waiting" in n for n in notes) == 1
    assert all("capacity.invalid" not in n and "private text" not in n for n in notes)


def test_worker_crash_reclaims_same_id_and_fences_old_response(waiting):
    s = waiting
    with connect() as db:
        abandoned = readiness.claim(db)
    with connect() as db:
        db.execute("UPDATE capacity_leases SET claimed_until=now()-interval '1 second'")
    assert readiness.reconcile(s["transport"])
    assert s["requests"] == [("PUT", f"/v1/leases/{abandoned['lease_id']}")]
    with connect() as db:
        readiness.finish(db, abandoned, "PUT", None, "capacity failed")
        assert db.execute("SELECT state FROM capacity_leases").fetchone()["state"] == "warming"
    retry(s)
    assert not s["starts"]


def test_repair_uses_new_lease_and_rechecks_head(waiting, client, monkeypatch):
    s = waiting
    s.update(phase="ready", checks="failed")
    poll(s)
    retry(s)
    with connect() as db:
        db.execute("UPDATE turns SET reply='built' WHERE reply IS NULL")
    monkeypatch.setattr(flow, "writer_stopped", lambda *args: True)
    tick()
    poll(s)
    tick()  # Failed checks consume the repair, before the next warm-up.
    tick()
    retry(s)
    s["phase"] = "warming"
    poll(s)
    assert s["requests"][-1][1] != s["requests"][0][1]
    old_head = readiness.Forge.head
    monkeypatch.setattr(readiness.Forge, "head", lambda self, branch:
                        old_head(self, branch) if branch == "main" else "f" * 40)
    s["phase"] = "ready"
    poll(s)
    retry(s)
    tick()
    report = client.get(s["path"]).json()
    assert report["phase"] == "blocked" and report["tasks"][0]["repairs"] == 1
    assert s["starts"] == ["b"] and report["runs"] == 3


@pytest.mark.parametrize("change", ["budget", "agent", "profile", "stale"])
def test_dispatch_rechecks_after_ready(waiting, monkeypatch, change):
    s = waiting
    s["phase"] = "ready"
    poll(s)
    if change == "budget":
        s["cost"] = 2
    elif change == "agent":
        monkeypatch.setenv("KORA_AGENTS", '{"planner":"p","builder":"b2","reviewer":"r"}')
    elif change == "profile":
        monkeypatch.setenv("CAPACITY_PROFILES", "{}")
    else:
        with connect() as db:
            db.execute("UPDATE capacity_leases SET checked_at=now()-interval '30 seconds'")
    retry(s)
    assert not s["starts"]
    if change == "stale":
        poll(s)
        retry(s)
        assert s["starts"] == ["b"]


def test_paused_active_writer_retains_capacity_until_cancel(waiting, client):
    s = waiting
    s["phase"] = "ready"
    poll(s)
    retry(s)
    for action, revision in [("pause", 2), ("cancel", 3)]:
        assert client.post(s["path"] + "/decisions",
                           json={"action": action, "revision": revision}).is_success
        poll(s)
    assert [method for method, _ in s["requests"]] == ["PUT", "PUT"]
    report = client.get(s["path"]).json()
    assert report["history"][-1]["action"] == "capacity_unconfirmed"
    assert not report["capacity"]
    with connect() as db:
        assert db.execute("SELECT count(*) AS n FROM writers").fetchone()["n"] == 1


def test_slow_verification_does_not_refresh_old_evidence(waiting):
    s = waiting
    s["phase"] = "ready"
    with connect() as db:
        row = readiness.claim(db)
    row["observed"] -= timedelta(seconds=20)
    evidence = readiness.capacity.request(
        "PUT", row["lease_id"], row["policy"]["capacity"]["builder"], s["transport"])
    with connect() as db:
        readiness.finish(db, row, "PUT", evidence, None)
    retry(s)
    assert not s["starts"]
    poll(s)
    retry(s)
    assert s["starts"] == ["b"]


def test_expired_claim_cannot_commit_even_before_reclaim(waiting):
    with connect() as db:
        row = readiness.claim(db)
    with connect() as db:
        db.execute("UPDATE capacity_leases SET claimed_until=now()-interval '1 second'")
        readiness.finish(db, row, "PUT", None, "capacity failed")
        assert db.execute("SELECT state FROM capacity_leases").fetchone()["state"] == "requested"
    assert readiness.reconcile(waiting["transport"])
    assert not waiting["starts"]
