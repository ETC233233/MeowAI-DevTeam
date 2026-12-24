# Contributing to MeowAI DevTeam

Thank you for your interest in improving MeowAI.

MeowAI is an early-stage, local-first Windows development workbench. Contributions should improve correctness, safety, operability or the experience of developers coordinating multiple AI clients.

## Before starting

1. Read [README.md](README.md) for the project's scope and current capability status.
2. Read [ARCHITECTURE.md](ARCHITECTURE.md) and [AGENTS.md](AGENTS.md) before changing task, identity, permission or execution flows.
3. Check [docs/RELEASE.md](docs/RELEASE.md) for known gaps and acceptance criteria.
4. Search existing Issues and discussions before opening a new proposal.

For substantial changes, open an issue first to discuss the problem, proposed behavior, compatibility impact and acceptance criteria.

## Development environment

- Windows 10 / Windows 11
- Python 3.11+
- Git

Create a virtual environment and install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-mcp.txt
```

Run the test suite:

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

Some tests start local services or MCP subprocesses. Check their instructions and ensure they do not conflict with an existing MeowAI instance or its data directory.

## Engineering expectations

- Keep changes scoped and explain why they are needed.
- Preserve the distinction between task creation, dispatch, execution, verification, review, approval and Git merge.
- Do not weaken Owner approval, member identity checks, quota gates or worktree isolation for convenience.
- Treat UNKNOWN, STALE, expired or ambiguous state conservatively.
- Do not treat synthetic-client tests as proof of real vendor-client behavior.
- Add or update tests for changed behavior, especially authorization, replay, duplicate reports, recovery and failure paths.
- Document configuration changes and migration requirements.
- Never commit credentials, local databases, private logs, personal data or machine-specific paths.

## Pull request checklist

A useful pull request should include:

- The problem being solved and the intended behavior.
- A concise summary of changed components.
- Tests run and their actual results.
- Whether evidence comes from unit tests, synthetic clients, real clients or a real project workflow.
- Compatibility or migration risks.
- Screenshots or sanitized logs when they materially help review.

Do not claim a feature is complete when only its interface, mock or offline path has been implemented.

## License

Unless a file or component states otherwise, original MeowAI DevTeam source code and project documentation are licensed under the [Apache License 2.0](LICENSE). Contributions intentionally submitted for inclusion are offered under Apache-2.0, subject to any separate written agreement. Third-party dependencies and external client software remain under their respective licenses and terms. Please preserve existing copyright and attribution notices and identify any third-party code included in a contribution.
