"""Process durable turns. Only the side-effect-free demo runs inside the transaction."""

import os
from time import sleep
from pathlib import Path

from . import readiness
from .kora import Kora, advance, agents
from .db import connect
from .flow import tick
from .slack import deliver


def simulate(run_id, position, content):
    return f"Simulated run {run_id}, turn {position}: {content}"


def process_one():
    with connect() as db:
        # A locked predecessor still blocks later turns, even for another worker.
        turn = db.execute("""
            SELECT t.work_id, w.run_id, t.position, t.content
            FROM turns t JOIN work w ON t.work_id = w.id
            WHERE w.agent IS NULL AND w.hold IS NULL AND t.reply IS NULL AND (w.owner_plan IS NULL OR EXISTS (
                SELECT 1 FROM plans p WHERE p.id=w.owner_plan
                  AND p.phase='running' AND p.deadline>now()
            ))
              AND NOT EXISTS (
                SELECT 1 FROM turns earlier
                WHERE earlier.work_id = t.work_id AND earlier.position < t.position
                  AND earlier.reply IS NULL
            )
            ORDER BY t.queued_at, t.work_id, t.position
            LIMIT 1 FOR UPDATE OF t SKIP LOCKED
        """).fetchone()
        if not turn:
            return False
        reply = simulate(turn["run_id"], turn["position"], turn["content"])
        db.execute(
            "UPDATE turns SET reply = %s WHERE work_id = %s AND position = %s",
            (reply, turn["work_id"], turn["position"]),
        )
        return True


def run_once(client):
    changed = tick()
    changed |= process_one()
    if client:
        changed |= advance(client)
        changed |= readiness.reconcile()
    if os.getenv("SLACK_BOT_TOKEN"):
        changed |= deliver()
    return changed


if __name__ == "__main__":
    client = Kora(os.environ["KORA_URL"], os.environ["KORA_TOKEN"]) if agents() else None
    while True:
        Path("/tmp/heartbeat").touch()
        if not run_once(client):
            sleep(0.5)
