"""One short PostgreSQL transaction per request or simulated turn."""

import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=4
    )


def migrate():
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(712011)")
        for script in sorted(Path(__file__).parent.glob("[0-9]*.sql")):
            db.execute(script.read_text())


if __name__ == "__main__":
    migrate()
