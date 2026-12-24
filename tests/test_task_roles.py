"""Task routing is explicit, bound to approval and independent across a plan."""

import json

import httpx
import pytest
from pydantic import ValidationError

from agent_factory import flow, kora, readiness, slack
from agent_factory.db import connect
from agent_factory.forge import Blocked
from agent_factory.plan import Plan


AGENTS = {"planner": "p", "builder": "b", "reviewer": "r",
          "architect": "p2", "specialist": "b2", "auditor": "r2"}
GRANTS = {"planner": ["planner", "architect"], "implementer": ["builder", "specialist"],
          "reviewer": ["reviewer", "auditor"]}
DEFAULTS = {"planner": "planner", "implementer": "builder", "reviewer": "reviewer"}
SPECIAL = {"planner": "architect", "implementer": "specialist", "reviewer": "auditor"}
TASK = {"id": "schema", "project": "app", "request": "Add a table"}
SPEC = {"runtime": "kora", "tasks": [TASK, dict(TASK, id="api", needs=["schema"],
                                                  roles={"implementer": "specialist"})],
        "max_cost_cents": 500}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("KORA_AGENTS", json.dumps(AGENTS))
    monkeypatch.setenv("FACTORY_ROLES", json.dumps(GRANTS))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        "app": {"provider": "github", "id": 12, "path": "demo/app", "checks": ["unit"]}}))
    monkeypatch.setenv("FACTORY_TOKEN", "fixture")
    return Plan.model_validate(SPEC)


def test_inherit_and_freeze(configured, monkeypatch):
    profile = {"profile": "large", "revision": "r2", "max_wait_seconds": 90}
    monkeypatch.setenv("CAPACITY_PROFILES", json.dumps({"specialist": profile, "auditor": profile}))
    policy = flow.policy(configured)
    assert policy["task_roles"] == {"schema": DEFAULTS, "api": DEFAULTS | {"implementer": "specialist"}}
    assert policy["agents"] == {"planner": "p", "builder": "b", "reviewer": "r", "specialist": "b2"}
    assert policy["capacity"] == {"specialist": profile}
    text = slack.summary("plan", configured, policy)
    assert "specialist" in text and "large" in text and "USD 5.00" in text
    assert "auditor" not in text
    old = Plan.model_validate(dict(SPEC, tasks=[TASK]))
    assert set(flow.policy(old)) == {"agents", "targets"}
    assert old.model_dump(exclude_none=True)["tasks"] == [dict(TASK, needs=[])]
    monkeypatch.setenv("CAPACITY_PROFILES", "{}")
    with pytest.raises(Blocked):
        flow.check_policy({"policy": policy}, configured)


@pytest.mark.parametrize("roles", [
    {"reviewer": "builder"}, {"planner": "reviewer"}, {"implementer": "unsafe/path"},
    {"model": "anything"}, {"endpoint": "https://example.invalid"}, {},
])
def test_invalid_overrides(roles):
    with pytest.raises(ValidationError):
        Plan.model_validate(dict(SPEC, tasks=[TASK, dict(TASK, id="other", roles=roles)]))


@pytest.mark.parametrize("case", ["alias", "role", "agent", "collision", "substring"])
def test_unauthorized_routes(configured, monkeypatch, case):
    if case == "alias":
        monkeypatch.setenv("KORA_AGENTS", json.dumps(AGENTS | {"specialist": ""}))
    elif case == "role":
        monkeypatch.setenv("FACTORY_ROLES", json.dumps(GRANTS | {"implementer": ["builder"]}))
    elif case == "agent":
        monkeypatch.setenv("KORA_AGENTS", json.dumps(AGENTS | {"specialist": "r"}))
    elif case == "collision":
        monkeypatch.setenv("KORA_AGENTS", json.dumps(AGENTS | {"auditor": "b"}))
        configured = Plan.model_validate(dict(SPEC, tasks=[TASK, dict(TASK, id="api", roles=SPECIAL)]))
    else:
        monkeypatch.setenv("FACTORY_ROLES", json.dumps(GRANTS | {"implementer": "builder-specialist"}))
    with pytest.raises(Blocked):
        flow.verify(configured)


def submit(client, spec):
    client.headers.update({"Authorization": "Bearer fixture", "Idempotency-Key": "roles"})
    path = client.post("/v1/factory/plans", json=spec).json()["status_url"]
    assert client.post(path + "/decisions", json={"action": "approve", "revision": 1}).is_success
    return path


@pytest.mark.parametrize("change", ["mapping", "grants", "work", "budget", "none"])
def test_recheck_at_remote_start(client, configured, monkeypatch, change):
    spec = dict(SPEC, tasks=[dict(TASK, roles=SPECIAL)])
    path = submit(client, spec)
    assert flow.tick()
    if change == "mapping":
        monkeypatch.setenv("KORA_AGENTS", json.dumps(AGENTS | {"specialist": "new"}))
    elif change == "grants":
        monkeypatch.setenv("FACTORY_ROLES", json.dumps(GRANTS | {"reviewer": ["reviewer"]}))
    elif change == "work":
        with connect() as db:
            db.execute("UPDATE work SET agent='planner',agent_type='p'")
    starts = []

    def serve(req):
        if req.method == "GET":
            assert req.url.path == "/api/v1/agent-types/p2"
            return httpx.Response(200, json={"id": "p2", "budget": {
                "per_run_limit_usd": 6 if change == "budget" else 2}})
        starts.append(json.loads(req.content)["agent_type_id"])
        return httpx.Response(201, json={"id": "run"})

    runtime = kora.Kora("https://test.invalid", "fixture", httpx.MockTransport(serve))
    with runtime.http:
        assert kora.advance(runtime)
    report = client.get(path).json()
    assert starts == (["p2"] if change == "none" else [])
    assert report["reserved_cost_cents"] == (200 if change == "none" else 0)
    if change != "none":
        with connect() as db:
            assert db.execute("SELECT hold FROM work").fetchone()["hold"]


def test_two_tasks_repair_and_review_use_approved_identities(client, configured, monkeypatch):
    spec = dict(SPEC, tasks=[TASK, dict(TASK, id="api", needs=["schema"], roles=SPECIAL)],
                max_cost_cents=800)
    path = submit(client, spec)
    heads = {"main": "base"}
    published = {}
    starts = []

    class Repo:
        def __init__(self, *args):
            pass

        def head(self, branch):
            return heads[branch]

        def contains(self, head, ancestor):
            return ancestor in {"schema-1", "api-1"}

        def draft(self, branch, base, head):
            assert heads[branch] == head
            return published[branch]

        def checks(self, branch, head, ev):
            return "passed"

    monkeypatch.setattr(flow, "Forge", Repo)
    monkeypatch.setattr(flow, "writer_stopped", lambda *args: True)

    def serve(req):
        if req.method == "GET":
            return httpx.Response(200, json={"id": req.url.path.split("/")[-1],
                                            "budget": {"per_run_limit_usd": 1}})
        agent = json.loads(req.content)["agent_type_id"]
        starts.append(agent)
        return httpx.Response(201, json={"id": f"run-{len(starts)}"})

    runtime = kora.Kora("https://test.invalid", "fixture", httpx.MockTransport(serve))
    with runtime.http:
        for _ in range(20):
            with connect() as db:
                db.execute("UPDATE plans SET wake_at=now()")
            if not flow.tick():
                break
            if not kora.advance(runtime):
                continue
            with connect() as db:
                task = db.execute("SELECT * FROM tasks WHERE work_id IS NOT NULL").fetchone()
                if task["phase"] == "implementing":
                    branch = task["evidence"]["branch"]
                    published.setdefault(branch, {"number": len(published) + 1,
                                                  "url": "https://test.invalid/" + branch})
                    heads[branch] = f"{task['name']}-{task['repairs'] + 1}"
                reply = "fix this" if starts[-1] == "r2" and not task["repairs"] else "APPROVE"
                db.execute("UPDATE turns SET reply=%s WHERE work_id=%s", (reply, task["work_id"]))
    report = client.get(path).json()
    assert starts == ["p", "b", "r", "p2", "b2", "r2", "b2", "r2"]
    assert report["phase"] == "complete" and report["reserved_cost_cents"] == 800
    assert {t["name"]: t["evidence"]["review"]["agent"] for t in report["tasks"]} == {
        "schema": "reviewer", "api": "auditor"}
    assert next(t for t in report["tasks"] if t["name"] == "api")["repairs"] == 1


def test_only_overridden_builder_requests_capacity(client, configured, monkeypatch):
    profile = {"profile": "build", "revision": "r2", "max_wait_seconds": 90}
    monkeypatch.setenv("CAPACITY_PROFILES", json.dumps({"specialist": profile}))
    monkeypatch.setenv("CAPACITY_URL", "https://lease.invalid")
    monkeypatch.setenv("CAPACITY_TOKEN", "fixture")
    spec = dict(SPEC, tasks=[dict(TASK, roles={"implementer": "specialist"})])
    path = submit(client, spec)
    assert flow.tick()
    with connect() as db:
        db.execute("UPDATE turns SET reply='plan'")
        db.execute("UPDATE plans SET wake_at=now()")

    class Repo:
        def head(self, branch):
            return "a" * 40

    monkeypatch.setattr(flow, "Forge", lambda *args: Repo())
    assert flow.tick()
    requests = []

    def serve(req):
        requests.append(req.method)
        if req.method == "GET":
            assert req.url.path == "/api/v1/agent-types/b2"
            return httpx.Response(200, json={"id": "b2", "budget": {"per_run_limit_usd": 1}})
        assert req.url.host == "lease.invalid"
        assert json.loads(req.content) == {"profile": "build", "revision": "r2", "ttl_seconds": 180}
        return httpx.Response(202, json={"profile": "build", "revision": "r2", "state": "warming",
                                         "expires_at": "2099-01-01T00:00:00Z"})

    transport = httpx.MockTransport(serve)
    runtime = kora.Kora("https://test.invalid", "fixture", transport)
    with runtime.http:
        assert kora.advance(runtime)
        assert readiness.reconcile(transport)
    assert requests == ["GET", "PUT"]
    report = client.get(path).json()
    assert report["capacity"][0]["agent"] == "specialist"
    assert report["capacity"][0]["state"] == "warming"
