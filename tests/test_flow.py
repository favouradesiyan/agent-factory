import httpx
import pytest

from agent_factory import flow, worker
from agent_factory.db import connect
from agent_factory.forge import Blocked, Forge, Project

ROOT = "/v1/factory/plans"
PLAN = {"tasks": [
    {"id": "api", "project": "demo", "request": "Serve health checks"},
    {"id": "chart", "project": "ops", "request": "Add probes", "needs": ["api"]},
]}


def submit(client, spec):
    def send():
        return client.post(ROOT, json=spec, headers={"Idempotency-Key": "plan-1"})
    result = send()
    assert result.status_code == 202 and send().json() == result.json()
    return result.json()["status_url"]


def decide(client, path, revision, action):
    return client.post(path + "/decisions", json={"action": action, "revision": revision})


def tick():
    with connect() as db:
        db.execute("UPDATE plans SET wake_at=now()")
    flow.tick()
    worker.process_one()


def test_multitask_delivery(client):
    path = submit(client, PLAN)
    tick()
    assert client.get(path).json()["runs"] == 0
    assert decide(client, path, 1, "approve").status_code == 200
    assert decide(client, path, 1, "pause").status_code == 409
    assert decide(client, path, 2, "pause").status_code == 200
    tick()
    assert client.get(path).json()["runs"] == 0
    assert decide(client, path, 3, "resume").status_code == 200
    for _ in range(14):
        tick()
    report = client.get(path).json()
    assert report["phase"] == "complete" and report["runs"] == 6
    assert [e["task"] for e in report["history"] if e["action"] == "dispatch"] == [
        "api", "api", "api", "chart", "chart", "chart"
    ]
    for task in report["tasks"]:
        ev = task["evidence"]
        assert ev["review"]["head"] == ev["head"] and ev["checks"] == "passed"
    with connect() as db:
        assert not db.execute("SELECT * FROM writers").fetchall()


def test_budget_and_cancel(client):
    path = submit(client, {**PLAN, "max_runs": 1})
    decide(client, path, 1, "approve")
    tick()
    tick()
    assert client.get(path).json()["phase"] == "blocked"
    assert decide(client, path, 3, "cancel").json()["phase"] == "cancelled"
    assert not worker.process_one()


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("outcome", ["ok", "lost", "unknown", "expired", "wrong_target"])
def test_forge_reconciles_draft_and_checks(monkeypatch, provider, outcome):
    monkeypatch.setenv("FORGE_TOKEN_DEMO", "fixture")
    gh = provider == "github"
    path = "group/repo" if gh else "group/nested/repo"
    config = Project(provider=provider, id=17, path=path, checks=["test"])
    drafts, writes = [], []
    target_id = 33 if outcome == "wrong_target" else 17
    sha = "a" * 40
    branch = "factory/feature"
    current = [sha]
    identity = [17]

    def handler(req):
        route = req.url.path
        if "/branches/" in route:
            data = {"commit": {"sha": current[0], "id": current[0]}}
        elif route.endswith(("/pulls", "/merge_requests")):
            if req.method == "POST":
                writes.append(req)
                if outcome == "expired":
                    return httpx.Response(401)
                if outcome == "unknown":
                    raise httpx.ReadTimeout("no response")
                data = {"draft": True, "head": {"repo": {"id": 17}, "ref": branch, "sha": sha},
                        "base": {"ref": "main", "repo": {"id": target_id}}, "source_branch": branch, "target_branch": "main",
                        "source_project_id": 17, "target_project_id": target_id, "sha": sha,
                        "web_url": "draft", "html_url": "draft"}
                drafts.append(data)
                if outcome == "lost":
                    raise httpx.ReadTimeout("accepted before timeout")
            else:
                data = drafts
        elif route.endswith("/check-runs"):
            data = {"total_count": 1, "check_runs": [{"id": 3, "status": "completed",
                     "name": "test", "head_sha": sha, "conclusion": "success"}]}
        elif route.endswith("/pipelines"):
            data = [{"sha": sha, "id": 7, "ref": branch, "status": "success"}]
        elif route.endswith("/jobs"):
            data = [{"name": "test", "status": "success", "commit": {"id": sha}}]
        else:
            data = {"id": identity[0], "full_name": path, "path_with_namespace": path}
        return httpx.Response(200, json=data)

    transport = httpx.MockTransport(handler)
    client = Forge("demo", config, transport)
    if outcome in ("unknown", "expired", "wrong_target"):
        with pytest.raises(httpx.HTTPStatusError if outcome == "expired" else Blocked):
            client.draft(branch, "change", sha)
        assert len(writes) == 1
        return
    assert client.draft(branch, "change", sha) == client.draft(branch, "change", sha) == "draft"
    assert len(drafts) == len(writes) == 1
    assert client.checks(branch, sha) == "passed"
    current[0] = "b" * 40
    with pytest.raises(Blocked):
        client.checks(branch, sha)
    identity[0] = 18
    with pytest.raises(Blocked):
        Forge("demo", config, transport)
