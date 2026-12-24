# Integration guide

The default Compose configuration enables only the simulator. Run `make dev`, `make test`, `make smoke` and `make project` before configuring external systems. The tests use synthetic data. The Git hosts, Slack, Kora and model access have no live acceptance claim.

## Trust boundary

Run one installation per trust domain. There is **one operator credential** for the whole API. Anyone with that token can see all conversations and approve all plans. Do not give it to agents, browsers on shared devices or Slack users. Set a nonempty `FACTORY_TOKEN` before allowing any network access. Use HTTPS. Only the signed Slack callback belongs on a public route. Protect every other path at ingress and restrict egress from both deployments. Work items contain raw user text and model output. Define retention, encrypted backups and logging rules before collecting sensitive information.

The default demo binds to loopback with no token. Configuring agents or Slack without a factory token closes the work API. The chart requires an API token. Outside the local demo, provision distinct API, worker and migration database users with appropriate grants. Neither runtime needs schema ownership.

| Setting | Process | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | Each process | PostgreSQL DSN. Provide separately via secrets. |
| `FACTORY_TOKEN` | API | Single operator bearer token. |
| `KORA_AGENTS` | Both | JSON map from allowed aliases to active Kora agent type IDs. |
| `KORA_READER` | Both | Read-only chat alias. Use `reader` explicitly for Slack. Without a reader Slack uses the simulator. |
| `KORA_URL`, `KORA_TOKEN` | Worker | HTTPS service prefix immediately before `/api/v1/runs` and a scoped tenant access token. |
| `FACTORY_ROLES`, `FACTORY_PROJECTS` | Both | Role and repository allowlists. Examples below. |
| `FORGE_TOKEN_WEB` | Worker | Read-only Git host API credential for alias `web`. Use uppercase and replace hyphens with underscores. Never configure aliases that normalize to the same name. |
| `SLACK_SIGNING_SECRET` | API | Verifies requests against the raw body and timestamp. |
| `SLACK_BOT_TOKEN` | Worker | Posts replies to approved threads. |
| `SLACK_ALLOW` | Both | Comma-separated exact `team/channel/user` entries. Empty denies everyone. |

Use a secret manager for credentials. Supply non-secret maps through deployment configuration. Do not check a live .env file into Git.

## Kora

The client targets the [Kora agent routes](https://github.com/runkora/kora/blob/v0.14.0-rc.16/backend/internal/agents/server.go) inspected at `v0.14.0-rc.16`. Verify the routes and credentials on the version you install. The compatibility example in `examples/kora` is applied separately by the Kora operator. It is unnecessary for installations that already have an appropriate provider. The factory never needs provider keys.

1. Create an isolated tenant. Configure a read-only chat agent with its own model, quota and repository scopes. Grant the factory only the Kora operations needed for starting and continuing runs, reading status and reading recorded events. For plan writers, grant permission to terminate the specific run.
2. Populate `KORA_AGENTS`, `KORA_READER`, the API operator token and the worker endpoint and token. To select Kora for a single request include `"agent":"reader"` in the work body. Omission uses the simulator.
3. Confirm a reply and follow-up with a disposable project. Check that prohibited tools fail. For projects configure separate planner, writer and reviewer agents. Their Kora grants must enforce read-only review and writer isolation. Distinct agent IDs alone cannot guarantee different underlying models.
4. Apply provider spend limits in Kora. The factory separately limits reserved role runs, concurrent tasks, per-task repairs and project duration. After a plan writer returns its answer and becomes idle, the coordinator requests termination and checks the same run again before inspecting its branch. A natural completion also qualifies. An unexpected termination or uncertain shutdown blocks the task. Ordinary chat sessions remain available for follow-ups. An answer alone never establishes that a writer stopped.

The worker explicitly requests JSON pages of recorded events by sequence number. Kora otherwise opens an event stream. After a timeout it polls from the saved cursor. Sequence numbers may be sparse. This path does not require a tenant-wide event stream. It ignores partial answers, thinking and tool payloads. On follow-up the worker checks the Kora run ID and agent type. A completed chat can start a successor using a JSON excerpt of the previous exchange, bounded to 4,000 characters. Each reply records its source run and event sequence. Missing or inconsistent evidence blocks a successor. An access denial creates a hold without forwarding the provider response. Use one controller per run. The worker stores an attempt ID before each send. A lost response leaves a reconciliation hold. See [recovery](operations.md).

## Project configuration

These example maps are synthetic. The worker uses the GitHub.com or GitLab.com REST API for independent read-only verification. Builder receives its own access through Kora. Protect default branches and CI secrets at the Git host.

```json
{
  "KORA_AGENTS": {"reader": "type-1", "planner": "type-2", "builder": "type-3", "reviewer": "type-4"},
  "FACTORY_ROLES": {"planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"]},
  "FACTORY_PROJECTS": {
    "web": {"provider": "github", "path": "example/web", "id": 101, "base": "main", "checks": ["unit"]},
    "ops": {"provider": "gitlab", "path": "example/platform/ops", "id": 102, "base": "main", "checks": ["lint"]}
  }
}
```

Serialize each inner map as a separate environment value. GitHub checks are Check Runs. GitLab checks are jobs from the latest pipeline on the specified branch and SHA. Configure trusted, unique check names and restrict who can emit them. Missing or duplicate results wait. The GitHub adapter reads up to 1,000 check runs, waits on inconsistent pages and checks the branch again before accepting success. GitLab projects with more than 100 jobs need separate qualification. Review-bot comments are advisory only. The coordinator never interprets a public comment as permission to modify a repository.

Submit a plan with `POST /v1/factory/plans` and a fresh `Idempotency-Key`.

```json
{
  "runtime": "simulated",
  "tasks": [
    {"id": "endpoint", "project": "web", "request": "Expose a readiness check"},
    {"id": "probe", "project": "ops", "request": "Configure readiness probes", "needs": ["endpoint"]}
  ],
  "planner": "planner",
  "implementer": "builder",
  "reviewer": "reviewer",
  "max_runs": 12,
  "parallelism": 2,
  "max_repairs": 1,
  "timeout_minutes": 30
}
```

Read the returned `status_url`. Review the tasks and role choices before posting `{"action":"approve","revision":1}` to its `/decisions` suffix. Pause, resume and cancel use the same endpoint and current revision. Decisions change the revision. A stale revision returns 409. A plan is immutable. Cancel and resubmit under a fresh request key for changed requirements once outstanding writers have stopped.

Selecting `kora` permits repository writes after approval. A task creates its own branch. Each dependent receives the reviewed prerequisite branches, commits and draft links. Within one repository it starts from the last prerequisite in dependency order and targets that branch with a stacked draft. For parallel prerequisites, include all their reviewed commits in the new branch. The worker verifies ancestry using GitHub compare or GitLab merge base and blocks a moved or missing prerequisite. Keep prerequisite branches available until review finishes. Across repositories the agent receives the reference data while starting from its own configured base. Coordinate deployment order separately. All merges remain manual. Each recorded review applies only to its observed base and head. Recheck both and CI before merging, including after the factory has finished.

### Builder publishes, worker verifies

A plan grants Builder one source branch and a pinned starting commit. The worker allocates the name and holds the writer lease. It never creates a remote branch, opens a PR or MR, edits a draft or merges. Only a maintainer decides whether to merge.

**Configure two separate identities**

- Give the worker a read-only `FORGE_TOKEN_<ALIAS>` scoped to the configured repository. On GitHub.com, use read access to metadata, contents, [pull requests](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests) and [checks](https://docs.github.com/en/rest/checks/runs#list-check-runs-for-a-git-reference). On GitLab.com, use a project-scoped identity with `read_api` and permission to read the repository, merge requests, pipelines and jobs. Verify actual access against an isolated project. Keep Kora run control separate.
- Give Builder its own restricted Kora tools and repository credentials for pushing its assigned branch and creating a draft. Enforce branch protection, prohibit force pushes, disable merge privileges and isolate untrusted CI from secrets. Prompts alone cannot enforce permissions. Keep Reader, Planner and Reviewer read-only. Never share Builder credentials with the worker or put secrets in a task, remote URL or reply.

**Kora Builder instructions**

Use the same publication capability for a direct Kora run and a Factory plan. A direct run follows its own authorized branch policy. For a plan, use only the assigned provider, repository, source, effective target and pinned SHAs. Never substitute a fixed project or default branch. Check the target and starting commit. If the initial source already exists unexpectedly, stop for reconciliation.

1. Create the initial branch at the assigned start commit. Implement the acceptance criteria, run checks, commit and push. Open exactly one draft against the assigned target with a task-specific title, change summary and test results. Use an authorized Builder-side draft tool on GitHub. GitLab can create a draft on the initial push with [push options](https://docs.gitlab.com/topics/git/commit/#push-options-for-merge-requests). Use validated branch names and pass arguments directly, without evaluating any task text as shell code.
2. Return the branch, target, head SHA, tests and draft URL when available. If the push or publication response is lost, report uncertainty. Do not retry publication. The worker trusts only the configured host and never follows a supplied URL.
3. For repairs, verify the existing draft and previous head, then extend that commit and push only to the assigned branch. Never replace the draft, rewrite history, mark it ready, merge or enable auto-merge.

**Verification**

After confirmed writer shutdown, the worker reads the exact open draft and verifies project IDs on both sides, branches, head, pinned target and commit ancestry. It stores the canonical URL in `evidence.draft` and the provider, numeric project ID, PR number or MR IID and URL in `evidence.draft_ref`. Initial discovery permits three reads across scheduler ticks, within the plan deadline. Conflicting or changed evidence blocks the plan. Checks and independent review must cover the new head after each repair.

Exact branch pipelines take precedence on GitLab. If absent, the worker looks up the verified MR's current pipeline and checks its membership in [that MR's pipeline list](https://docs.gitlab.com/api/merge_requests/#list-merge-request-pipelines). A detached head ref must test the source SHA. For a [merged result](https://docs.gitlab.com/ci/pipelines/merged_results_pipelines/), the synthetic merge commit must have exactly the pinned target and source as its two parents, in that order. Jobs must reference the tested SHA. The worker records the pipeline ID, ref and SHA in `evidence.pipeline`. Unsupported refs, changed associations and unverifiable parents block delivery. A missing pipeline or incomplete required jobs remain pending within the deadline. Validate the project's actual pipeline ref format and permissions before rollout.

### Choose roles per task

The optional `roles` object on a task accepts any combination of `planner`, `implementer` and `reviewer` aliases. Omitted roles inherit the plan defaults. Omit the entire object to inherit all three. An empty object is invalid. This works through the plan API and Slack's explicit `plan` command. A model responding to `brief` can only propose tasks and dependencies. A proposal that tries to select its own executors is rejected.

For example, add `specialist` and `auditor` to `KORA_AGENTS` using distinct versioned agent type IDs. In `FACTORY_ROLES`, add `specialist` to the implementer list and `auditor` to the reviewer list. Keep the default grants. Submit this plan after reviewing the targets and credentials.

```json
{
  "runtime": "kora",
  "max_cost_cents": 1200,
  "tasks": [
    {"id": "endpoint", "project": "web", "request": "Expose a readiness check"},
    {
      "id": "probe",
      "project": "ops",
      "request": "Configure readiness probes",
      "needs": ["endpoint"],
      "roles": {"implementer": "specialist", "reviewer": "auditor"}
    }
  ]
}
```

The first task uses the plan defaults. The second keeps the same planner, sends implementation and any repairs to `specialist`, and records the review by `auditor`. The USD 12 plan cap covers all tasks and repairs together. Kora supplies the per-run limits at dispatch. Infrastructure costs require a separate operator limit.

- Review `policy.task_roles` for the effective assignments, `policy.agents` for the pinned IDs, and `policy.capacity` for any required profiles. Slack shows the assignments, wait limits and shared budget or absence of a cap. Oversized plans require API approval.
- Every alias, including the defaults, must be granted its role. Reviewers must use different aliases and Kora IDs from all planners and implementers across this plan. A reviewer can review several tasks. Keep the corresponding Kora permissions read-only.
- Changes to selected agent IDs, role grants or capacity bindings can block approval, resume or dispatch. Reconcile writers before resubmitting a corrected plan under a fresh request key. No automatic provider substitution occurs.

No migration is needed for task roles. Plans without overrides retain the existing policy shape. Upgrade all workers and the API before submitting overrides. Drain or cancel routed plans and reconcile active writers before rolling back to versions that cannot parse task roles.

### Optional runtime readiness

An operator can [bind a capacity profile](capacity.md) to implementer or reviewer aliases.
The approval shows the profile, revision and maximum wait. Without a binding the worker
uses the existing dispatch path. A new profile requires a new approved plan.

### Optional Kora plan budget

For an approved project, include `"max_cost_cents": 500` in the JSON plan via the API or Slack's `plan` command. This allows up to USD 5.00 in reservations for plan runs. The approval summary includes the cap. Omit it to preserve existing behavior. This setting covers planner, implementer and reviewer runs, including repairs. A simulated plan spends nothing. Standalone chats and planning a brief before approval are outside the project budget.

Grant the worker read access to `GET /api/v1/agent-types/{id}` and set a positive `budget.per_run_limit_usd` in Kora for every participating role. The worker checks that field against the approved agent identity before starting each run. It rounds the entire per-run maximum up to the next cent and records it under a plan lock before dispatch. Missing or zero limits, unreadable grants and insufficient remaining funds block dispatch. A failed or uncertain start keeps its reservation. Use `reserved_cost_cents` and the `cost_reserved` history entries to audit the plan across worker restarts.

This is a conservative admission check. Kora must enforce the underlying limits and actual billing can differ from the reserved amount. Keep provider limits in place and avoid policy changes during execution. Verify the applicable billing mechanism on your installation before authorizing paid runs.

## Slack

Subscribe the app to `app_mention` and `message.im`. Add `message.channels` or `message.groups` for unmentioned replies in the corresponding channel types. Grant matching history scopes, `app_mentions:read`, `im:history` and `chat:write` as appropriate. Invite the bot only to approved channels. Set the URL to `/hooks/slack/events`. Disable competing Kora Slack triggers for those events.

- An allowed mention or DM starts a conversation. Reply in its original thread without another mention. Send `status` for pending turns.
- Send `edit web Cover the timeout case` to propose one task. This selects the simulator without agent bindings and Kora when agents are configured. The proposal shows the runtime, tasks and limits before approval.
- With a read-only Kora planner, send `brief web,ops Add a readiness endpoint and configure its probe`. The planner proposes a dependency graph. The service validates the result and rejects additional repositories, unknown dependencies, cycles or extra fields. No writer starts until the owner approves. A long plan requires review through the private API.
- To start a project, send `plan ` followed by a plain JSON plan as a single message. A minimal example is `plan {"tasks":[{"id":"demo","project":"web","request":"Check startup"}]}`. Avoid Slack rich formatting. Review the posted request before replying `approve 1`. Send `status`, `pause 2`, `resume 3` or `cancel 4` using the actual revision.
- Only the original sender in the same workspace, channel and root thread may steer the conversation. Channel membership still controls who can read a response. Everyone on the allowlist can submit plans for the configured project set. Use separate deployments for different project permissions.

Slack input deduplication and delivery retries use PostgreSQL. The outbox is at-least-once. A crash after Slack accepts a message can result in a duplicate notification. Keep responses suitable for the entire channel.
