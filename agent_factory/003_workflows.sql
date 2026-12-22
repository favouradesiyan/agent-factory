ALTER TABLE plans ADD COLUMN IF NOT EXISTS wake_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE work ADD COLUMN IF NOT EXISTS owner_plan uuid REFERENCES plans(id);
CREATE INDEX IF NOT EXISTS running_plans ON plans(wake_at) WHERE phase='running';
