"""Shutdown confirmation and delivery of dependent, unmerged changes."""

import json

import httpx
import pytest

from agent_factory import flow, kora
from agent_factory.db import connect
from agent_factory.forge import Forge, Project


@pytest.mark.parametrize("host", ["github", "gitlab"])
def test_ancestry_uses_exact_shas(host, monkeypatch):
    monkeypatch.setenv("FORGE_TOKEN_APP", "fixture")
    project = Project(provider=host, path="test/app", id=12, checks=["unit"])
    base, head = "a" * 40, "b" * 40

    def serve(req):
        if "/compare/" in req.url.path:
            included = req.url.path.endswith(f"/compare/{base}...{head}")
            data = {"status": "ahead" if included else "diverged"}
        elif req.url.path.endswith("/merge_base"):
            assert req.url.params.get_list("refs[]")[1] == head
            data = {"id": base}
        else:
            data = {"id": 12, "full_name": project.path, "path_with_namespace": project.path}
        return httpx.Response(200, json=data)

    forge = Forge("app", project, httpx.MockTransport(serve))
    assert forge.contains(head, base)
    assert not forge.contains(head, "c" * 40)


@pytest.mark.parametrize("outcome", ["success", "moved", "omitted", "external", "lost", "wrong_writer"])
def test_idle_writer_and_unmerged_dependency(client, monkeypatch, outcome):
    monkeypatch.setenv("FACTORY_TOKEN", "fixture")
    monkeypatch.setenv("KORA_URL", "https://test.invalid")
    monkeypatch.setenv("KORA_TOKEN", "test")
    monkeypatch.setenv("KORA_AGENTS", '{"planner":"p","builder":"w","reviewer":"r"}')
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"],
    }))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        "app": {"provider": "github", "id": 12, "path": "demo/app", "checks": ["unit"]},
    }))
    client.headers.update({"Authorization": "Bearer fixture", "Idempotency-Key": "stack"})
    spec = {"runtime": "kora", "tasks": [
        {"id": "schema", "project": "app", "request": "Add a migration"},
        {"id": "api", "project": "app", "request": "Use the schema", "needs": ["schema"]},
    ]}
    path = client.post("/v1/factory/plans", json=spec).json()["status_url"]
    assert client.post(path + "/decisions", json={"action": "approve", "revision": 1}).is_success
    calls, drafts, prompts = [], [], []
    branches = {"main": "base"}
    published = {}

    def handler(request):
        assert request.url.path.startswith("/api/v1/runs/")
        run = request.url.path.split("/")[-1]
        calls.append((run, request.method))
        if request.method == "DELETE":
            if outcome == "lost":
                raise httpx.ReadTimeout("lost response")
            return httpx.Response(204)
        count = calls.count((run, "GET"))
        # The first poll after acknowledgement still sees idle.
        state = "terminated" if outcome == "external" or count >= 3 else "idle"
        agent = "r" if outcome == "wrong_writer" else "w"
        return httpx.Response(200, json={"state": state, "agent_type_id": agent, "id": run})

    original = kora.Kora
    monkeypatch.setattr(kora, "Kora", lambda url, token: original(
        url, token, transport=httpx.MockTransport(handler)))

    class Repo:
        def __init__(self, alias, config):
            self.base = config.base

        def head(self, branch):
            return branches[branch]

        def draft(self, branch, base, head):
            assert calls[-1][1] == "GET"
            assert calls.count((calls[-1][0], "GET")) >= 3
            assert published[branch] == head and branches[self.base] == base
            if (branch, self.base) not in drafts:
                drafts.append((branch, self.base))
            return {"url": "https://test.invalid/" + branch, "number": len(published)}

        def checks(self, branch, head, ev):
            return "passed"

        def contains(self, head, ancestor):
            assert (head, ancestor) == ("api-sha", "schema-sha")
            return outcome != "omitted"

    monkeypatch.setattr(flow, "Forge", Repo)
    for _ in range(20):
        with connect() as db:
            db.execute("UPDATE plans SET wake_at=now()")
        flow.tick()
        with connect() as db:
            todo = db.execute("SELECT w.id,w.agent,t.content FROM work w JOIN turns t "
                              "ON w.id=t.work_id WHERE reply IS NULL").fetchall()
            for job in todo:
                prompt = job["content"]
                prompts.append(prompt)
                task = "api" if "Use the schema" in prompt else "schema"
                if job["agent"] == "builder":
                    branch = prompt.split("Source ")[1].split(",")[0]
                    branches[branch] = published[branch] = task + "-sha"
                db.execute("UPDATE work SET remote_id=%s WHERE id=%s", (task, job["id"]))
                db.execute("UPDATE turns SET reply='APPROVE' WHERE work_id=%s", (job["id"],))
        if outcome == "moved" and len(prompts) == 4:
            branches[drafts[0][0]] = "new-sha"
    result = client.get(path).json()
    assert result["phase"] == ("complete" if outcome == "success" else "blocked")
    if outcome in ("external", "wrong_writer"):
        assert not drafts and calls == [("schema", "GET")]
    elif outcome == "lost":
        assert not drafts and calls.count(("schema", "DELETE")) == 1
    else:
        parent = drafts[0][0]
        assert calls.count(("schema", "DELETE")) == 1
        assert parent in prompts[3] and "schema-sha" in prompts[3]
        if outcome == "success":
            assert drafts[1][1] == parent
            assert "Start at schema-sha." in prompts[4]
            assert f"target {parent}, target commit schema-sha" in prompts[4]
            assert "schema-sha..api-sha" in prompts[5]
            assert calls.count(("api", "DELETE")) == 1
        else:
            assert len(drafts) == 1
