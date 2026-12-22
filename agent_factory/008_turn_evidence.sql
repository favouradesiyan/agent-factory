-- A conversation can span multiple Kora runs. Keep each observed answer's origin.
ALTER TABLE turns ADD COLUMN IF NOT EXISTS remote_run_id text;
ALTER TABLE turns ADD COLUMN IF NOT EXISTS reply_seq bigint;

-- Only the most recent dispatched turn can be attributed using the old cursor.
UPDATE turns t SET remote_run_id=w.remote_id, reply_seq=w.cursor_seq
FROM work w
WHERE t.work_id=w.id AND t.reply IS NOT NULL AND t.sent_at IS NOT NULL
  AND t.remote_run_id IS NULL AND w.remote_id IS NOT NULL AND w.cursor_seq>0
  AND NOT EXISTS (
    SELECT 1 FROM turns later WHERE later.work_id=t.work_id
      AND later.position>t.position AND later.sent_at IS NOT NULL
  );
