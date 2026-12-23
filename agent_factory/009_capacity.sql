-- A remote lease belongs to one work generation, never to a branch or model.
CREATE TABLE IF NOT EXISTS capacity_leases (
    work_id uuid PRIMARY KEY REFERENCES work(id),
    lease_id uuid UNIQUE NOT NULL,
    revision integer NOT NULL,
    state text NOT NULL DEFAULT 'requested',
    deadline timestamptz NOT NULL,
    due timestamptz NOT NULL DEFAULT now(),
    ticket uuid,
    claimed_until timestamptz,
    renew_at timestamptz,
    expires_at timestamptz,
    checked_at timestamptz,
    failures integer NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS capacity_due ON capacity_leases(due);
