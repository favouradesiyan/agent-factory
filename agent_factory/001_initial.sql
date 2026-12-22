CREATE TABLE IF NOT EXISTS work (
    id uuid PRIMARY KEY,
    create_key text NOT NULL UNIQUE,
    run_id uuid NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS turns (
    work_id uuid NOT NULL REFERENCES work(id),
    position integer NOT NULL CHECK (position > 0),
    message_key text,
    content text NOT NULL,
    reply text,
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (work_id, position),
    UNIQUE (work_id, message_key),
    CHECK ((position = 1) = (message_key IS NULL))
);

CREATE INDEX IF NOT EXISTS ready_turns ON turns (queued_at, work_id, position)
    WHERE reply IS NULL;
