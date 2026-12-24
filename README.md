# Agent Factory

A conversation can outlive the worker that started it. Submit a request, pause the worker, send a follow-up and watch it finish on the same run when the worker returns.

**Developer preview** · Run the local demo in Docker with a deterministic simulated agent. You can also configure Kora, Slack and draft delivery on GitHub.com or GitLab.com. Their contracts are tested with isolated fixtures. Live access, publication and provider billing remain unverified.

## Run the demo

Install Docker with the Compose v2 plugin and Make. From the repository root, run the following commands. The first build downloads public dependencies. No provider credentials or cluster are needed.

```sh
make dev
make smoke
make project
```

Open [the interactive API](http://127.0.0.1:8000/docs). The smoke test stops and restarts the demo worker, so run it when no one else is using the demo. It checks that retries create a single conversation and a single follow-up, then verifies both replies and the run ID after restart.

### Run a project

`make project` submits a simulated two-task plan, approves that exact revision and waits for an API change to pass independent review before a dependent chart task starts. The test checks six role runs and reports simulated draft links. It calls no external service. For a custom plan, use the [project API example](docs/integrations.md#project-configuration).

```mermaid
flowchart TD
    A[Approve tasks] --> B[Plan one task]
    B --> C[Builder pushes and opens draft]
    C --> D[Worker verifies draft and CI]
    D -->|Pass| E[Independent review]
    D -->|Fail| F{Repairs left?}
    E -->|Changes requested| F
    F -->|Yes| I[Builder repairs same draft]
    I --> D
    F -->|No| G[Blocked]
    E -->|Approve| H[Draft ready for maintainer]
    H -->|Release dependent task| B
```

For live projects, [configure Builder and the worker separately](docs/integrations.md#builder-publishes-worker-verifies). Builder owns the branch and draft. The worker uses read-only Git host credentials to verify the change. A maintainer merges.

### Try a conversation

```sh
curl -sS http://127.0.0.1:8000/v1/factory/work \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"request":"Check the build"}'
```

Copy the `work_id` from the receipt into the following commands.

```sh
WORK_ID=replace-with-work-id
URL="http://127.0.0.1:8000/v1/factory/work/$WORK_ID"
curl -sS "$URL/messages" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-2' -d '{"content":"Check the tests too"}'
curl -sS "$URL"
```

A write returns `202` after storage commits. The status changes from `queued` to `idle` when every turn has a reply. Poll the same URL if necessary. Retry with the same key and content to recover the original receipt. Changed content under that key returns `409`. Use a fresh key for new work. Message keys are scoped to their conversation.

| Command | Effect |
| --- | --- |
| `make dev` | Build and start PostgreSQL, apply the schema and start the API and worker. |
| `make test` | Run integration tests with a separate Compose project and test database. |
| `make smoke` | Exercise HTTP retries and a worker restart against the running demo. |
| `make down` | Stop the demo and keep the named data volume for the next start. |

The API is for one trusted local user. It has **no authentication**. Keep the loopback binding and use synthetic data. The demo stores all turns locally. The PostgreSQL password in Compose is for this isolated demo only.

## Where it fits

Agent Factory coordinates tasks and preserves conversations. Configure [Kora](https://github.com/runkora/kora) to run coding agents on Kubernetes and manage model providers. Operators choose the allowed agents and their grants. Maintainers control merges.

- [Architecture](docs/architecture.md)
- [Kora, project API, Slack and Git host configuration](docs/integrations.md)
- [Optional capacity for builders and reviewers](docs/capacity.md)
- [Kubernetes installation and recovery](docs/operations.md)
- [Release checklist](docs/release.md)
- [Optional account-backed execution assessment](docs/account-access.md)
- [Project milestones](https://github.com/favouradesiyan/agent-factory/milestones)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)

Licensed under [Apache 2.0](LICENSE).
