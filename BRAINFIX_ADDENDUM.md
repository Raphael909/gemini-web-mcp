# Addendum to BRAINFIX_BRIEF.md — approved by Abe, Dec 28, 2026

Abe has approved: patch the existing server code and make it fault tolerant and self-healing. He also approved allow-listing, for this run: edits in this project, the unittest commands, docker compose, and read access to the library research repo. Those permissions are now in ~/.claude/settings.json.

## Direction (Sherni's recommendation, Abe approved)

1. Keep the library's model: one long-lived client. Do NOT switch to per-request clients in this run.
2. Apply your planned patch from your first run's analysis (you already have it in your run log summary — re-derive from the code as needed):
   - `_client_alive` based on the library's real state (`_running` and `client is not None`).
   - `get_client()` revives a dead client: re-init on the same object first; if that fails, build a new client and rebind stored chats. A revive cooldown (30s) so a down backend is not hammered.
   - One bounded retry on the "not initialized" error for ask/chat paths, with fresh copies of attachments (the library closes them).
   - `gemini_health` reports the truth: real client state plus last client error / last revive error.
   - New unit tests for: dead client revival, the single not-initialized retry, cooldown behaviour, truthful health.
3. Also confirm the two points you left inferred in run 1, now that you can read the fork repo: the `@running` decorator's close-on-retry-exhaustion behaviour in `src/gemini_webapi/utils/decorators.py`, and where 1167 comes from (`error_handling.py`). Record what you find in the report, and adjust the patch if the facts differ from your inference.
4. Run the full existing test suite plus your new tests. Rebuild and restart with docker compose. Confirm the container is up (`docker compose ps`, and `docker compose logs` tail showing a clean start and successful client init).
5. Record in REPORT_BRAINFIX.md: the time the first client init took after the rebuild (from container log timestamps — this is the cold-init measurement Sherni needs for a later per-request-client decision).
6. Live MCP verification (health/models/ask/chat/attachment ask) will be done by Sherni herself after your run, as an independent check. Leave a short "For Sherni to verify" checklist at the end of the report.

Hard limits unchanged: patch only our server code; library repo is research only; never print cookie values; no GitHub push, nothing published.
