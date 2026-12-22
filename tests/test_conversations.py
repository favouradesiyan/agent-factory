from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_factory import worker
from agent_factory.api import ROOT, app
from agent_factory.db import connect, migrate


@pytest.fixture
def client(monkeypatch):
    # Each test gets a new schema, even after an interrupted test run.
    schema = "test_" + uuid4().hex
    with connect() as db:
        db.execute(f"CREATE SCHEMA {schema}")
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    migrate()
    migrate()
    with TestClient(app) as session:
        yield session
    with connect() as db:
        db.execute(f"DROP SCHEMA {schema} CASCADE")


def send(client, path, key, value):
    field = "request" if path == ROOT else "content"
    return client.post(path, headers={"Idempotency-Key": key}, json={field: value})


def create(client):
    response = send(client, ROOT, str(uuid4()), "First")
    assert response.status_code == 202
    return response.json()["status_url"]


def test_health_and_validation(client):
    assert client.get("/livez").status_code == 200
    assert client.get("/readyz").status_code == 200
    unknown = f"{ROOT}/{uuid4()}"
    assert client.get(unknown).status_code == 404
    assert send(client, unknown + "/messages", "key", "test").status_code == 404
    assert client.post(ROOT, json={"request": "test"}).status_code == 422
    for invalid in ["   ", "a" * 8001, "a\x00b"]:
        assert send(client, ROOT, "same", invalid).status_code == 422


def test_concurrent_replay(client):
    path = ROOT
    for _ in range(2):
        key = str(uuid4())
        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(lambda _: send(client, path, key, "same"), range(6)))
        receipt = replies[0].json()
        assert all(r.status_code == 202 and r.json() == receipt for r in replies)
        assert send(client, path, key, "changed").status_code == 409
        path = receipt["status_url"] + "/messages"

    assert worker.process_one() and worker.process_one()
    assert not worker.process_one()
    data = client.get(receipt["status_url"]).json()
    assert data["state"] == "idle"
    assert [t["position"] for t in data["turns"]] == [1, 2]
    assert all(data["run_id"] in t["reply"] for t in data["turns"])


def test_rollback_and_redelivery(client, monkeypatch):
    path = create(client)

    def crash(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "simulate", crash)
        with pytest.raises(RuntimeError, match="interrupted"):
            worker.process_one()
    assert client.get(path).json()["state"] == "queued"
    assert worker.process_one()
    assert not worker.process_one()
    assert client.get(path).json()["turns"][0]["reply"].endswith("First")


def test_skip_locked_does_not_overtake(client):
    first = create(client)
    second = create(client)
    for path in (first, second):
        assert send(client, path + "/messages", "next", "second turn").status_code == 202
    with connect() as db:
        db.execute(
            "SELECT 1 FROM turns WHERE work_id = %s AND position = 1 FOR UPDATE",
            (first.split("/")[-1],),
        )
        assert worker.process_one() and worker.process_one()
        assert not worker.process_one()
        assert client.get(second).json()["state"] == "idle"
        assert all(t["reply"] is None for t in client.get(first).json()["turns"])
    assert worker.process_one() and worker.process_one()
    assert client.get(first).json()["state"] == "idle"
