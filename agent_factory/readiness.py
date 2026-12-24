"""Persist capacity demand separately from branch ownership and Kora attempts."""

from datetime import datetime, timedelta, timezone
from random import uniform
from uuid import uuid4

import httpx

from . import capacity, flow
from .db import connect
from .forge import Blocked, Forge, Project
from .plan import Plan


def admit(db, job, owner, client, plan):
    """Called with the work and plan locked. A waiting job keeps its original turn."""
    wid, pid = job["id"], job["owner_plan"]
    binding = owner["policy"].get("capacity", {}).get(job["agent"])
    routes = owner["policy"].get("task_roles")
    if binding or routes:
        task = db.execute("SELECT name,phase FROM tasks WHERE plan_id=%s AND work_id=%s",
                          (pid, wid)).fetchone()
        if not task:
            raise Blocked("role task changed")
        role = {"planning": "planner", "implementing": "implementer",
                "reviewing": "reviewer"}.get(task["phase"])
        if routes and routes.get(task["name"], {}).get(role) != job["agent"]:
            raise Blocked("task role changed")
        if role is None:
            raise Blocked("capacity task changed")
        if role == "planner":
            binding = None  # The same alias may be granted two roles.
    if binding:
        lease = db.execute("SELECT * FROM capacity_leases WHERE work_id=%s FOR UPDATE",
                           (wid,)).fetchone()
        if lease and (lease["state"] != "ready" or lease["ticket"]
                      or lease["revision"] != owner["revision"]):
            return False

    flow.reserve_cost(db, pid, wid, job["agent_type"], client, plan.max_cost_cents)
    if not binding:
        return True
    if not lease:
        db.execute("""
            INSERT INTO capacity_leases(work_id,lease_id,revision,deadline)
            VALUES (%s,%s,%s,least(%s,clock_timestamp()+make_interval(secs=>%s)))
        """, (wid, uuid4(), owner["revision"], owner["deadline"], binding["max_wait_seconds"]))
        flow.record(db, pid, "capacity_waiting", task["name"], alias=job["agent"])
        return False

    # Check freshness after the budget lookup. A renewal in progress fences dispatch.
    return bool(db.execute("""
        UPDATE capacity_leases SET state='active',due=renew_at
        WHERE work_id=%s AND ticket IS NULL AND deadline>clock_timestamp()
          AND expires_at>clock_timestamp()+interval '15 seconds'
          AND checked_at>clock_timestamp()-interval '15 seconds'
        RETURNING work_id
    """, (wid,)).fetchone())


def verify_source(row):
    """Revalidate the pinned source after cold start, outside the queue transaction."""
    evidence = row["evidence"]
    task = next(t for t in row["spec"]["tasks"] if t["id"] == row["name"])
    project = Project.model_validate(row["policy"]["targets"][task["project"]])
    if "base_branch" in evidence:
        project = project.model_copy(update={"base": evidence["base_branch"]})
    forge = Forge(task["project"], project)
    try:
        if forge.head(evidence.get("base_branch", project.base)) != evidence["base"]:
            raise Blocked("base changed while waiting")
        for dep in evidence["prerequisites"]:
            if dep["project"] == evidence["project"] and forge.head(dep["branch"]) != dep["head"]:
                raise Blocked("prerequisite changed while waiting")
        if "head" in evidence and forge.head(evidence["branch"]) != evidence["head"]:
            raise Blocked("head changed while waiting")
        if "head" in evidence:
            flow.confirm_draft(forge, evidence)
        if row["task_phase"] == "reviewing":
            if forge.checks(evidence["branch"], evidence["head"], evidence) != "passed":
                raise Blocked("checks changed while waiting")
            flow.confirm_draft(forge, evidence)
    finally:
        forge.http.close()


def claim(db):
    # A crashed worker loses its ticket. The next worker repeats the same
    # idempotent operation on the same ID, never a Kora POST.
    row = db.execute("""
        SELECT l.*,w.owner_plan AS pid,w.agent,w.hold,p.policy,p.spec,p.phase,
               p.revision AS current_revision,p.deadline AS plan_deadline,
               t.name,t.phase AS task_phase,t.evidence,clock_timestamp() AS observed
        FROM capacity_leases l JOIN work w ON w.id=l.work_id
        JOIN plans p ON p.id=w.owner_plan
        LEFT JOIN tasks t ON t.plan_id=p.id AND t.work_id=l.work_id
        WHERE l.due<=now() AND (l.claimed_until IS NULL OR l.claimed_until<=now())
        ORDER BY l.due LIMIT 1 FOR UPDATE OF l SKIP LOCKED
    """).fetchone()
    if not row:
        return None
    row["ticket"] = uuid4()
    db.execute("""UPDATE capacity_leases SET ticket=%s,claimed_until=now()+interval '60 seconds'
                  WHERE work_id=%s""", (row["ticket"], row["work_id"]))
    return row


def operation(row):
    now = row["observed"]
    if row["state"] == "releasing" or row["task_phase"] not in {"implementing", "reviewing"}:
        return "DELETE"
    if row["state"] == "active":
        # A stopped plan may have an uncertain writer. Do not force release it.
        if (row["phase"] not in {"running", "paused"} or row["plan_deadline"] <= now
                or row["hold"]):
            raise Blocked("active capacity needs reconciliation")
        return "PUT"
    if (row["phase"] != "running" or row["revision"] != row["current_revision"]
            or row["hold"]):
        return "DELETE"
    if now >= row["deadline"]:
        raise Blocked("capacity wait expired")
    flow.check_policy(row, Plan.model_validate(row["spec"]))
    if row["renew_at"] is None or row["renew_at"] <= now:
        return "PUT"
    return "GET"


def finish(db, row, method, evidence, error):
    """Apply only the latest claim. A decision or a newer claim can supersede it."""
    wid, pid = row["work_id"], row["pid"]
    db.execute("SELECT id FROM work WHERE id=%s FOR UPDATE", (wid,))
    current = db.execute("""
        SELECT l.state,p.phase,p.revision,clock_timestamp() AS observed
        FROM capacity_leases l JOIN work w ON w.id=l.work_id JOIN plans p ON p.id=w.owner_plan
        WHERE l.work_id=%s AND l.ticket=%s AND l.claimed_until>clock_timestamp()
        FOR UPDATE OF l
    """, (wid, row["ticket"])).fetchone()
    if not current:
        return
    now = current["observed"]
    active = current["state"] == "active"
    if method == "DELETE" and not error:
        db.execute("DELETE FROM capacity_leases WHERE work_id=%s", (wid,))
        flow.record(db, pid, "capacity_released", row["name"])
        return

    def schedule(state, seconds=0, failures=0):
        db.execute("""
            UPDATE capacity_leases SET state=%s,due=now()+make_interval(secs=>%s),
                ticket=NULL,claimed_until=NULL,failures=%s WHERE work_id=%s
        """, (state, seconds, failures, wid))

    if method != "DELETE" and not active:
        if current["phase"] != "running" or current["revision"] != row["revision"]:
            schedule("releasing")
            return
        if now >= row["deadline"]:
            error = "capacity wait expired"
    if error == "retry" and row["failures"] < 4:
        retry_state = "releasing" if method == "DELETE" else row["state"]
        if retry_state == "ready":
            retry_state = "warming"  # A failed refresh invalidates prior readiness.
        schedule(retry_state,
                 2 ** row["failures"] + uniform(0, 1), row["failures"] + 1)
        return
    if error:
        reason = "capacity service unavailable" if error == "retry" else error
        if active or method == "DELETE":
            # Remote TTL is the last resort for uncertain starts and failed cleanup.
            # Do not terminate a writer or discard its existing dispatch hold.
            db.execute("DELETE FROM capacity_leases WHERE work_id=%s", (wid,))
            flow.record(db, pid, "capacity_unconfirmed", row["name"],
                        reason=reason, lease_id=str(row["lease_id"]), work_id=str(wid))
        else:
            schedule("releasing")
            db.execute("UPDATE work SET hold=%s WHERE id=%s AND hold IS NULL", (reason, wid))
            flow.record(db, pid, "capacity_blocked", row["name"], reason=reason)
        return

    # Source checks and lock acquisition may outlast the freshness window.
    # Use the database time at claim, before the request, as a conservative bound.
    checked = row["observed"]
    state = "active" if active else evidence.state
    if state == "ready" and checked <= now - timedelta(seconds=15):
        schedule("warming")
        return
    renew = checked + timedelta(seconds=45) if method == "PUT" else row["renew_at"]
    renew = min(renew, evidence.expires_at - timedelta(seconds=15))
    delay = 45 if active else min(evidence.retry_after_seconds, 10)
    due = min(renew, now + timedelta(seconds=delay))
    if not active:
        due = min(due, row["deadline"])
    db.execute("""
        UPDATE capacity_leases SET state=%s,expires_at=%s,checked_at=%s,
          renew_at=%s,due=%s,failures=0,ticket=NULL,claimed_until=NULL WHERE work_id=%s
    """, (state, evidence.expires_at, checked, renew, due, wid))
    if state != row["state"]:
        flow.record(db, pid, "capacity_" + state, row["name"])


def reconcile(transport=None):
    with connect() as db:
        row = claim(db)
    if not row:
        return False
    method = result = error = None
    try:
        method = operation(row)
        binding = row["policy"]["capacity"][row["agent"]]
        result = capacity.request(method, row["lease_id"], binding, transport)
        if method != "DELETE":
            if result.state in {"expired", "failed", "cancelled"}:
                raise Blocked("capacity " + result.state)
            if row["state"] == "active" and result.state != "ready":
                raise Blocked("active capacity lost")
            if result.state == "ready" and row["state"] != "active":
                verify_source(row)
            if result.expires_at <= datetime.now(timezone.utc) + timedelta(seconds=15):
                raise Blocked("capacity evidence expired")
    except Blocked as exc:
        error = str(exc)
    except httpx.TransportError:
        error = "retry"
    except (httpx.HTTPError, ValueError, TypeError, KeyError, StopIteration):
        error = "capacity verification failed"
    with connect() as db:
        finish(db, row, method, result, error)
    return True
