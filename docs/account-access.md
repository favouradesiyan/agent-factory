# Optional account-backed execution

**Decision for this version** — Leave subscription-backed execution disabled. No route accepts a login file, OAuth token or interactive account. A runtime protocol by itself does not establish billing eligibility. Kora owns inference in the supported design.

## Isolated evaluation

The CI suite exercises agent selection, missing authorization, lost responses and stopped-writer behavior against fixtures. It cannot establish a particular user's subscription access, rate limits, renewal or permission to automate a provider.

Any future trial requires an eligible individual account and a private, disposable workspace under one operator. Review [Codex authentication](https://developers.openai.com/codex/auth/), [non-interactive guidance](https://developers.openai.com/codex/noninteractive/) and [Claude Code credential rules](https://code.claude.com/docs/en/legal-and-compliance) for the specific deployment before starting. Do not conduct an account-backed trial on this public repository, a pull request runner or a shared worker.

| Capability | Evidence needed before enabling |
| --- | --- |
| Eligibility | Native client and account plan explicitly permit the intended unattended use. |
| Isolation | Only the operator controls the runner. Other users and untrusted code cannot retrieve cached credentials. |
| Attribution | The provider confirms the account and usage source for a harmless read-only request. No silent API billing fallback. |
| Continuity | Verify a session refresh, laptop-off operation, rate limits and cancellation on the authorized host. |
| Revocation | Remove the credential and demonstrate subsequent attempts stop before dispatch. |
| Auditing | Capture only redacted outcomes and costs. Record the identity and authorization used. |

Until all gates pass, keep the experiment separate from the service and use approved provider access through Kora. No subscription access is required to run the demo.
