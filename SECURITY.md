# Security Policy

## Scope

MeowAI DevTeam is a local-first development workbench that coordinates AI client sessions, task records, MCP bindings, local workspaces and Git-based verification. Security reports are especially relevant to:

- Authentication, authorization and Owner/member permission boundaries.
- MCP binding credentials, token storage, revocation and session identity.
- Task dispatch, execution reports, replay, duplicate requests and lease handling.
- Git Worktree isolation and repository/path validation.
- Local HTTP services, browser sessions and unintended network exposure.
- Secret handling in logs, reports, configuration and generated artifacts.
- Unsafe command execution or untrusted Agent output crossing a trust boundary.

## Reporting a vulnerability

Please do not publish exploitable vulnerability details in a public issue.

Use GitHub's **Report a vulnerability** / private vulnerability reporting feature for this repository if it is enabled. If private reporting is unavailable, contact the repository maintainer through the GitHub profile and request a private disclosure channel before sending technical details.

A useful report includes:

1. A concise description and potential impact.
2. Affected version, commit or configuration.
3. Reproduction steps or a minimal proof of concept.
4. Any relevant logs with tokens, personal data and private repository information removed.
5. Suggested mitigation, if known.

Please do not include API keys, OAuth tokens, passwords, session cookies, private keys, live login URLs or unredacted user data.

## Response expectations

This project is maintained by a small team. We will make a best-effort attempt to acknowledge and investigate reports, but no fixed response or remediation SLA is currently promised. Please allow maintainers reasonable time to assess and prepare a fix before public disclosure.

## Safe testing

Only test systems and accounts you own or have explicit permission to assess. Do not access other users' data, disrupt services, exfiltrate credentials or perform destructive testing against production environments.
