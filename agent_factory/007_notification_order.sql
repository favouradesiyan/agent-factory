-- Retry times change, so they cannot also define the order within a thread.
ALTER TABLE outbox ADD COLUMN IF NOT EXISTS enqueue_seq bigint GENERATED ALWAYS AS IDENTITY;
CREATE INDEX IF NOT EXISTS pending_thread_order
    ON outbox(thread, enqueue_seq) WHERE NOT sent AND attempts < 6;
