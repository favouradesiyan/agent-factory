"""Bound new Kora runs by the approved plan's remaining budget."""

import json

import httpx
import pytest

from agent_factory import flow, slack
from agent_factory.db import connect
from agent_factory.kora import Kora, advance
from agent_factory.plan import Plan


@pytest.mark.parametrize("limit,expected", [(1, 100), (0.07, 7), (0.071, 8), (0.0001, 1)])
def test_policy_grant_rounded_up(limit, expected):
    def policy(req):
        assert req.url.path == "/prefix/api/v1/agent-types/planner-id"
        return httpx.Response(200, json={"id": "planner-id", "budget": {"per_run_limit_usd": limit}})
    client = Kora("https://test.invalid/prefix", "fixture", httpx.MockTransport(policy))
    assert client.run_limit_cents("planner-id") == expected


@pytest.mark.parametrize("case", ["exact", "short", "unknown", "zero", "mismatch", "timeout"])
def test_plan_spend_reservation(client, monkeypatch, case):
    monkeypatch.setenv("FACTORY_TOKEN", "fixture")
    monkeypatch.setenv("KORA_AGENTS", '{"planner":"p","builder":"w","reviewer":"r"}')
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"]
    }))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        "app": {"provider": "github", "id": 1, "path": "demo/app", "checks": ["unit"]}
    }))
    client.headers.update({"Authorization": "Bearer fixture", "Idempotency-Key": "budget"})
    spec = {"runtime": "kora", "parallelism": 2, "max_cost_cents": 199 if case == "short" else 200,
            "tasks": [{"id": name, "project": "app", "request": "test"} for name in ("a", "b")]}
    plan = Plan.model_validate(spec)
    assert f"USD {plan.max_cost_cents / 100:.2f}" in slack.summary("example", plan)
    path = client.post("/v1/factory/plans", json=spec).json()["status_url"]
    assert client.post(path + "/decisions", json={"action": "approve", "revision": 1}).is_success
    for _ in range(2):
        with connect() as db:
            db.execute("UPDATE plans SET wake_at=now()")
        assert flow.tick()

    calls = []

    def remote(req):
        if req.method == "GET":
            assert req.url.path == "/api/v1/agent-types/p"
            if case == "unknown":
                return httpx.Response(200, json={"id": "p"})
            return httpx.Response(200, json={
                "id": "wrong" if case == "mismatch" else "p",
                "budget": {"per_run_limit_usd": 0 if case == "zero" else 1},
            })
        calls.append(req)
        if case == "timeout":
            raise httpx.ReadTimeout("outcome unknown")
        return httpx.Response(201, json={"id": f"run-{len(calls)}"})

    for _ in range(2):
        runtime = Kora("https://test.invalid", "fixture", httpx.MockTransport(remote))
        assert advance(runtime)
        runtime.http.close()
    result = client.get(path).json()
    count = {"exact": 2, "short": 1, "timeout": 2}.get(case, 0)
    assert len(calls) == count
    assert result["reserved_cost_cents"] == count * 100
    reservations = [e for e in result["history"] if e["action"] == "cost_reserved"]
    assert len({r["details"]["work_id"] for r in reservations}) == count
    with connect() as db:
        holds = [r["hold"] for r in db.execute("SELECT hold FROM work WHERE hold IS NOT NULL")]
    if case == "short":
        assert holds == ["plan cost limit reached"]
    elif case == "timeout":
        assert holds == ["reconcile dispatch"] * 2
    elif case == "exact":
        assert not holds
    else:
        assert holds == ["Kora per-run budget unavailable"] * 2
