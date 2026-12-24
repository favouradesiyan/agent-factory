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
def test_missing_draft_never_writes(monkeypatch, provider):
    monkeypatch.setenv("FORGE_TOKEN_APP", "fixture")
    project = Project(provider=provider, id=1, path="demo/app", checks=["test"])
    head, base = "a" * 40, "b" * 40

    def serve(req):
        assert req.method == "GET", "worker tried to publish a draft"
        if "/branches/" in req.url.path:
            sha = base if req.url.path.endswith("/main") else head
            return httpx.Response(200, json={"commit": {"sha": sha, "id": sha}})
        if req.url.path.endswith(("/pulls", "/merge_requests")):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"id": 1, "full_name": "demo/app",
                                         "path_with_namespace": "demo/app"})

    repo = Forge("app", project, httpx.MockTransport(serve))
    with pytest.raises(Blocked, match="missing"):
        repo.draft("factory/task", base, head)


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("case", [
    "valid", "fork", "target_id", "wrong_branch", "wrong_target", "closed", "ready",
    "duplicate", "stale", "moved_base", "wrong_url", "denied", "no_ancestry", "bad_number",
])
def test_verify_builder_draft(monkeypatch, provider, case):
    monkeypatch.setenv("FORGE_TOKEN_APP", "fixture")
    gh = provider == "github"
    path = "demo/app" if gh else "demo/sub/app"
    project = Project(provider=provider, id=17, path=path, base="develop", checks=["unit"])
    branch, head, base = "factory/feature", "a" * 40, "b" * 40
    source_id = 13 if case == "fork" else 17
    target_id = 99 if case == "target_id" else 17
    source = "unexpected" if case == "wrong_branch" else branch
    target = "main" if case == "wrong_target" else project.base
    sha = base if case == "stale" else head
    number = True if case == "bad_number" else 31
    url = (f"https://github.com/{path}/pull/31" if gh
           else f"https://gitlab.com/{path}/-/merge_requests/31")
    item = {"draft": case != "ready", "state": "open" if gh else "opened"}
    if case == "closed":
        item["state"] = "closed"
    link = "https://untrusted.invalid" if case == "wrong_url" else url
    if gh:
        item.update(number=number, html_url=link,
                    head={"repo": {"id": source_id}, "ref": source, "sha": sha},
                    base={"repo": {"id": target_id}, "ref": target, "sha": base})
    else:
        item.update(iid=number, web_url=link, source_project_id=source_id,
                    target_project_id=target_id, source_branch=source, target_branch=target, sha=sha)

    def serve(req):
        assert req.method == "GET"
        assert req.url.host == ("api.github.com" if gh else "gitlab.com")
        route = req.url.path
        if "/branches/" in route:
            value = base if route.endswith("/develop") and case != "moved_base" else head
            data = {"commit": {"sha": value, "id": value}}
        elif route.endswith(("/pulls", "/merge_requests")):
            if case == "denied":
                return httpx.Response(403)
            assert req.url.params["base" if gh else "target_branch"] == "develop"
            data = [item, item] if case == "duplicate" else [item]
        elif "/compare/" in route or route.endswith("/merge_base"):
            data = ({"status": "diverged", "id": head} if case == "no_ancestry"
                    else {"status": "ahead", "id": base})
        else:
            data = {"id": 17, "full_name": path, "path_with_namespace": path}
        return httpx.Response(200, json=data)

    repo = Forge("app", project, httpx.MockTransport(serve))
    if case == "valid":
        ev = {"branch": branch, "base": base, "head": head, "draft": url}
        flow.confirm_draft(repo, ev)
        flow.confirm_draft(repo, ev)
        assert ev["draft_ref"] == {"provider": provider, "project_id": 17, "number": 31, "url": url}
        ev["draft"] = url + "0"
        with pytest.raises(Blocked, match="changed"):
            flow.confirm_draft(repo, ev)
    else:
        with pytest.raises(httpx.HTTPStatusError if case == "denied" else Blocked):
            repo.draft(branch, base, head)
