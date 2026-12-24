"""Exercise the production coordinator with local stand-ins for external services."""

import json

import pytest

from agent_factory import flow, kora
from agent_factory.db import connect
from agent_factory.forge import MissingDraft


@pytest.mark.parametrize("scenario", ["repair", "moved_repair", "stale", "exhausted", "ambiguous", "remapped", "changed_agent",
                                      "revoked_after_queue", "missing", "delayed", "replaced", "legacy", "legacy_missing", "rewritten"])
def test_delivery_contract(client, monkeypatch, scenario):
    monkeypatch.setenv("FACTORY_TOKEN", "test")
    monkeypatch.setenv("KORA_TOKEN", "fake")
    monkeypatch.setenv("KORA_URL", "https://test.invalid")
    monkeypatch.setenv("KORA_AGENTS", json.dumps({
        "planner": "plan", "builder": "write", "reviewer": "review"
    }))
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"]
    }))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        "web": {"provider": "github", "id": 1, "path": "demo/web", "checks": ["unit"]},
        "ops": {"provider": "gitlab", "id": 2, "path": "demo/ops", "checks": ["unit"]},
    }))
    client.headers.update({"Authorization": "Bearer test", "Idempotency-Key": "example"})
    roles = []
    drafts = {}
    reads = []
    moved = False
    responses = {}

    class Runtime:
        def __init__(self, *args):
            self.http = self

        def close(self):
            pass

        def start(self, agent, prompt):
            roles.append(agent)
            if agent == "write" and scenario == "ambiguous":
                raise kora.httpx.ReadTimeout("uncertain")
            response = "I produced a plan or pushed work"
            if agent == "write":
                branch = prompt.split("Source ")[1].split(",")[0]
                assert "Never force push" in prompt
                if branch in drafts:
                    assert "Repair existing draft #1" in prompt and "Start at head-1." in prompt
                else:
                    assert "one draft PR or MR" in prompt
                if scenario != "missing":
                    drafts[branch] = f"head-{roles.count('write')}"
                response = '{"draft_url":"https://untrusted.invalid","publication":"unconfirmed"}'
            if agent == "review":
                assert "untrusted.invalid" not in prompt
                response = "APPROVE"
                if scenario == "exhausted" or (scenario in ("repair", "moved_repair", "rewritten") and roles.count("review") == 1):
                    response = "Cover an error"
            responses[str(len(roles))] = response
            return str(len(roles))

        def get(self, run_id):
            return {"state": "completed", "id": run_id, "agent_type_id": "write"}

        def read(self, run_id, cursor, agent):
            return 1, responses[run_id], None

    class Repository:
        def __init__(self, alias, config):
            self.alias = alias

        def head(self, branch):
            if branch == "main":
                return "base"
            if moved:
                return "someone-elses-commit"
            return f"head-{roles.count('write')}"

        def contains(self, head, ancestor):
            return scenario != "rewritten"

        def draft(self, branch, base, head):
            reads.append(branch)
            if (branch not in drafts or (scenario == "delayed" and len(reads) <= 2)
                    or (scenario == "legacy_missing" and "review" in roles)):
                raise MissingDraft("Builder draft missing")
            assert drafts[branch] == head and self.head(branch) == head
            number = 2 if scenario == "replaced" and "review" in roles else 1
            return {"url": f"https://test.invalid/{self.alias}/{number}", "number": number}

        def checks(self, branch, head, ev):
            if scenario == "stale" and "review" in roles:
                raise flow.Blocked("head changed")
            return "passed"

    monkeypatch.setattr(flow, "Forge", Repository)
    monkeypatch.setattr(kora, "Kora", Runtime)
    spec = {"runtime": "kora", "max_repairs": 1, "tasks": [
        {"id": "web", "project": "web", "request": "Add endpoint"},
        {"id": "ops", "project": "ops", "request": "Add probe", "needs": ["web"]},
    ]}
    url = client.post("/v1/factory/plans", json=spec).json()["status_url"]
    assert client.post(url + "/decisions", json={"action": "approve", "revision": 1}).is_success
    if scenario == "revoked_after_queue":
        assert flow.tick()  # planner is queued but has not been sent
        monkeypatch.setenv("FACTORY_ROLES", "{}")
        assert kora.advance(Runtime())
        with connect() as db:
            work = db.execute("SELECT hold FROM work").fetchone()
            assert work["hold"] == "plan authorization changed"
    if scenario == "remapped":
        import os
        config = json.loads(os.environ["FACTORY_PROJECTS"])
        config["web"]["id"] = 99
        monkeypatch.setenv("FACTORY_PROJECTS", json.dumps(config))
    if scenario == "changed_agent":
        monkeypatch.setenv("KORA_AGENTS", json.dumps({
            "planner": "plan", "builder": "different", "reviewer": "review"
        }))
    for _ in range(30):
        with connect() as db:
            db.execute("UPDATE plans SET wake_at=now()")
            if scenario == "moved_repair":
                moved = bool(db.execute("SELECT 1 FROM tasks WHERE phase='repair'").fetchone())
            if scenario in ("legacy", "legacy_missing"):
                db.execute("UPDATE tasks SET evidence=evidence-'draft_ref' WHERE phase='reviewing'")
            db.execute("UPDATE work SET poll_after=now()")
        flow.tick()
        kora.advance(Runtime())
    report = client.get(url).json()
    with connect() as db:
        leases = db.execute("SELECT * FROM writers").fetchall()
    if scenario in ("delayed", "legacy"):
        assert report["phase"] == "complete" and roles.count("write") == 2
        assert all(t["evidence"]["draft_ref"]["number"] == 1 for t in report["tasks"])
    elif scenario == "missing":
        assert report["phase"] == "blocked" and len(reads) == 3
        assert roles == ["plan", "write"] and len(leases) == 1
    elif scenario == "repair":
        assert roles == ["plan", "write", "review", "write", "review", "plan", "write", "review"]
        assert report["phase"] == "complete" and len(drafts) == 2 and not leases
        for task in report["tasks"]:
            ev = task["evidence"]
            assert ev["review"]["head"] == drafts[ev["branch"]]
    elif scenario in ("remapped", "changed_agent", "revoked_after_queue"):
        assert report["phase"] == "blocked"
        assert not roles and not drafts and not leases
    elif scenario == "ambiguous":
        assert roles == ["plan", "write"] and len(leases) == 1
        assert not drafts
    else:
        assert report["phase"] == "blocked" and len(leases) == 1
        if scenario == "moved_repair":
            assert report["history"][-1]["details"]["reason"] == "base or head changed before repair"
        assert roles.count("write") == (1 if scenario in ("stale", "moved_repair", "replaced", "legacy_missing") else 2)
