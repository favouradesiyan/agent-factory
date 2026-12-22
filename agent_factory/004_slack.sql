CREATE TABLE IF NOT EXISTS slack_events (
    team text NOT NULL,
    event_id text NOT NULL,
    PRIMARY KEY (team,event_id)
);
CREATE TABLE IF NOT EXISTS slack_threads (
    id uuid PRIMARY KEY,
    team text NOT NULL,
    channel text NOT NULL,
    root text NOT NULL,
    owner_id text NOT NULL,
    work_id uuid REFERENCES work(id),
    plan_id uuid REFERENCES plans(id),
    UNIQUE(team,channel,root),
    CHECK ((work_id IS NULL) <> (plan_id IS NULL))
);
CREATE TABLE IF NOT EXISTS outbox (
    id uuid PRIMARY KEY,
    thread uuid NOT NULL REFERENCES slack_threads(id),
    logical_key text NOT NULL,
    body text NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    sent boolean NOT NULL DEFAULT false,
    available_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(thread,logical_key)
);
CREATE INDEX IF NOT EXISTS unsent ON outbox(available_at) WHERE NOT sent;
