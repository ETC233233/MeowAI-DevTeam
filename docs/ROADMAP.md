# MeowAI DevTeam Roadmap

This roadmap describes engineering priorities, not delivery promises. A capability should be called complete only when its implementation and the relevant acceptance evidence are available.

## 1. Reliable real-client dispatch

- Verify the complete path from task creation and authorization to dispatch, execution and report receipt.
- Bind each report to the intended task, attempt, client, model and session.
- Reject stale, expired, duplicate or wrong-session reports.
- Preserve evidence when dispatch outcome is ambiguous; do not blindly retry.

## 2. Independent verification and review

- Verify the exact candidate commit SHA in an isolated worktree.
- Keep test results, review results and Owner approval as separate states.
- Ensure the reviewer is independent from the executor.
- Preserve rejected evidence and require a new candidate SHA for rework.

## 3. Recovery and idempotency

- Exercise client disconnects, service restarts, expired leases and delayed messages.
- Prevent duplicate execution after ambiguous timeouts.
- Make cancellation and workspace release depend on trustworthy stop evidence.
- Keep a complete audit trail across retries.

## 4. Quota and budget correctness

- Display data source, account identity, shared-pool relationships and sample time.
- Treat UNKNOWN, STALE and EXHAUSTED states as unavailable for dispatch.
- Re-read the target client before dispatch.
- Avoid presenting estimates or cached values as live quota.

## 5. Security and operational hardening

- Continue testing Owner/member authorization boundaries.
- Review local service exposure, token lifecycle and secret redaction.
- Validate repository paths and worktree boundaries.
- Keep destructive operations, publishing and Git integration under human control.

## 6. External developer experience

- Complete the license decision after reviewing code provenance and dependencies.
- Improve installation, configuration, upgrade and diagnostic documentation.
- Provide reproducible demo workflows and sanitized evidence.
- Establish a sustainable issue, review and release process.

## Current limitations

The current public documentation describes an early development version. Full unattended real-client dispatch, automatic rework and end-to-end independent review are not claimed as generally production-ready. See [docs/RELEASE.md](RELEASE.md) for the dated acceptance record and [README.md](../README.md) for the capability status table.
