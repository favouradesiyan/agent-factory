"""Process durable turns. Only the side-effect-free demo runs inside the transaction."""

from time import sleep

from .db import connect


def simulate(run_id, position, content):
    return f"Simulated run {run_id}, turn {position}: {content}"


def process_one():
    with connect() as db:
        # A locked predecessor still blocks later turns, even for another worker.
        turn = db.execute("""
            SELECT t.work_id, w.run_id, t.position, t.content
            FROM turns t JOIN work w ON t.work_id = w.id
            WHERE t.reply IS NULL AND NOT EXISTS (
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


if __name__ == "__main__":
    while True:
        if not process_one():
            sleep(0.5)
