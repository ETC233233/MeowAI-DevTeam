# MeowAI DevTeam for Antigravity

This plugin exposes the MeowAI task tools to an Antigravity model session. The task service and its Python MCP entry point must already be installed locally. Start the service in plugin mode before connecting.

Set the absolute Python executable and MCP entry-point paths. Choose one MeowAI role for this profile and supply its matching member token. Use a member token only. Scope each profile to one role before giving parallel sessions access. Antigravity controls which model a session uses; the MeowAI token identifies the configured platform role.

After setup, verify discovery with the task list tool. Then have the assigned model claim a synthetic task and submit a structured report. Never include local credentials in a prompt or support log.
