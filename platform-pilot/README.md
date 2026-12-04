# MeowAI DevTeam / platform pilot

Isolated, non-production routing prototype. It performs no vendor calls, starts no sessions and writes no task state. Run the checks with the project's Python:

```powershell
cd <project-root>\platform-pilot
C:\Python315\python.exe -B -m unittest -v
```

- Role defaults are business configuration, not permission grants.
- Auto reuses only a compatible, resumable binding for the same project and task. No silent changes to the requested model or effort.
- Unknown, stale and exhausted quotas are not substituted with values. An unapproved gated model is not dispatchable.
- Alerts currently produce transition codes only. Persistent delivery, actual account adapters, wake recovery and lease concurrency are the next integration checks.
