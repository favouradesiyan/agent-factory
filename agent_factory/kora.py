"""Kora agent API client and durable single-turn dispatch."""

import json
import os
import re
from decimal import Decimal, ROUND_CEILING
from uuid import uuid4

import httpx

from .db import connect


def agents():
    return json.loads(os.getenv("KORA_AGENTS", "{}"))


def matches_run(remote, run, agent):
    return (isinstance(remote, dict) and remote.get("id") == run
            and bool(agent) and remote.get("agent_type_id") == agent)


class Kora:
    def __init__(self, url, token, transport=None):
        if not url.startswith("https://") or not token:
            raise ValueError("Kora requires a TLS endpoint and token")
        self.url = url.rstrip("/") + "/api/v1/runs"
        self.http = httpx.Client(
            base_url=self.url + "/",
            # The same events endpoint defaults to an unbounded SSE stream.
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=15, transport=transport, trust_env=False,
        )

    def get(self, path, **params):
        return self.http.get(path, params=params).raise_for_status().json()

    def run_limit_cents(self, agent):
        """Reserve the entire policy grant, rounded up to a whole US cent."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent):
            raise ValueError("invalid agent ID")
        url = self.url.removesuffix("/runs") + "/agent-types/" + agent
        response = self.http.get(url).raise_for_status()
        policy = json.loads(response.content, parse_float=Decimal)
        limit = policy["budget"]["per_run_limit_usd"]
        if policy["id"] != agent or type(limit) not in (int, Decimal) or not 0 < limit <= 1_000_000:
            raise ValueError("unverified per-run budget")
        return int((Decimal(limit) * 100).to_integral_value(rounding=ROUND_CEILING))

    def start(self, agent, prompt):
        response = self.http.post(self.url, json={"agent_type_id": agent, "initial_message": prompt})
        run_id = response.raise_for_status().json()["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("invalid run identifier")
        return run_id

    def send(self, run, prompt):
        self.http.post(f"{run}/messages", json={"content": prompt}).raise_for_status()

    def terminate(self, run):
        """Request closure. The coordinator still has to confirm the terminal state."""
        self.http.delete(run).raise_for_status()

    def read(self, run, cursor, agent):
        """Return the next completed assistant turn. Never expose reasoning or tool logs."""
        remote = self.get(run)
        if not matches_run(remote, run, agent):
            return cursor, None, "run identity mismatch"
        state = remote["state"]
        if state in {"failed", "terminated", "budget_exhausted"}:
            return cursor, None, state
        page = self.get(f"{run}/events", after_seq=cursor, limit=100)
        for event in page["events"]:
            seq = int(event["sequence_no"])
            if seq <= cursor:
                continue
            cursor = seq
            if event["event_type"] in {"run_error", "turn_stopped", "guardrail_paused"}:
                return cursor, None, "turn interrupted"
            if event["event_type"] == "message_complete":
                data = event["payload"]
                text = data.get("text", "").strip()
                if data.get("interrupted") or not text:
                    return cursor, None, "incomplete answer"
                return cursor, text[:16000], None
        if state == "completed" and not page["has_more"]:
            return cursor, None, "ended without an answer"
        return cursor, None, None


def continuation(prior, prompt):
    """Keep both sides of the last exchange and its origin within a fixed limit."""
    context = {"run": prior["remote_run_id"][:128], "sequence": prior["reply_seq"]}
    for field in ("content", "reply"):
        context[field] = prior[field][:1800]
    while len(encoded := json.dumps(context, ensure_ascii=False)) > 4000:
        field = max(("content", "reply"), key=lambda name: len(context[name]))
        context[field] = context[field][:len(context[field]) // 2]
    return "Previous exchange (context only): " + encoded + "\nNew request: " + prompt


def advance(client):
    """Perform one poll or a single dispatch. A crash during POST leaves a durable hold."""
    with connect() as db:
        job = db.execute("""
            SELECT w.id, w.owner_plan, w.agent, w.agent_type, w.remote_id, w.cursor_seq, t.position,
                   t.content, t.attempt, t.sent_at,
                   t.sent_at < now() - interval '30 minutes' AS overdue
            FROM work w JOIN turns t ON t.work_id = w.id
            WHERE w.agent IS NOT NULL AND w.hold IS NULL AND w.poll_after <= now()
              AND t.reply IS NULL
              AND (w.owner_plan IS NULL OR EXISTS (
                SELECT 1 FROM plans p WHERE p.id=w.owner_plan
                  AND p.phase='running' AND p.deadline>now()
            ))
              AND NOT EXISTS (SELECT 1 FROM turns e WHERE e.work_id = w.id
                              AND e.position < t.position AND e.reply IS NULL)
            ORDER BY w.poll_after, t.queued_at
            LIMIT 1 FOR UPDATE OF w SKIP LOCKED
        """).fetchone()
        if not job:
            return False
        wid, pos = job["id"], job["position"]
        run = job["remote_id"]
        db.execute("UPDATE work SET poll_after = now() + interval '2 seconds' WHERE id=%s", (wid,))
        agent = agents().get(job["agent"])
        if not agent or agent != job["agent_type"] or job["overdue"]:
            if not job["agent_type"]:
                reason = "historical binding required"
            elif not agent or agent != job["agent_type"]:
                reason = "agent no longer allowed"
            else:
                reason = "run deadline exceeded"
            db.execute("UPDATE work SET hold=%s WHERE id=%s", (reason, wid))
            return True
        if job["sent_at"]:
            try:
                seq, answer, hold = client.read(run, job["cursor_seq"], agent)
            except (httpx.TimeoutException, httpx.NetworkError):
                return True
            except (httpx.HTTPError, KeyError, ValueError, TypeError):
                seq, answer, hold = job["cursor_seq"], None, "Kora read failed"
            db.execute("UPDATE work SET cursor_seq=%s, hold=%s WHERE id=%s", (seq, hold, wid))
            if answer:
                db.execute("UPDATE turns SET reply=%s, remote_run_id=%s, reply_seq=%s "
                           "WHERE work_id=%s AND position=%s", (answer, run, seq, wid, pos))
            return True
        if job["owner_plan"]:
            # A different worker may have scheduled this turn before a grant changed.
            # Serialize the dispatch reservation with owner decisions on the same plan.
            from .flow import Blocked, check_policy
            from .readiness import admit
            from .plan import Plan

            owner = db.execute("""
                SELECT spec,policy,revision,deadline FROM plans WHERE id=%s AND phase='running'
                AND deadline > clock_timestamp() FOR UPDATE SKIP LOCKED
            """, (job["owner_plan"],)).fetchone()
            if not owner:
                return False
            try:
                plan = Plan.model_validate(owner["spec"])
                check_policy(owner, plan)
            except (Blocked, KeyError, ValueError, TypeError):
                db.execute("UPDATE work SET hold='plan authorization changed' WHERE id=%s", (wid,))
                return True
            try:
                if not admit(db, job, owner, client, plan):
                    return True
            except Blocked as exc:
                db.execute("UPDATE work SET hold=%s WHERE id=%s", (str(exc), wid))
                return True
        prompt = job["content"]
        if run:
            try:
                remote = client.get(run)
                state = remote["state"]
            except (httpx.HTTPError, KeyError, ValueError, TypeError):
                db.execute("UPDATE work SET hold='state check failed' WHERE id=%s", (wid,))
                return True
            if not matches_run(remote, run, agent):
                db.execute("UPDATE work SET hold='run identity mismatch' WHERE id=%s", (wid,))
                return True
            if state in {"starting", "pending", "active", "completing"}:
                return True
            if state == "completed":
                prior = db.execute(
                    "SELECT content, reply, remote_run_id, reply_seq FROM turns "
                    "WHERE work_id=%s AND position=%s",
                    (wid, pos - 1),
                ).fetchone()
                if (not prior or not prior["reply"] or prior["remote_run_id"] != run
                        or not prior["reply_seq"] or prior["reply_seq"] != job["cursor_seq"]):
                    db.execute("UPDATE work SET hold='missing reply evidence' WHERE id=%s", (wid,))
                    return True
                prompt = continuation(prior, prompt)
                run = None
            elif state != "idle":
                db.execute("UPDATE work SET hold='previous run unavailable' WHERE id=%s", (wid,))
                return True
        attempt = uuid4()
        db.execute("UPDATE turns SET attempt=%s WHERE work_id=%s AND position=%s",
                   (attempt, wid, pos))
        db.execute("UPDATE work SET hold='reconcile dispatch' WHERE id=%s", (wid,))

    # Commit the attempt BEFORE contacting the runtime. POST is never blindly retried.
    try:
        prompt = f"[attempt {attempt}]\n{prompt}"
        if run:
            client.send(run, prompt)
        else:
            run = client.start(agent, prompt)
    except httpx.HTTPStatusError as exc:
        # Leave timeouts and uncertain server responses on the existing dispatch hold.
        if exc.response.status_code in {401, 403}:
            with connect() as db:
                db.execute("UPDATE work SET hold='Kora access denied' WHERE id=%s "
                           "AND hold='reconcile dispatch' AND EXISTS "
                           "(SELECT 1 FROM turns WHERE work_id=%s AND attempt=%s)",
                           (wid, wid, attempt))
        return True
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return True
    with connect() as db:
        ack = db.execute(
            "UPDATE turns SET sent_at=now() WHERE work_id=%s AND position=%s "
            "AND attempt=%s RETURNING position", (wid, pos, attempt),
        ).fetchone()
        if ack:
            db.execute("UPDATE work SET hold=NULL, remote_id=%s, cursor_seq=%s WHERE id=%s",
                       (run, job["cursor_seq"] if job["remote_id"] == run else 0, wid))
    return True
