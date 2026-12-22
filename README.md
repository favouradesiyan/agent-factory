# Agent Factory

A conversation can outlive the agent that started it. Agent Factory keeps a durable record of requests, replies and decisions so a team can pick up work after a worker restarts or a coding session ends.

**Early development.** The [first demo](https://github.com/favouradesiyan/agent-factory/milestone/2) targets a local conversation with a simulated agent. See the [roadmap](https://github.com/favouradesiyan/agent-factory/milestones) for the planned Kora, Slack, GitHub and GitLab integrations.

## Where it fits

Agent Factory will coordinate tasks and preserve conversations. [Kora](https://github.com/runkora/kora) will run coding agents on Kubernetes and manage model providers. Operators choose the allowed agents and their grants. Maintainers control merges.

- [Architecture](docs/architecture.md)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)

Licensed under [Apache 2.0](LICENSE).
