"""Restore pre-005 bindings from a reviewed snapshot of the prior deployment."""

import json
import os

from psycopg.types.json import Jsonb

from .forge import Project
from .plan import Plan


def restore_bindings(db):
    # Never adopt the current runtime configuration as evidence of a historical ID.
    legacy = json.loads(os.getenv("LEGACY_KORA_AGENTS", "{}"))

    def binding(alias):
        value = legacy.get(alias)
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(f"Missing historical binding for {alias} in LEGACY_KORA_AGENTS")
        return value

    missing = db.execute(
        "SELECT DISTINCT agent FROM work WHERE agent IS NOT NULL AND agent_type IS NULL"
    ).fetchall()
    for row in missing:
        # Older workers reported a missing binding as a timeout. Clear only that
        # false hold when the outstanding turn has not actually timed out.
        db.execute("""
            UPDATE work w SET agent_type=%s, hold=CASE
              WHEN hold='historical binding required' THEN NULL
              WHEN hold='run deadline exceeded' AND NOT EXISTS (
                SELECT 1 FROM turns t WHERE t.work_id=w.id AND t.reply IS NULL
                AND t.sent_at < now() - interval '30 minutes'
              ) THEN NULL ELSE hold END
            WHERE agent=%s AND agent_type IS NULL
        """, (binding(row["agent"]), row["agent"]))

    # An upgraded plan must retain the old targets too. The worker compares this
    # snapshot with its current grants and bindings before dispatching again.
    plans = db.execute("""
        SELECT id,spec FROM plans WHERE policy='{}' AND spec->>'runtime'='kora'
        AND phase IN ('running','paused','awaiting_approval') FOR UPDATE
    """).fetchall()
    if not plans:
        return
    projects = json.loads(os.getenv("LEGACY_FACTORY_PROJECTS", "{}"))
    for row in plans:
        plan = Plan.model_validate(row["spec"])
        targets = {}
        for task in plan.tasks:
            if task.project not in projects:
                raise RuntimeError(f"Missing {task.project} in LEGACY_FACTORY_PROJECTS")
            targets[task.project] = Project.model_validate(projects[task.project]).model_dump()
        roles = (plan.planner, plan.implementer, plan.reviewer)
        policy = {"targets": targets, "agents": {role: binding(role) for role in roles}}
        db.execute("UPDATE plans SET policy=%s WHERE id=%s AND policy='{}'",
                   (Jsonb(policy), row["id"]))
