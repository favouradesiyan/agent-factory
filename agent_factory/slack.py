"""Signed Slack intake, thread ownership and a durable notification outbox."""

import hashlib
import hmac
import json
import os
import re
import time
from uuid import uuid4

import httpx
from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from . import flow
from .db import connect
from .plan import Plan, Task
from .kora import agents


def decode(raw, headers):
    secret = os.getenv("SLACK_SIGNING_SECRET")
    if not secret:
        raise HTTPException(404)
    stamp = headers.get("x-slack-request-timestamp", "")
    if not re.fullmatch("[0-9]{1,12}", stamp) or abs(time.time() - int(stamp)) > 300:
        raise HTTPException(401)
    signed = b"v0:" + stamp.encode() + b":" + raw
    expected = "v0=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), headers.get("x-slack-signature", "").encode()):
        raise HTTPException(401)
    try:
        data = json.loads(raw)
    except ValueError:
        raise HTTPException(400) from None
    if not isinstance(data, dict):
        raise HTTPException(400)
    return data


async def receive(request: Request):
    raw = await request.body()
    if len(raw) > 100000:
        raise HTTPException(413)
    data = decode(raw, request.headers)
    if data.get("type") == "url_verification":
        return {"challenge": data.get("challenge")}
    if data.get("type") == "event_callback":
        await run_in_threadpool(ingest, data)
    return {"ok": True}


def allowed(team, channel, user):
    allowed_ids = os.getenv("SLACK_ALLOW", "").split(",")
    return all((team, channel, user)) and f"{team}/{channel}/{user}" in allowed_ids


def notify(db, thread, key, text):
    db.execute("""
        INSERT INTO outbox(id,thread,logical_key,body) VALUES (%s,%s,%s,%s)
        ON CONFLICT (thread,logical_key) DO NOTHING
    """, (uuid4(), thread, key, text[:3500]))


def summary(pid, spec, policy=None):
    head = f"Plan {pid} · {spec.runtime} · revision 1\n"
    detail = "\n".join(f"{t.id} in {t.project}, after {', '.join(t.needs) or 'none'}: {t.request}"
                       for t in spec.tasks)
    roles = (f"\nAgents: {spec.planner}, {spec.implementer}, {spec.reviewer}. "
             f"Limits: {spec.max_runs} runs, {spec.max_repairs} repairs per task, "
             f"{spec.timeout_minutes} minutes, {spec.parallelism} parallel tasks.")
    routes = (policy or {}).get("task_roles", {})
    if routes:
        for task in spec.tasks:
            route = routes[task.id]
            roles += (f"\n{task.id} · planner {route['planner']}, implementer {route['implementer']}, "
                      f"reviewer {route['reviewer']}.")
    if routes and spec.runtime == "kora" and spec.max_cost_cents is None:
        roles += " No plan spending cap."
    for alias, binding in (policy or {}).get("capacity", {}).items():
        roles += (f"\n{alias} needs {binding['profile']} at {binding['revision']} "
                  f"(wait up to {binding['max_wait_seconds']}s).")
    if spec.max_cost_cents is not None:
        roles += f" Plan budget USD {spec.max_cost_cents / 100:.2f}."
    if len(head + detail + roles) > 3300:
        return head + "Plan too long for Slack. Review and approve through the private API."
    return head + detail + roles + "\nReview all tasks before replying approve 1 or cancel 1."


def propose(db):
    """Turn an isolated planner's plain JSON into a proposal, never an approval."""
    row = db.execute("""
        SELECT s.id, s.work_id, s.brief_projects, t.reply
        FROM slack_threads s JOIN turns t ON t.work_id=s.work_id AND t.position=1
        WHERE cardinality(s.brief_projects)>0 AND t.reply IS NOT NULL
        LIMIT 1 FOR UPDATE OF s SKIP LOCKED
    """).fetchone()
    if not row:
        return
    tid = row["id"]
    try:
        body = json.loads(row["reply"])
        if not isinstance(body, dict) or set(body) != {"tasks"}:
            raise ValueError
        spec = Plan(runtime="kora", tasks=body["tasks"])
        # Model-generated briefs may propose tasks but never choose executors.
        if any(task.roles or task.project not in row["brief_projects"] for task in spec.tasks):
            raise ValueError
        pid = flow.create(db, spec, f"proposal:{tid}")
    except (ValueError, flow.Blocked, TypeError):
        db.execute("UPDATE slack_threads SET brief_projects='{}' WHERE id=%s", (tid,))
        notify(db, tid, "invalid", "No plan was authorized. Send a new brief with approved projects.")
        return
    db.execute("UPDATE slack_threads SET work_id=NULL,plan_id=%s,brief_projects=NULL WHERE id=%s",
               (pid, tid))
    notify(db, tid, "plan", summary(pid, spec, flow.policy(spec)))


def ingest(data):
    event = data.get("event", {})
    team, eid = data.get("team_id"), data.get("event_id")
    channel, user = event.get("channel"), event.get("user")
    if not allowed(team, channel, user) or event.get("bot_id") or event.get("subtype"):
        return
    kind = event.get("type")
    if kind not in ("message", "app_mention"):
        return
    root = event.get("thread_ts") or event.get("ts")
    if not root or not eid:
        return
    direct = event.get("channel_type") == "im"
    if kind == "message" and not direct and not event.get("thread_ts"):
        return
    text = re.sub(r"^<@[^>]+>\s*", "", event.get("text", "")).strip()
    if not text or len(text) > 8000 or "\x00" in text:
        return
    with connect() as db:
        db.execute("SET LOCAL lock_timeout='1s'")
        db.execute("SET LOCAL statement_timeout='1500ms'")
        key = (team, channel, root)
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("/".join(key),))
        thread = db.execute(
            "SELECT * FROM slack_threads WHERE team=%s AND channel=%s AND root=%s",
            key,
        ).fetchone()
        if thread:
            if thread["owner_id"] != user:
                return
        elif kind != "app_mention" and not direct:
            return
        # Slack can send the same message as both a mention and a channel event.
        for event_key in (eid, f"{channel}/{event.get('ts') or eid}"):
            if not db.execute("INSERT INTO slack_events VALUES (%s,%s) "
                              "ON CONFLICT DO NOTHING RETURNING event_id",
                              (team, event_key)).fetchone():
                return
        if not thread:
            tid, wid, pid = uuid4(), None, None
            scope = None
            if text.startswith(("plan ", "edit ")):
                try:
                    if text.startswith("edit "):
                        project, request = text[5:].split(" ", 1)
                        spec = Plan(runtime="kora" if agents() else "simulated",
                                    tasks=[Task(id="edit", project=project, request=request)])
                    else:
                        spec = Plan.model_validate_json(text[5:])
                    pid = flow.create(db, spec, f"slack:{tid}")
                except (ValueError, flow.Blocked):
                    return
            else:
                wid = uuid4()
                reader = os.getenv("KORA_READER") or None
                if text.startswith("brief "):
                    parts = text[6:].split(" ", 1)
                    if len(parts) != 2:
                        return
                    scope = parts[0].split(",")
                    grants = json.loads(os.getenv("FACTORY_ROLES", "{}"))
                    if ("planner" not in agents() or "planner" not in grants.get("planner", [])
                            or not set(scope).issubset(flow.projects())):
                        return
                    reader = "planner"
                    text = ("Plan only. Return plain JSON with one key tasks, an array of objects "
                            "with id, project, request and needs (an array of prerequisite ids). "
                            "Use short lowercase IDs. Allowed project aliases: " + parts[0]
                            + ". Do not modify code. Request: " + parts[1])
                db.execute("INSERT INTO work(id,create_key,run_id,agent,agent_type) "
                           "VALUES (%s,%s,%s,%s,%s)",
                           (wid, f"slack:{tid}", uuid4(), reader, agents().get(reader)))
            db.execute("INSERT INTO slack_threads(id,team,channel,root,owner_id,work_id,plan_id,brief_projects) "
                       "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", (tid, *key, user, wid, pid, scope))
            if pid:
                notify(db, tid, "plan", summary(pid, spec, flow.policy(spec)))
                return
        else:
            tid, wid, pid = thread["id"], thread["work_id"], thread["plan_id"]
            if pid:
                command = re.fullmatch(r"(approve|pause|resume|cancel) ([0-9]{1,9})", text)
                if command:
                    try:
                        if command[1] == "approve":
                            report = flow.inspect(db, pid)
                            if "too long for Slack" in summary(
                                    pid, Plan.model_validate(report["spec"]), report["policy"]):
                                raise flow.Blocked("API review required")
                        flow.decide(db, pid, int(command[2]), command[1], f"{team}/{user}")
                    except flow.Blocked:
                        notify(db, tid, eid, "Decision rejected. Reply status for the current revision.")
                        return
                report = flow.inspect(db, pid)
                status = f"Plan {pid} is {report['phase']}, revision {report['revision']}."
                for lease in report.get("capacity", []):
                    status += f" {lease['agent']} capacity {lease['state']}."
                notify(db, tid, eid, status)
                return
            if thread["brief_projects"] is not None:
                notify(db, tid, eid, "Await the proposal or start a new thread.")
                return
            if text == "status":
                item = db.execute("SELECT hold FROM work WHERE id=%s", (wid,)).fetchone()
                pending = db.execute("SELECT count(*) AS n FROM turns WHERE work_id=%s "
                                     "AND reply IS NULL", (wid,)).fetchone()
                notify(db, tid, eid, item["hold"] or f"{pending['n']} turns pending.")
                return
        db.execute("SELECT id FROM work WHERE id=%s FOR UPDATE", (wid,))
        db.execute("""
            INSERT INTO turns(work_id,position,message_key,content)
            SELECT %s, coalesce(max(position),0)+1,
                   CASE WHEN max(position) IS NULL THEN NULL ELSE %s END, %s
            FROM turns WHERE work_id=%s
        """, (wid, f"slack/{eid}", text, wid))
        notify(db, tid, "ack/" + eid, "Request queued.")


def collect(db):
    propose(db)
    for row in db.execute("""
        SELECT s.id, w.hold FROM slack_threads s JOIN work w ON s.work_id=w.id
        WHERE w.hold IS NOT NULL AND w.hold <> 'reconcile dispatch'
        AND NOT EXISTS (
          SELECT 1 FROM outbox o WHERE o.thread=s.id AND o.logical_key='hold/'||w.hold
        ) LIMIT 50
    """):
        notify(db, row["id"], "hold/" + row["hold"], "Request blocked. " + row["hold"])
    for row in db.execute("""
        SELECT s.id, t.position, t.reply FROM slack_threads s JOIN turns t ON s.work_id=t.work_id
        WHERE s.brief_projects IS NULL AND t.reply IS NOT NULL AND NOT EXISTS (
          SELECT 1 FROM outbox o WHERE o.thread=s.id AND o.logical_key='turn/'||t.position
        ) ORDER BY t.position LIMIT 50
    """):
        notify(db, row["id"], f"turn/{row['position']}", row["reply"])
    for row in db.execute("""
        SELECT s.id, h.seq, h.action, h.task, t.evidence, h.details
        FROM slack_threads s JOIN history h ON h.plan_id=s.plan_id
        LEFT JOIN tasks t ON t.plan_id=h.plan_id AND t.name=h.task
        WHERE h.action IN ('done','blocked','complete','implementing','repair',
                           'capacity_waiting','capacity_ready','capacity_unconfirmed','capacity_released')
        AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.thread=s.id AND o.logical_key='event/'||h.seq)
        ORDER BY h.seq LIMIT 50
    """):
        draft = (row["evidence"] or {}).get("draft", "")
        note = row["details"].get("reason", "")
        action = row["action"].replace("_", " ")
        notify(db, row["id"], f"event/{row['seq']}",
               f"{row['task'] or 'Plan'} {action} {draft} {note}".strip())


def deliver(transport=None):
    with connect() as db:
        collect(db)
        row = db.execute("""
            SELECT o.*, s.team,s.channel,s.root,s.owner_id FROM outbox o
            JOIN slack_threads s ON o.thread=s.id WHERE NOT o.sent AND o.attempts<6
            AND o.available_at<=now()
            AND NOT EXISTS (
              SELECT 1 FROM outbox earlier WHERE earlier.thread=o.thread
              AND NOT earlier.sent AND earlier.attempts<6 AND earlier.enqueue_seq<o.enqueue_seq
            )
            ORDER BY o.available_at, o.enqueue_seq
            LIMIT 1 FOR UPDATE OF o SKIP LOCKED
        """).fetchone()
        if not row:
            return False
        sent = False
        if allowed(row["team"], row["channel"], row["owner_id"]):
            try:
                with httpx.Client(transport=transport, timeout=5, trust_env=False) as http:
                    response = http.post(
                        "https://slack.com/api/chat.postMessage",
                        headers={"Authorization": "Bearer " + os.environ["SLACK_BOT_TOKEN"]},
                        json={"channel": row["channel"], "thread_ts": row["root"],
                              "client_msg_id": str(row["id"]), "text": row["body"],
                              "mrkdwn": False, "unfurl_links": False, "unfurl_media": False},
                    )
                    sent = response.raise_for_status().json().get("ok") is True
            except (httpx.HTTPError, ValueError):
                pass
        db.execute("UPDATE outbox SET sent=%s, attempts=attempts+1, "
                   "available_at=now()+interval '5 seconds'*(attempts+1) WHERE id=%s",
                   (sent, row["id"]))
        return True
