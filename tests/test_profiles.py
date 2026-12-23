import json

import httpx
import pytest

from agent_factory import flow, slack
from agent_factory.capacity import request
from agent_factory.forge import Blocked
from agent_factory.plan import Plan


PROFILE = {"profile": "build-v1", "revision": "r1", "max_wait_seconds": 600}
SPEC = {"runtime": "kora", "tasks": [{"id": "edit", "project": "app", "request": "edit"}]}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("KORA_AGENTS", '{"planner":"p","builder":"b","reviewer":"r"}')
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"]
    }))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        "app": {"provider": "gitlab", "path": "example/app", "id": 17, "checks": ["unit"]}
    }))
    monkeypatch.setenv("CAPACITY_PROFILES", json.dumps({"builder": PROFILE}))
    return Plan.model_validate(SPEC)


def test_selected_profiles_frozen(configured, monkeypatch):
    policy = flow.policy(configured)
    assert policy["capacity"] == {"builder": PROFILE}
    assert "build-v1" in slack.summary("plan", configured, policy)
    assert flow.policy(Plan.model_validate(dict(SPEC, runtime="simulated"))) == {}
    monkeypatch.setenv("CAPACITY_PROFILES", "{}")
    with pytest.raises(Blocked):
        flow.check_policy({"policy": policy}, configured)
    assert "capacity" not in flow.policy(configured)


@pytest.mark.parametrize("bad", [{"url": "https://example.invalid"}, {"profile": "x/y"},
                                  {"max_wait_seconds": True}, {"revision": "bad token"}])
def test_invalid_operator_config(configured, monkeypatch, bad):
    monkeypatch.setenv("CAPACITY_PROFILES", json.dumps({"builder": PROFILE | bad}))
    with pytest.raises(Blocked):
        flow.policy(configured)


def test_no_prompt_or_identity_in_request(monkeypatch):
    from uuid import uuid4
    lease = uuid4()
    monkeypatch.setenv("CAPACITY_URL", "https://test.invalid")
    monkeypatch.setenv("CAPACITY_TOKEN", "fixture")
    calls = []

    def handle(req):
        calls.append(req.method)
        assert req.url.path == f"/v1/leases/{lease}"
        assert req.headers["Authorization"] == "Bearer fixture"
        if req.method == "DELETE":
            return httpx.Response(404)
        if req.method == "PUT":
            assert json.loads(req.content) == {
                "profile": "build-v1", "revision": "r1", "ttl_seconds": 180}
        else:
            assert not req.content
        return httpx.Response(200, json={
            "profile": "build-v1", "revision": "r1", "state": "warming",
            "expires_at": "2030-01-01T00:00:00Z", "retry_after_seconds": 3,
        })

    for method in ["PUT", "GET", "DELETE"]:
        response = request(method, lease, PROFILE, httpx.MockTransport(handle))
        if method != "DELETE":
            assert response.state == "warming"
    assert calls == ["PUT", "GET", "DELETE"]


def test_unknown_profile_alias_blocks(configured, monkeypatch):
    monkeypatch.setenv("CAPACITY_PROFILES", json.dumps({"biulder": PROFILE}))
    with pytest.raises(Blocked, match="unknown capacity alias"):
        flow.policy(configured)


@pytest.mark.parametrize("bad", ["http://example.invalid", "https://user:pass@example.invalid",
                                 "https://example.invalid/path", "https://example.invalid?x=1"])
def test_worker_requires_https_origin(monkeypatch, bad):
    from uuid import uuid4
    monkeypatch.setenv("CAPACITY_URL", bad)
    monkeypatch.setenv("CAPACITY_TOKEN", "fixture")
    with pytest.raises(Blocked):
        request("PUT", uuid4(), PROFILE, httpx.MockTransport(lambda req: pytest.fail("sent")))


@pytest.mark.parametrize("code", [200, 302, 401, 409])
def test_never_follow_redirects_or_echo_errors(monkeypatch, code):
    from uuid import uuid4
    monkeypatch.setenv("CAPACITY_URL", "https://capacity.invalid")
    monkeypatch.setenv("CAPACITY_TOKEN", "fixture")

    def handle(req):
        assert req.url.host == "capacity.invalid"
        return httpx.Response(code, text="sensitive", headers={"Location": "https://other.invalid"})

    with pytest.raises(Blocked) as exc:
        request("GET", uuid4(), PROFILE, httpx.MockTransport(handle))
    assert "sensitive" not in str(exc.value)


def test_worker_reconciles_even_when_other_steps_are_idle(monkeypatch):
    from agent_factory import worker

    calls = []
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setattr(worker, "tick", lambda: False)
    monkeypatch.setattr(worker, "process_one", lambda: False)
    monkeypatch.setattr(worker, "advance", lambda client: False)
    monkeypatch.setattr(worker.readiness, "reconcile", lambda: calls.append("lease") or True)
    assert not worker.run_once(None)
    assert worker.run_once(object())
    assert calls == ["lease"]
