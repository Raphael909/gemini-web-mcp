# Brief: Brain (Gemini Web MCP) — root-cause and fix the client-poisoning failure

You are working on Skyroot. Two codebases:

1. OUR server (the code you may patch): `~/muse-agent/gemini-web-mcp/` — this deployed copy is the source of truth. A fresh clone of the public repo is at `~/muse-agent/brain-fix/gemini-web-mcp-repo/` for diffing only.
2. The library (RESEARCH ONLY — read it, never run it, never modify it): `~/muse-agent/brain-fix/Gemini-API/` checked out at commit 7b66c540, branch feat/live-web-migration-media-tools. This is the fork commit behind upstream PR #387 (HanaokaYuzu/Gemini-API), and it is exactly what our requirements.txt pins and what the production container runs.

## The problem we are facing (observed Dec 28, 2026, ~15:07–15:20 ET)

- `gemini_chat_send` in a fresh session (Neon, high thinking, with a document attached) hung about 424 seconds, then returned: APIError "Couldn't load conversation. (1167)".
- An earlier inline `gemini_chat_send` in another fresh session stalled 219+ seconds and was killed by Sherni.
- After that, `gemini_ask` (Neon Medium, temporary, same document attached) twice returned instantly: "client is not initialized. Call GeminiClient.init() first."
- At the same moments, `gemini_health` reported: mode authenticated, client_initialised true, account_status AVAILABLE. Health and reality disagree.

## What Sherni found (her analysis — verify it, do not just accept it)

- The library's OWN CLI inside the production container works perfectly with the same cookies and the same pinned library code: `gemini-webapi models` answered in ~14s, and `gemini-webapi ask` (Neon, --temporary) returned a full, good answer in ~21s.
- Therefore: library @7b66c540, cookies, and Google's backend are all healthy. The fault is in OUR server layer (server.py): client lifecycle, session handling, or our recovery wrapper.
- Sherni's leading hypotheses, in order:
  1. After a 1167 / stream failure, the shared GeminiClient is closed or de-initialised, but the server's health flag is never updated, and later asks reuse the dead client instead of re-initialising.
  2. The stream-recovery path (read_chat polling) or the 1167 retry path corrupts or closes the shared client.
  3. A failed chat_send poisons the single global client for all other tools (ask included).
  4. The background cookie/auth re-init loop races with request handling.

## Your task

1. Do your OWN analysis as well: read server.py whole, and read the library's client/session code in the research repo to understand the real init/close/retry semantics of this branch (what init does, what closes a client, what 1167 means in this code, what the library itself retries). Compare against how server.py uses it. Sherni's hypotheses are a starting point, not the answer.
2. Write the root cause, with file/line evidence from BOTH codebases, into `~/muse-agent/gemini-web-mcp/REPORT_BRAINFIX.md`.
3. Patch ONLY our server code so the system is robust, specifically:
   - Health must tell the truth: if the client is dead, health says so (track real init state or probe — your call, justify it in the report).
   - A dead/uninitialised client must be safely re-initialised on the next request instead of erroring to the caller.
   - A 1167 or stream failure in one request must not poison later requests.
   - Recovery/retry stays bounded (no hammering Google): keep the existing bounded spirit, no new unbounded loops.
4. Run the project's existing test suite, rebuild the Docker container, and verify live, in this order: gemini_health, gemini_models, one short temporary gemini_ask, one short two-turn chat, and one gemini_ask with the file /app/files/message-bus-design.md attached (it is already in the server files dir). Record results in the report.
5. Hard limits: never print cookie values or any credential. Do not modify the library repo. Do not push anything to GitHub and do not publish anything. Keep changes scoped to this fix; note unrelated issues in the report instead of fixing them.

Deliverable: REPORT_BRAINFIX.md with (a) root cause and evidence, (b) what you changed, file by file, (c) test and live-verification results, (d) anything still open.
