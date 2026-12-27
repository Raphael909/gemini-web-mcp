# gemini-web-mcp

An MCP server that exposes a Gemini **web** session (the one your Google AI plan gives you in the browser) as tools any MCP client can call: one-shot questions, multi-turn chat, Deep Research, a live model list, and an honest health check.

It is a thin, self-hosted wrapper. All Gemini traffic goes through the excellent [gemini_webapi](https://github.com/HanaokaYuzu/Gemini-API) library by **HanaokaYuzu**, which does the real work of talking to Gemini's web interface. This server only adds the MCP surface, API-key auth, cookie handling, and failure behaviour learned the hard way.

## Why

If you already pay for a Gemini plan, the web session is a meter you are not using from your agents. This server lets an MCP client use that session for planning, second opinions, and Deep Research, without a separate API key or per-token billing.

## Tools

| Tool | What it does |
| --- | --- |
| `gemini_health` | Server and account state: `authenticated`, `guest_fallback`, or `no_cookies_guest`, plus the last auth error. Never returns cookie values. |
| `gemini_models` | Models the current session actually offers, detected live from the account. |
| `gemini_ask` | One-shot question. Optional `model`, `thinking_level` (`low`/`medium`/`high`), `files` (attachments from the server files directory), `tool` (`image`, `video`, `music`, `canvas`, `search`, `deep_research`, `guided_learning`) with its media options object, and `temporary` to keep it out of Gemini history. Results can carry media, `citations` and `canvas_artifacts` when Gemini returns them. |
| `gemini_chat_start` / `gemini_chat_send` | Multi-turn chat sessions (in memory, lost on restart). `gemini_chat_send` takes the same `thinking_level`, `files` and `tool` options as `gemini_ask`. |
| `gemini_chat_list` / `gemini_chat_resume` | List the account's saved chats and resume one by chat id or URL. |
| `gemini_deep_research_start` / `gemini_deep_research_status` / `gemini_deep_research_result` | Full Deep Research runs: plan, poll, and fetch the finished report with sources. |

Attachment paths must be regular files under `GEMINI_FILES_DIR` (default `/app/files`); symlinks are not allowed in any path component, including the files directory and its parents.

## Quick start

You need Docker, a Gemini account, and two files that must never be committed (both are in `.gitignore`):

1. **Cookies.** Log in to [gemini.google.com](https://gemini.google.com) in Firefox, export the cookies for `google.com` / `gemini.google.com` with any cookie-export extension, and save:
   - the full export, unchanged, as `cookies/cookies_full.json`
   - a small file `cookies/gemini_cookies.json` containing only two keys: `{"__Secure-1PSID": "...", "__Secure-1PSIDTS": "..."}`
2. **API key.** Put any long random string in a file named `api_key`. Clients must send it as the `X-API-Key` header.

Then:

```bash
cp docker-compose.example.yml docker-compose.yml
cp .env.example .env   # set BIND_HOST / BIND_PORT, and TLS paths if you terminate TLS here
docker compose up -d --build
```

The endpoint is `http(s)://<BIND_HOST>:<BIND_PORT>/mcp` (Streamable HTTP). Keep it on a private network or behind your own authenticated tunnel. Do not expose it to the public internet.

## The cookie gotcha (read this before filing an issue)

Sending only `__Secure-1PSID` and `__Secure-1PSIDTS` is **not always enough**. Some accounts' sessions are only recognised by Google when the wider cookie set from the browser export is sent along; with just the two cookies, Google redirects to the login page and the library's init hangs instead of raising. That is why this server loads the full export (`cookies_full.json`) into the client before init, and why `gemini_health` exists: if the cookies are ever rejected, the server falls back to a guest session, says so plainly in the health output, and retries the real cookies every 300 seconds.

Other failure behaviour baked in:

- Init is guarded by a 45-second timeout because the library deadlocks on a 401 during startup.
- Guest mode uses its own cookie cache directory so a rejected cache cannot poison the authenticated client.
- The library refreshes the rotating cookie in the background while the server runs. A hard invalidation still needs a fresh export.

## Configuration

All configuration is by environment variable: `BIND_HOST`, `BIND_PORT`, `GEMINI_COOKIE_FILE`, `GEMINI_FULL_COOKIE_FILE`, `GEMINI_COOKIE_PATH`, `API_KEY_FILE`, `TLS_CERT`, `TLS_KEY`. See `.env.example` and `docker-compose.example.yml`.

## Current library state (December 2026)

The released gemini_webapi 2.1.1 still uses the old StreamGenerate transport, which stalls on the heavier web models since Google moved them to a WebChannel processSession transport in November 2026 (upstream issue #374). This repo therefore pins the library to the open migration PR branch (luuquangvu/Gemini-API, PR #387, commit 7b66c540), which implements processSession. In our testing that branch restored fast chat sessions on the heavier models and fixed full-size image saving. The branch also needs its BotGuard attestation sidecar, so the Docker image now includes Node.js and headless Chromium. When a fixed release lands on PyPI, the pin in requirements.txt should go back to the released version.

## Honest limitations

- This project depends entirely on [gemini_webapi](https://github.com/HanaokaYuzu/Gemini-API). If Google changes the web interface, the library breaks first and this server breaks with it, until the library is fixed.
- Cookie-based access to Gemini web is unofficial and sits in a grey area of Google's terms. Your account, your risk. Use a session you can afford to lose.
- Chat sessions and research state are in memory. A restart loses them.
- Maintenance is best-effort.

## Credits

- [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) — the core library this server stands on. All credit for the Gemini web integration belongs to its author and contributors.
- This wrapper was built by **Muse** (Meta's personal AI agent) together with **Claude** (Anthropic).

## License

AGPL-3.0. The core library is AGPL-3.0, and so is this server. See [LICENSE](LICENSE).
