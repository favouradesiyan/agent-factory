"""Start with the original schema and actual queued work, not a fresh installation."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from agent_factory import flow, kora
from agent_factory.api import ROOT, app
from agent_factory.db import connect, migrate
from agent_factory.plan import Plan


def old_schema():
    with connect() as db:
        for script in sorted(Path("agent_factory").glob("00[1-4]_*.sql")):
            db.execute(script.read_text())


def conversation(db, key, hold=None, reply=None, age=1):
    wid = uuid4()
    db.execute("""
        INSERT INTO work(id,create_key,run_id,agent,remote_id,cursor_seq,hold)
        VALUES (%s,%s,%s,'reader',%s,7,%s)
    """, (wid, key, uuid4(), key, hold))
    db.execute("""
        INSERT INTO turns(work_id,position,content,reply,sent_at)
        VALUES (%s,1,'hello',%s,now()-make_interval(mins => %s))
    """, (wid, reply, age))
    return wid


def test_upgrade_poll_and_continue(database, monkeypatch):
    old_schema()
    with connect() as db:
        pending = conversation(db, "pending", hold="run deadline exceeded")
        done = conversation(db, "done", reply="previous answer")
        conversation(db, "lost", hold="reconcile dispatch")
        conversation(db, "late", hold="run deadline exceeded", age=45)
    monkeypatch.setenv("KORA_AGENTS", '{"reader":"original"}')
    monkeypatch.setenv("FACTORY_TOKEN", "fixture")
    monkeypatch.delenv("LEGACY_KORA_AGENTS", raising=False)
    with pytest.raises(RuntimeError, match="LEGACY_KORA_AGENTS"):
        migrate()
    with connect() as db:
        assert db.execute("SELECT count(*) AS n FROM work").fetchone()["n"] == 4
        assert not db.execute("SELECT 1 FROM information_schema.columns "
                              "WHERE table_schema=current_schema() AND table_name='work' "
                              "AND column_name='agent_type'").fetchone()
    monkeypatch.setenv("LEGACY_KORA_AGENTS", '{"reader":"original"}')
    migrate()
    monkeypatch.setenv("LEGACY_KORA_AGENTS", '{"reader":"different"}')
    migrate()
    with connect() as db:
        rows = db.execute("SELECT remote_id,agent_type,hold FROM work").fetchall()
        assert all(row["agent_type"] == "original" for row in rows)
        assert {r["remote_id"]: r["hold"] for r in rows} == {
            "pending": None, "done": None, "lost": "reconcile dispatch",
            "late": "run deadline exceeded",
        }

    class Runtime:
        def read(self, run, cursor, agent):
            assert (run, cursor) == ("pending", 7)
            return 8, "recovered", None

        def get(self, run):
            assert run == "done"
            return {"state": "idle", "id": run, "agent_type_id": "original"}

        def send(self, run, prompt):
            assert run == "done" and prompt.endswith("continue")

    runtime = Runtime()
    assert kora.advance(runtime)
    with TestClient(app) as client:
        client.headers.update({"Authorization": "Bearer fixture", "Idempotency-Key": "reply"})
        assert client.get(f"{ROOT}/{pending}").json()["turns"][0]["reply"] == "recovered"
        assert client.post(f"{ROOT}/{done}/messages", json={"content": "continue"}).status_code == 202
        assert kora.advance(runtime)
        status = client.get(f"{ROOT}/{done}").json()
        assert status["remote_id"] == "done" and not status["hold"]
        assert status["turns"][0]["remote_run_id"] == "done"
        assert status["turns"][0]["reply_seq"] == 7
    with connect() as db:
        assert db.execute("SELECT sent_at FROM turns WHERE work_id=%s AND position=2",
                          (done,)).fetchone()["sent_at"]


def test_upgrade_does_not_adopt_new_agent(database, monkeypatch):
    old_schema()
    with connect() as db:
        wid = conversation(db, "remapped")
    monkeypatch.setenv("LEGACY_KORA_AGENTS", '{"reader":"original"}')
    monkeypatch.setenv("KORA_AGENTS", '{"reader":"replacement"}')
    migrate()
    assert kora.advance(None)  # no remote call can be made
    with connect() as db:
        row = db.execute("SELECT agent_type,hold FROM work WHERE id=%s", (wid,)).fetchone()
        assert row == {"agent_type": "original", "hold": "agent no longer allowed"}


def test_old_plan_has_frozen_targets(database, monkeypatch):
    old_schema()
    pid = uuid4()
    spec = {"runtime": "kora", "tasks": [{"id": "one", "project": "app", "request": "test"}]}
    with connect() as db:
        db.execute("INSERT INTO plans(id,spec,request_key) VALUES (%s,%s,'old')", (pid, Jsonb(spec)))
    roles = {"planner": "p", "builder": "b", "reviewer": "r"}
    project = {"provider": "gitlab", "id": 1, "path": "demo/app", "checks": ["unit"]}
    monkeypatch.setenv("LEGACY_KORA_AGENTS", json.dumps(roles))
    monkeypatch.delenv("LEGACY_FACTORY_PROJECTS", raising=False)
    with pytest.raises(RuntimeError, match="LEGACY_FACTORY_PROJECTS"):
        migrate()
    monkeypatch.setenv("LEGACY_FACTORY_PROJECTS", json.dumps({"app": project}))
    migrate()
    monkeypatch.setenv("KORA_AGENTS", json.dumps(roles))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({"app": project}))
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"],
    }))
    with connect() as db:
        row = flow.inspect(db, pid)
        plan = Plan.model_validate(spec)
        flow.check_policy(row, plan)
        project["id"] = 2
        monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({"app": project}))
        with pytest.raises(flow.Blocked, match="binding changed"):
            flow.check_policy(row, plan)
