# Contributing

Start with the [open issues](https://github.com/favouradesiyan/agent-factory/issues). Describe the behavior you want, add a failing example and keep the PR focused on one change. Include the steps you ran and their results. Use synthetic fixtures. Leave real hosts, credentials and private run logs out of code and discussions.

## Development checks

Run `make test` for the isolated integration suite. Run `make dev` followed by `make smoke` for the process restart test and `make project` for an approved two-task handoff. Stop the demo with `make down`. Use a Docker Compose v2 installation with support for `up --wait`. These commands work without installing Python on the host.

To exercise draft recovery with disposable Git commits, run `bash tests/github_delivery.sh docker compose exec -T api python` between `make dev` and `make down`. With the project dependencies installed locally, `bash tests/github_delivery.sh python` works without Docker. The test creates two local commits in a temporary repository and uses an in-process GitHub API fixture. It needs no Git host credentials and never pushes.

## Review

- Explain any change to persistence, replay, permissions or external side effects. Include an upgrade and recovery plan for schema changes.
- Keep pull request checks free of secrets. Pin external actions to reviewed commits and avoid granting write access to jobs running contributor code.
- Have a maintainer review changes to workflows, dependencies and authorization before merging. Review the exact revision that passed checks.
- A public issue or label never authorizes an agent to use credentials. A supervised trial uses a fixed, reviewed task on an isolated checkout. Do not point a privileged runner at an untrusted fork.

Report sensitive problems using [the security policy](SECURITY.md).
