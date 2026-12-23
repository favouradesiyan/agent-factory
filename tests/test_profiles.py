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
