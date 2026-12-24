# Deployment and recovery

## Install in an isolated namespace

The chart needs an existing PostgreSQL database, three existing Secrets and a reviewed image. It does not install a database, a gateway, Kora or Slack. Use DNS and database TLS appropriate for your environment. Keep the service private.

1. Set up PostgreSQL and back up the database. Provision a migration user with schema ownership and grant the API and worker access to the tables and sequences it creates. In an empty database, configure default privileges first. Apply the same grants on upgrades.
2. Create three separate Secrets. Each must have `DATABASE_URL`. Set a strong random `FACTORY_TOKEN` in the API Secret. Add optional integration credentials according to [the access table](integrations.md). Never store these values in Helm values. Restart deployments after rotating environment-based credentials.
3. Set `image.repository`, `image.digest`, `secrets.apiExistingSecret`, `secrets.workerExistingSecret` and `secrets.migrationExistingSecret`. Optionally supply `config.existingConfigMap` for non-secret settings. The fixture switch is strictly for disposable CI. Validate with the actual release digest and configuration.
4. Run the following from the repository root, substituting the approved namespace and values file.

```sh
helm lint charts/agent-factory -f operator-values.yaml
helm upgrade --install factory charts/agent-factory \
  --namespace agents -f operator-values.yaml --wait --timeout 5m
kubectl -n agents get deployments,jobs,services
kubectl -n agents port-forward service/factory-agent-factory 8000:8000
```

The migration Job is a pre-install and pre-upgrade hook. It takes a PostgreSQL advisory lock and applies additive, idempotent scripts in order. It needs access to the database before the Deployments start. The chart uses non-root containers, a read-only root filesystem and no mounted Kubernetes token. Its NetworkPolicy restricts ingress to the namespace on the API port. Configure separate egress controls. Add explicit ingress rules for a gateway in another namespace. The chart creates no public route.

Check `/livez` and `/readyz`, then make a request with the operator bearer token. The worker writes its heartbeat in `/tmp`. Inspect job and pod events, restarts and database availability if progress stops. Never post raw environments or conversation contents in a public issue.

## Upgrade from a database without frozen bindings

Pause intake and stop old API and worker replicas before migrating. Back up PostgreSQL and retain the **old** deployment configuration. A fresh install or an already bound database needs no additional settings.

1. For legacy conversations, set `LEGACY_KORA_AGENTS` in the migration Job Secret to the previous deployment's JSON map of agent aliases to type IDs. Verify these IDs against historical runs. Never substitute a new mapping for an unverified old one.
2. For running, paused or unapproved Kora plans, also set `LEGACY_FACTORY_PROJECTS` to the previous deployment's JSON project configuration. Use the same structure as `FACTORY_PROJECTS`. No Kora or repository API tokens are needed.
3. Run the normal migration Job or `python -m agent_factory.db` against the backed-up deployment database. Missing historical entries abort the transaction. Correct the snapshot and rerun. If an alias was reused for multiple historical IDs, keep the affected deployment paused until the per-run identities have been reconciled. A single alias map cannot disambiguate them.
4. Verify that `SELECT count(*) FROM work WHERE agent IS NOT NULL AND agent_type IS NULL` returns zero. Remove the temporary migration settings and start the new processes. Rerunning the migration does not replace recorded bindings. A runtime mapping change blocks work pending review.

The migration preserves run IDs, event cursors and uncertain-dispatch holds. It clears the old deadline message only on unbound work without an overdue pending turn. Leave genuine timeouts and other holds for operator investigation.

## Notification ordering on upgrade

Migration 007 adds a sequence to the notification outbox. Drain pending Slack messages before upgrading if their original order matters. Historical retry timestamps cannot reconstruct that order. The migration takes a table lock, so schedule it outside peak delivery. New messages wait behind earlier retries in the same thread. After six failed attempts the failed notification remains available for investigation and subsequent messages can proceed. Other threads progress independently.

## Conversation evidence on upgrade

Migration 008 adds nullable source run and sequence fields to each turn. It can attribute only the most recent dispatched answer from a legacy conversation's saved cursor. Earlier turns remain readable and their origin stays unknown. A worker must never guess an earlier run ID. A completed session with missing evidence requires operator investigation. The older API ignores the new columns on rollback.

## Switch draft publication to Builder

Before upgrading from v0.0.2, pause new project intake and drain writers, including queued and warming tasks. Reconcile outstanding starts and inspect the remote branches. An older prompt may have asked the writer to push without opening a draft. Do not replay that writer or assume publication succeeded. Keep the writer lease until shutdown and delivery are accounted for.

No schema migration is needed for this change. The new fields live in task evidence JSON. A URL-only record must match a fresh host lookup before the worker pins the draft identity. Missing or conflicting drafts require manual reconciliation. Update the external [Kora Builder instructions and grants](integrations.md#builder-publishes-worker-verifies) alongside the worker. Reduce Git host access on the worker to reads. Keep the existing scoped Kora start, read and terminate permissions.

For the first live check, approve one isolated documentation task. Confirm one Builder-authored draft, a read-only worker, the exact tested diff, a read-only reviewer and a maintainer merge decision. Request a correction and verify the same draft number and a new tested head. Check Slack reports only the verified link.

On rollback, retain the read-only worker credentials. Keep project dispatch paused if the old worker could attempt draft publication. Reconcile existing leases and drafts before enabling a compatible version. Conversation recovery remains independent.

## Diagnose a stalled project

Read the plan status, revision, history, work ID, outstanding writer generation and evidence. Investigate using protected database access. These example queries omit user text and tokens.

```sql
SELECT phase, count(*) FROM plans GROUP BY phase;
SELECT w.id, w.remote_id, w.hold, t.position, t.attempt, t.sent_at
FROM work w JOIN turns t ON t.work_id = w.id
WHERE w.hold IS NOT NULL AND t.reply IS NULL;
SELECT project, branch, generation, plan_id, task FROM writers;
SELECT count(*) FROM outbox WHERE NOT sent AND attempts >= 6;
```

| Condition | Action |
| --- | --- |
| Pending approval | Confirm the submitted tasks, targets and agents. Act against the current revision. |
| Pause or cancel | New scheduling stops. A dispatched remote run can still be active. Stop it in Kora, confirm its terminal state, then check the remote head. |
| Dispatch hold | A short hold during a request is normal. For a persistent hold, match the attempt ID to Kora run history. A missing HTTP response is not proof of absence. Do not start a replacement while execution is uncertain. |
| Failed provider or checks | Investigate the token, grants, agent availability and exact pipeline head. Preserve the original attempts and costs. A blocked plan requires operator intervention. |
| Uncertain draft publication | Search the project for the existing draft by source and target. Verify project ID, source head and base before deciding whether to reuse it. Never open a second draft speculatively. |
| Notification retries exhausted | Check Slack membership, scope, rate limits and token expiry. Compare the logical notification with the thread before manually requeuing it. |

For an abandoned plan, cancel dispatch and keep its history. Resolve active runs, check for unpushed changes and verify the branch before submitting replacement work. This version does not automatically clear an ambiguous writer or transfer a failed plan to another model. Never delete a lease simply because a timeout elapsed.

## Upgrade and rollback

Save the exact chart archive, image digest and configuration. Drain ongoing writes and take a tested database backup. Inspect migrations for compatibility before upgrading. Use `helm history factory -n agents` to find the previous revision and `helm rollback factory REVISION -n agents --wait` for a compatible downgrade. Helm cannot undo database changes. Restore to an isolated database and reconcile external changes before reconnecting if the schema cannot be downgraded.

The Kind CI job exercises a local fixture image, temporary PostgreSQL, API credential rotation during a conversation, a scale change and rollback. Hosted charts, identity integration, live provider billing, database recovery from backup and real repository permissions require environment-specific acceptance.

## Qualification evidence

The [combined main build](https://github.com/favouradesiyan/agent-factory/actions/runs/51097062123) at commit a91345c passed 52 tests plus a conversation restart, simulated project handoff, operator credential rotation and Helm installation, scaling and rollback. The run exercised release packaging locally without publishing artifacts. Use the checks on each proposed release commit for its own decision.

| Component | Baseline | Scope |
| --- | --- | --- |
| API and worker | Python 3.13, FastAPI 0.168.4, psycopg 3.3.10 | Compose and isolated PostgreSQL 17 |
| Cluster | Kind 0.33.0, Kubernetes 1.37.0 | Disposable CI cluster, fixture image and pre-created Secrets |
| Kora | Agent routes at v0.14.0-rc.16 | Recorded event polling and run lifecycle with mock HTTP responses |
| Slack | Events API and chat.postMessage | Synthetic signed events and mocked delivery |
| GitHub.com and GitLab.com | REST and GitLab API v4 | Synthetic repositories, checks, drafts and review evidence |

This evidence qualifies the developer preview for isolated testing. It does not cover a real workspace, model billing, hosted package visibility, production storage or rollback across an incompatible schema. Complete these checks separately before claiming support for a live installation.
