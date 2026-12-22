from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_factory.api import app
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
