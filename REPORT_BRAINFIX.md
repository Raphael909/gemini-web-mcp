# REPORT_BRAINFIX — Brain (Gemini Web MCP) client poisoning: root cause and fix

Run 3 (apply run), 2026-12-28. Scope: `server.py` and one new test file. Nothing changed in the library research repo.
Nothing pushed or published. No cookie values printed or logged.

> Note on inputs: this run could not open `~/muse-agent/brain-fix/claude-run2.log` (it is outside the directories
> this session may read). The patch follows the design as written in `BRAINFIX_ADDENDUM.md` (the Abe-approved copy of
> the run-2 plan). I re-checked the two facts run 1 left inferred against the fork source (see 1.2), without redoing
> the whole analysis.

## 1. Root cause

### 1.1 The chain (library @7b66c540 + our server.py, before this fix)

1. **A failing call closes the shared client.** The library's `@running` decorator wraps `_generate`
   (`client.py:2823`, `@running(retry=5)`). If an error is retryable it closes the client and retries with linear
   backoff (5, 10, 15, 20, 25 s). When the retries run out, or the error can't be retried, it runs
   **`await client.close()` and re-raises** (`utils/decorators.py:378`; async-generator path `:344`).
   `close()` sets `_running = False` and `client = None` (`client.py:905-935`).
2. **1167 is a retryable APIError, which explains the long hang.** 1167 is not defined anywhere in the library. It is
   Google's own BardErrorInfo code. `_handle_frame_error` (`utils/error_handling.py:182-233`) pulls the code and the
   user-visible message out of the frame ("Couldn't load conversation.") and raises a plain `APIError` (`:233`).
   `APIError.retryable` defaults to `True` (`exceptions.py:17-22`), and the message has no 4xx and doesn't start with
   "Invalid ", so `_is_running_retryable` returns True (`decorators.py:137-176`). That means 6 attempts plus 75 s of
   backoff sleeps: this matches the observed ~424 s hang ending in 1167. The client is closed at the end.
3. **Attachments then fail instantly.** `generate_content` uploads files **before** it reaches the `@running`
   method: `upload_file(file, client=self._live_client, ...)` (`client.py:2566-2580`). `_live_client` raises
   `APIError("Invalid request: client is not initialized. Call GeminiClient.init() first.")` when `self.client is None`
   (`client.py:610-613`). Nothing on that path re-inits. That is exactly the instant failure Sherni saw on
   `gemini_ask` with the document attached. (Without files, `@running`'s `_init_client` (`decorators.py:247`) would
   quietly re-init on the next call, which is why the bug looked intermittent.)
4. **Our server never noticed.** The old `get_client()` returned `_client` whenever the object was not `None`. It
   never checked whether the library still considered the client running. The old `gemini_health` reported
   `client_initialised=True` whenever `get_client()` returned. So health showed "authenticated / initialised /
   AVAILABLE" while every attachment request failed.

### 1.2 Checks against Sherni's hypotheses

| Hypothesis | Verdict |
|---|---|
| 1. Client closed after 1167; health flag never updated; dead client reused | **Confirmed.** This is the root cause (1.1). |
| 2. Our stream recovery (`read_chat` polling) corrupts or closes the client | **Not the closer.** Recovery only calls `read_chat`, and only for the "stream ended before the turn completed" error. The close comes from the library's `@running`. |
| 3. A failed chat_send poisons the single global client for all tools | **Confirmed as a result of 1.** One `GeminiClient` is shared, so a close caused by chat_send breaks the next `gemini_ask` with files. |
| 4. Background re-init loop races with requests | **Not found.** Our server has no background re-init loop. The library's auto-refresh and activity tasks are cancelled by `close()`. |

The two points the addendum asked to confirm from the fork source:
- `@running` closes on exhaustion and on non-retryable errors: **confirmed** (`decorators.py:378`, `:344`; it also
  closes before each retry at `:368` / `:334`).
- Where 1167 comes from: **confirmed**. It is a Google BardErrorInfo code, surfaced via `error_handling.py:233` as a
  retryable `APIError`. The exact message layout of the observed error ("Couldn't load conversation. (1167)") is
  slightly different from `processSession failed (1167): …`, so the frame path may differ in detail. The
  retry-then-close behaviour is the same either way. No change to the design was needed.

## 2. Changes, file by file

### `server.py`
- **`_init_obj(c, guest)`** (new, ~l.96). The single place that calls `c.init(timeout=300, auto_refresh=not guest,
  language="en")` under `INIT_GUARD`, with the guest cookie-cache env swap. It is used for both first init and
  re-init of an existing object.
- **`_try_init`** (~l.111). Same behaviour as before, now built on `_init_obj`. It also logs
  `gemini client init took X.Xs (authenticated|guest)` so cold-init time can be read straight from the container logs.
- **`_client_alive(c)`** (new, ~l.143). Returns True only if `c is not None and c._running and c.client is not None`,
  which is the library's own state.
- **`_revive_locked(now)`** (new, ~l.190). Runs with `_lock` held when the client is dead:
  1. **Cooldown:** at most one revive attempt every `REVIVE_COOLDOWN` seconds (default **30**, env
     `GEMINI_REVIVE_COOLDOWN`). Inside the cooldown it raises a clear `RuntimeError` ("next attempt allowed in Ns.
     Last revive error: …") without contacting Google. The cooldown starts on every attempt, successful or not.
  2. Re-init the **same object** (`_init_obj`, so ChatSessions bound to it keep working).
  3. If that fails, build a **new client** (`_try_init`) and **rebind** every stored ChatSession
     (`chat.geminiclient`) to it, then close the old object (`_swap_client`).
  4. If both fail, it sets `_last_revive_error` (timestamped) and raises "could not be revived: …".
- **`get_client()`** (~l.232). A dead client now goes to `_revive_locked`. The rest is unchanged (first init, guest
  fallback, the 300 s auth retry from guest_fallback), except that installing a client now goes through
  `_swap_client`, so chats are rebound there too. The init-failure check was tightened (`_is_init_failure`): a real
  cancellation, KeyboardInterrupt or SystemExit now propagates. Before, the code swallowed any non-cancel
  BaseException.
- **`_with_revive_retry(call, files)`** (new, ~l.290). Snapshots attachment bytes once and runs the call with fresh
  `BytesIO` copies. If the call fails with the library's "client is not initialized" error, it revives via
  `get_client()` and retries **exactly once** with new fresh copies (the library closes the BytesIO objects it
  uploads). Any other error (1167, stream end, quota, …) is **not** retried here. The library already retried it 5
  times, and the next request revives the client anyway.
- **`gemini_ask`** and **`gemini_chat_send`**. Both go through `_with_revive_retry`. For chat, the call makes sure
  `chat.geminiclient` is the current client, and the single retry stays inside the per-conversation send lock. Both
  record failures via `_note_client_error`. Thinking-level validation now happens before the client is touched.
- **`gemini_health`** (~l.574). Still calls `get_client()`, so a health call can revive a dead client (within the
  cooldown). It then reports `client_initialised = _client_alive(c)` and sets `mode` to `"none"` when the client is
  not running. New fields: `last_client_error` (timestamped last request failure; validation errors excluded),
  `last_revive_error`, `revives` (count). It still returns no cookie values. Why use real state plus a revive
  instead of a network probe: `_running`/`client` are exactly what the library checks before refusing a request, so
  they are the truth for "will the next call work". A probe would cost a Google round-trip on every health call.

Retry budget: still bounded. No new loops. Per request: at most 1 extra attempt, and only for "not initialized".
Per process: at most 1 revive (re-init, plus one new client if that fails) per 30 s.

### `tests/test_client_revive.py` (new, 21 tests, no network)
A fake client mimics the library lifecycle (`init` sets `_running` and `client`; `close`/`die` clear them; uploads
close the BytesIO objects). Covers:
- **liveness:** `_client_alive` follows the library state; a live client is returned untouched.
- **dead-client revival:** re-init of the same object; re-init fails → new client, chats (including aliases)
  rebound, old client closed, mode authenticated; both fail → clear error, `last_revive_error` set.
- **cooldown:** a second attempt inside 30 s does not touch the backend; an attempt is allowed again after the
  cooldown; a successful revive also starts the cooldown.
- **single not-init retry (ask):** retried once with fresh, readable attachment copies; gives up after one retry;
  1167 is not retried, but the **next** ask with a file succeeds (the exact production failure); not-init inside the
  cooldown → clear error, no init.
- **single not-init retry (chat):** retried once; a send after a new-client revive uses the rebound client; 1167 is
  a single call.
- **truthful health:** live → True; dead → revived and reported; dead and unrevivable → `client_initialised=False`,
  `mode=none`, `last_revive_error`, and the cooldown message on the next call; `last_client_error` shows 1167; no
  cookie values in the output.

No other files changed. Library repo untouched.

## 3. Test results

| Run | Result |
|---|---|
| Host `.venv`, existing suite, **before** the patch | 60 run, **3 failed** (`test_thinking_levels`: invalid-level tests) |
| Host `.venv`, existing suite, after the patch (no new tests) | 60 run, the same 3 failed, no new failures |
| Host `.venv`, full suite with new tests | **81 run, OK** |
| **Inside the rebuilt image** (pinned library @7b66c540), full suite | **81 run, OK** |

About the 3 host failures: they were there before the patch and come from the host environment, not the code. The
host `.venv` has gemini_webapi **2.1.1**, not the pinned fork. 2.1.1 has no `gemini_webapi.types.thinking`, so
which stub `server` gets depends on which test module is imported first. The new test file imports
`test_thinking_levels` first, which happens to fix the order. Inside the image, with the real pinned library, all 81
pass. That in-image run is the result that counts.

Container: `docker compose build` succeeded. `docker compose up -d` recreated the container at 2026-12-28T21:52:57Z.
`docker compose ps` shows `Up`. The log tail is clean: `Started server process`, `StreamableHTTP session manager
started`, `Application startup complete`, `Uvicorn running on https://100.71.147.113:8444`. No errors.
The client init is **lazy** (first tool call), so the log has no client-init line yet. I made no live call: live
verification is Sherni's independent check.

## 4. Cold-init timings (measured earlier, for the per-request-client decision)
- Cold init of a new client (auth, plus BotGuard/Chromium sidecar start): **~8.1 s**
- Re-init of an existing, closed client object: **~6 s**

From now on each init is logged (`gemini client init took X.Xs`, `gemini client revived by re-init in X.Xs`,
`… with a new client object in X.Xs`). Sherni's first call after this rebuild will record the post-rebuild cold
init in `docker compose logs`.

## 5. Still open
- **The 1167 itself is not fixed.** It comes from Google ("Couldn't load conversation"). The library still retries it
  up to 6 times (~75 s of sleeps plus attempt time), so a request that hits it can still hang for minutes before
  failing. The fix makes sure it no longer poisons later requests. Shortening that hang would mean passing a smaller
  timeout or retry setting, or a server-side `wait_for` on chat_send. That is a separate decision.
- **Cooldown trade-off:** if Google kills the client twice within 30 s, requests in between get a clear "revive
  cooldown" error instead of being served. This is intended (no hammering) but visible.
- **A revive that builds a new client uses real cookies only.** If they are rejected there, it does not fall back to
  guest. It reports the error and tries again after the cooldown. First-start guest fallback is unchanged.
- **Other tools** (`gemini_models`, `chat_list`, `chat_resume`, deep research) get the revive through
  `get_client()` but not the single not-init retry. Those paths go through `@running` methods, which re-init on
  their own.
- **Host test environment:** the host `.venv` runs gemini_webapi 2.1.1, not the pinned fork. Consider rebuilding the
  venv from `requirements.txt` or running tests in the image (command below). Not changed here.
- **In-memory sessions** are still lost on a container restart (unchanged, by design).

In-image test command:
`docker compose run --rm --no-deps -v ./tests:/app/tests:ro gemini-web-mcp python -m unittest discover -s tests -p 'test_*.py'`

## 6. For Sherni to verify (live)
1. `gemini_health`: `client_initialised: true`, `mode: authenticated`, `account_status: AVAILABLE`,
   `last_client_error: null`, `last_revive_error: null`, `revives: 0`. Then check `docker compose logs | grep "init took"`
   to note the post-rebuild cold-init time.
2. `gemini_models` returns the model list.
3. A short temporary `gemini_ask` (Neon) answers.
4. A two-turn chat: `gemini_chat_start` plus two `gemini_chat_send`; the second turn remembers the first.
5. `gemini_ask` with `files=["/app/files/message-bus-design.md"]` answers about the document.
6. (Optional, the self-healing path) If a 1167 or other hard failure happens again: the next `gemini_health` should
   show it in `last_client_error`, report `revives` ≥ 1 and `client_initialised: true`. The next attachment ask
   should succeed instead of failing instantly with "client is not initialized". Logs show `reviving: re-init of the
   same client object` followed by `revived by re-init in X.Xs`.
