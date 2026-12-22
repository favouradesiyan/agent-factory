"""Single-user API for the local demo. Bind the published port to loopback."""

from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, StringConstraints

from .db import connect

app = FastAPI(title="Agent Factory local demo")
Key = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000, pattern=r"^[^\x00]+$")]
ROOT = "/v1/factory/work"


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: Text


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: Text


def receipt(work_id, position):
    return {"work_id": work_id, "turn": position, "status_url": f"{ROOT}/{work_id}"}


def replay(work_id, turn, content):
    if turn["content"] != content:
        raise HTTPException(409, "Idempotency key already used for different content")
    return receipt(work_id, turn["position"])


@app.get("/livez")
def live():
    return {"status": "alive"}


@app.get("/readyz")
def ready():
    try:
        with connect() as db:
            db.execute(
                "SELECT w.create_key, w.run_id, t.position, t.content, t.message_key, "
                "t.reply, t.queued_at FROM work w JOIN turns t ON t.work_id = w.id LIMIT 0"
            )
    except psycopg.Error:
        raise HTTPException(503, "Database or schema unavailable") from None
    return {"status": "ready"}


@app.post(ROOT, status_code=202)
def submit(body: Request, key: Key):
    with connect() as db:
        work_id = uuid4()
        created = db.execute(
            "INSERT INTO work (id, create_key, run_id) VALUES (%s, %s, %s) "
            "ON CONFLICT (create_key) DO NOTHING RETURNING id",
            (work_id, key, uuid4()),
        ).fetchone()
        if not created:
            # A new statement sees the winner of a concurrent insert at READ COMMITTED.
            first = db.execute(
                "SELECT t.work_id, t.content, t.position FROM work w "
                "JOIN turns t ON w.id = t.work_id WHERE w.create_key = %s AND t.position = 1",
                (key,),
            ).fetchone()
            return replay(first["work_id"], first, body.request)
        db.execute(
            "INSERT INTO turns (work_id, position, content) VALUES (%s, 1, %s)",
            (work_id, body.request),
        )
        return receipt(work_id, 1)


@app.post(ROOT + "/{work_id}/messages", status_code=202)
def follow_up(work_id: UUID, body: Message, key: Key):
    with connect() as db:
        # Lock only this conversation while allocating a new turn number.
        if not db.execute(
            "SELECT id FROM work WHERE id = %s FOR UPDATE", (work_id,)
        ).fetchone():
            raise HTTPException(404, "Unknown work")
        prior = db.execute(
            "SELECT content, position FROM turns WHERE work_id = %s AND message_key = %s",
            (work_id, key),
        ).fetchone()
        if prior:
            return replay(work_id, prior, body.content)
        row = db.execute(
            "INSERT INTO turns (work_id, position, message_key, content) "
            "SELECT %s, max(position) + 1, %s, %s FROM turns WHERE work_id = %s "
            "RETURNING position",
            (work_id, key, body.content, work_id),
        ).fetchone()
        return receipt(work_id, row["position"])


@app.get(ROOT + "/{work_id}")
def status(work_id: UUID):
    with connect() as db:
        rows = db.execute(
            "SELECT w.run_id, t.position, t.content, t.reply FROM work w "
            "JOIN turns t ON w.id = t.work_id WHERE w.id = %s ORDER BY t.position",
            (work_id,),
        ).fetchall()
    if not rows:
        raise HTTPException(404, "Unknown work")
    return {
        "work_id": work_id,
        "run_id": rows[0]["run_id"],
        "runtime": "simulated",
        "state": "queued" if rows[-1]["reply"] is None else "idle",
        "turns": [
            {"position": r["position"], "content": r["content"], "reply": r["reply"]}
            for r in rows
        ],
    }
