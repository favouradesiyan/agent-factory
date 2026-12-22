# Security

Agent Factory is in early development. The local demo assumes one trusted developer. The default simulator has no authentication. For networked installs require a strong operator token, TLS and restricted network access. See [integration boundaries](docs/integrations.md#trust-boundary). Keep it on loopback, use disposable data and keep real credentials out of its environment. The worker should never have a Docker socket or a host checkout mounted.

## Reporting a vulnerability

Use GitHub's **Report a vulnerability** control in the Security tab when available. If private reporting is unavailable, open a public issue asking the maintainer for a private contact channel. Omit exploit details, personal data, logs and credentials from that request.

In private, include the affected revision, the impact, a minimal reproduction with synthetic inputs and any suggested mitigation.
