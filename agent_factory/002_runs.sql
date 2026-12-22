ALTER TABLE work ADD COLUMN IF NOT EXISTS agent text;
ALTER TABLE work ADD COLUMN IF NOT EXISTS remote_id text;
ALTER TABLE work ADD COLUMN IF NOT EXISTS cursor_seq bigint NOT NULL DEFAULT 0;
ALTER TABLE work ADD COLUMN IF NOT EXISTS hold text;
ALTER TABLE work ADD COLUMN IF NOT EXISTS poll_after timestamptz NOT NULL DEFAULT now();
ALTER TABLE turns ADD COLUMN IF NOT EXISTS attempt uuid;
ALTER TABLE turns ADD COLUMN IF NOT EXISTS sent_at timestamptz;

CREATE TABLE IF NOT EXISTS plans (
    id uuid PRIMARY KEY,
    revision integer NOT NULL DEFAULT 1,
    spec jsonb NOT NULL,
    phase text NOT NULL DEFAULT 'awaiting_approval',
    runs integer NOT NULL DEFAULT 0,
    deadline timestamptz,
    request_key text NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS tasks (
    plan_id uuid NOT NULL REFERENCES plans(id),
    name text NOT NULL,
    phase text NOT NULL DEFAULT 'pending',
    work_id uuid REFERENCES work(id),
    repairs integer NOT NULL DEFAULT 0,
    evidence jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (plan_id, name)
);
CREATE TABLE IF NOT EXISTS writers (
    project text NOT NULL,
    branch text NOT NULL,
    generation uuid NOT NULL UNIQUE,
    plan_id uuid NOT NULL,
    task text NOT NULL,
    PRIMARY KEY (project, branch),
    FOREIGN KEY (plan_id, task) REFERENCES tasks(plan_id, name)
);
CREATE TABLE IF NOT EXISTS history (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id uuid NOT NULL REFERENCES plans(id),
    task text,
    action text NOT NULL,
    details jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
