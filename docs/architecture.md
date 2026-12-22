# Architecture

The first deliverable exercises a complete conversation with no model account or cluster. One work ID identifies a conversation. Its messages have stable, ordered turn numbers. The worker can restart independently of the API.

```mermaid
flowchart TD
    Client -->|Submit or reply| API[FastAPI]
    Client -->|Read status| API
    API -->|Persist turns| DB[(PostgreSQL)]
    DB -->|Pending turn| Worker
    Worker -->|Record reply| DB
    Worker --> Fake[Simulated agent]
    Worker -.->|Planned| Kora
    Kora --> Agent[Sandboxed execution]
    Kora --> Gateway[Inference gateway]
```

## Responsibility boundaries

| Component | Responsibility |
| --- | --- |
| API | Validate requests, acknowledge durable writes and return the conversation. |
| PostgreSQL | Hold work IDs, request keys, turns and results across restarts. |
| Worker | Select the next eligible turn and record the reply. The simulator is deterministic and has no external side effects. |
| Kora, planned | Own agent execution, sandbox lifetime, harness configuration, model access and provider credentials. |
| Future adapters | Map authenticated Slack threads and repository events to authorized work. Correlate checks and independent reviews with the exact commit under review. |

## Integration constraints

The service will select an approved Kora agent by role. An operator configures a compatible model endpoint in Kora using [InferenceProvider](https://github.com/runkora/kora/blob/v0.14.0-rc.16/docs/guides/register-inference-provider.md). See [the example](../examples/kora/openai-compatible.yaml). The factory needs no model SDK or provider API key for this path.

Real remote dispatch needs a different recovery boundary from a simulated turn. Before starting an external run, commit an attempt ID. Record the runtime run ID after dispatch. If the response is lost, reconcile the original attempt before starting another writer. An expired lease alone cannot establish that an agent stopped. An idle or completed session alone cannot establish that a code change passed review.

Persist the approved plan, latest verified head and unresolved findings before handing off an expired session. Recheck authorization on subsequent instructions. Keep independent review and human merge decisions separate from runtime status.
