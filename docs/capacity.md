# Optional capacity for plan roles

Use this when a runtime must prepare a model before accepting a new run. Only approved Kora implementation, repair and review work participates. Planning, standalone chat, simulated work and aliases without a binding use the existing path. No scaling API, deployment controller or capacity server ships in the coordinator.

## Configure one installation

Leave `CAPACITY_PROFILES` unset or set it to `{}` to keep readiness disabled. Supply the same JSON string to the API and all workers via the existing ConfigMap. This example assumes the role allowlists already grant these aliases.

```json
{
  "builder": {"profile": "build-v1", "revision": "r1", "max_wait_seconds": 600},
  "reviewer": {"profile": "review-v1", "revision": "r3", "max_wait_seconds": 300}
}
```

Use lowercase identifiers beginning with a letter and containing at most 63 letters, digits, hyphens or underscores. Wait limits are integers from 1 to 3600 seconds, further limited by the original plan deadline. Use opaque public-safe names. The plan API and Slack approval expose these values. Users cannot pass capacity settings in tasks or choose a service URL.

Set the following only on the worker, using the worker Secret for the credential.

| Setting | Example or purpose |
| --- | --- |
| `CAPACITY_URL` | One trusted HTTPS origin such as `https://capacity.example.invalid`. No path prefix, embedded credentials, query or fragment. |
| `CAPACITY_TOKEN` | Dedicated bearer token authorized only to manage this installation's leases. |

Restrict worker egress to trusted services. Never reuse the operator or runtime tokens. Do not rotate the origin while work is active. Keep profile revisions and runtime identities immutable at the server. A coordinator cannot detect a server silently repointing the same ID to another model.

## v1 service contract

Each consumer has a random UUID. Several consumers may share a profile. The service must authenticate each operation, isolate callers, enforce admission quotas, expire abandoned leases and prevent stale requests from resurrecting released IDs. A release only removes the caller's demand. Never terminate an agent or another consumer's workload on DELETE.

| Operation | Required behavior |
| --- | --- |
| `PUT /v1/leases/{id}` | Acquire or renew with `{"profile":"build-v1","revision":"r1","ttl_seconds":180}`. Same ID and profile is idempotent. Reject changed bindings with HTTP 409. |
| `GET /v1/leases/{id}` | Read current evidence without renewing the lease. |
| `DELETE /v1/leases/{id}` | Release idempotently. HTTP 200, 204, 404 and 410 finish cleanup. |

PUT and GET return HTTP 200, 201 or 202 with a complete JSON object. Include only these fields. Use an absolute UTC expiry from a synchronized clock.

```json
{"state":"warming","profile":"build-v1","revision":"r1","expires_at":"2030-01-01T00:03:00Z","retry_after_seconds":5}
```

- Return `queued` or `warming` until the precise profile revision can serve a request. A listening port is insufficient. Return `ready` only after a real readiness check. Terminal results are `expired`, `failed` and `cancelled`.
- Retry hints range from 1 to 30 seconds. The coordinator polls pending work within 10 seconds and targets renewal every 45 seconds. Keep at least 15 seconds of validity in each response. Reject redirects. Transport failures, HTTP 408, 429 and server errors have a bounded retry allowance. Never echo a provider body into user-facing errors.
- The coordinator sends no source code, repository paths, user identity or task prompts to the lease service. Use short responses. Enforce absolute allocation limits and cost controls there. The plan's run budget covers runtime reservations only.

## Lifecycle and recovery

The scheduler creates a work item once. Before allocating capacity, the worker checks the current approved policy and reserves the configured run cost. A polling cycle never consumes another run. A reservation remains accounted for after a timeout or cancellation. An increased or decreased per-run grant requires reconciliation. An initial failed warm-up is a hold, not a repair or a successful agent reply.

The worker records a lease ID before contacting the server. Lease calls use short claims outside SQL transactions. A replacement worker can retry the same ID after a claim expires. The worker rechecks source evidence on readiness and locks the current plan and work for the dispatch decision. Unknown agent starts retain the existing reconciliation hold. Never replay an uncertain start based on lease state alone.

Pausing or cancelling before dispatch invalidates waiting evidence. Resume can acquire a fresh lease for the original work item. An already running role keeps demand during a pause until the plan deadline. Active writer capacity is separate from branch ownership. Normally the coordinator releases the builder after it confirms shutdown and moves to branch checks. Reviews and repairs get their own leases. Cleanup is asynchronous. An unresolved running job, a lost renewal or failed cleanup generates a `capacity_unconfirmed` history event. Inspect the remote run and service, then follow [operations](operations.md). Remote TTL bounds stale demand. Expiry never proves a writer stopped.

Slack owners can request `status` in the original thread. Use the private plan API for the full policy and capacity history. To investigate without displaying task text or credentials:

```sql
SELECT w.owner_plan, w.id AS work_id, l.lease_id, l.state, l.due,
       l.deadline, l.expires_at, l.failures
FROM capacity_leases l JOIN work w ON w.id=l.work_id
ORDER BY l.due;
```

## Upgrade and rollback

1. Back up the database. Apply additive migration 009 and grant the API and worker their normal table permissions. Upgrade all processes with profiles disabled. Verify existing plans and simulated work.
2. Deploy the service independently. Verify its authentication, expiry, idempotency and failure responses. Configure the worker first. Drain affected plans before changing aliases. Enable one profile consistently across processes and approve a fresh plan. Legacy plans without bindings continue unchanged while no binding is added to their aliases. A changed policy blocks pending work and requires a new approval.
3. To roll back, close intake, reconcile outstanding attempts and drain all affected work and lease releases before removing settings. Never roll back to a worker that does not enforce approvals for the new profiles while gated work can still execute. Keep the additive table. Inspect held writers, restore the previous configuration and verify ordinary chat before reopening intake.
