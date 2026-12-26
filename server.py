"""Gemini web MCP server: wraps gemini_webapi as MCP tools (Streamable HTTP, X-API-Key auth)."""
import asyncio, hmac, json, os, uuid
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from curl_cffi.requests import Cookies
from gemini_webapi import GeminiClient
from gemini_webapi.components.research_mixin import _has_report

COOKIE_FILE = Path(os.getenv("GEMINI_COOKIE_FILE", "/data/cookies/gemini_cookies.json"))
KEY_FILE = Path(os.getenv("API_KEY_FILE", "/data/api_key"))
HOST = os.getenv("BIND_HOST", "127.0.0.1")
PORT = int(os.getenv("BIND_PORT", "8444"))
CERT, KEY = os.getenv("TLS_CERT", ""), os.getenv("TLS_KEY", "")
MEDIA_DIR = Path(os.getenv("GEMINI_MEDIA_DIR", "/data/media"))

mcp = FastMCP("gemini-web", host=HOST, port=PORT,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

_client: GeminiClient | None = None
_init_error: str | None = None
_lock = asyncio.Lock()
_chats: dict = {}
_research: dict = {}  # research_id (= Gemini chat id) -> plan info


def _read_cookies():
    try:
        d = json.loads(COOKIE_FILE.read_text())
        return d.get("__Secure-1PSID"), d.get("__Secure-1PSIDTS")
    except (OSError, ValueError, AttributeError):
        return None, None


FULL_COOKIE_FILE = Path(os.getenv("GEMINI_FULL_COOKIE_FILE", "/data/cookies/cookies_full.json"))


def _read_all_cookies():
    """Domain-accurate jar from the full browser export (list of {name, value, domain, ...}).

    This account's session is only recognised by Google when the whole signed-in set is sent, not just
    the two PSID cookies (and host-only cookies such as OSID must keep their domain). Rotated values
    saved by the previous library (legacy .cached_cookies_*.json in the cookie dir) are overlaid so a
    restart does not fall back to the stale exported PSIDTS; the new library keeps its own cache after that.
    """
    jar = Cookies()
    try:
        items = json.loads(FULL_COOKIE_FILE.read_text())
        for c in items:
            if isinstance(c, dict) and c.get("name") and c.get("value"):
                jar.set(c["name"], c["value"], domain=c.get("domain") or ".google.com",
                        path=c.get("path") or "/", secure=bool(c.get("secure", True)))
    except (OSError, ValueError, AttributeError, TypeError):
        return jar
    for f in sorted(FULL_COOKIE_FILE.parent.glob(".cached_cookies_*.json"), key=lambda p: p.stat().st_mtime):
        try:
            for c in json.loads(f.read_text()):
                if isinstance(c, dict) and c.get("name") and c.get("value") and "google.com" in str(c.get("domain", "")):
                    jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path") or "/", secure=True)
        except (OSError, ValueError, TypeError):
            pass
    return jar


INIT_GUARD = 120         # safety net: init also starts the BotGuard sidecar (Chromium), so allow longer than 2.1.1's 45s
RETRY_AUTH_AFTER = 300   # seconds before a guest-fallback client retries real cookies
_mode = "none"           # authenticated | no_cookies_guest | guest_fallback | none
_last_auth_try = 0.0


AUTH_CACHE = os.getenv("GEMINI_COOKIE_PATH", "")


async def _try_init(psid, psidts):
    # Guest mode uses its own empty cache dir: the library otherwise reuses cached (rejected) cookies.
    guest = not psid
    if guest:
        os.environ["GEMINI_COOKIE_PATH"] = "/tmp/gemini_guest_cache"
    try:
        # PR #387 library: cookies= takes the full signed-in set (dict / Cookie header); two cookies alone => guest.
        if psid:
            cookies = _read_all_cookies()
            if not cookies.get("__Secure-1PSID", domain=".google.com"):   # no full export: two-cookie fallback
                cookies.set("__Secure-1PSID", psid, domain=".google.com", secure=True)
                if psidts:
                    cookies.set("__Secure-1PSIDTS", psidts, domain=".google.com", secure=True)
            c = GeminiClient(cookies=cookies)
        else:
            c = GeminiClient()
        # language="en" keeps model names stable (account language would localise them)
        await asyncio.wait_for(c.init(timeout=300, auto_refresh=not guest, language="en"), INIT_GUARD)
        return c
    finally:
        if AUTH_CACHE:
            os.environ["GEMINI_COOKIE_PATH"] = AUTH_CACHE
        else:
            os.environ.pop("GEMINI_COOKIE_PATH", None)


async def get_client() -> GeminiClient:
    """Lazy init. Starts without cookies; falls back to guest if cookies are rejected; retries later."""
    global _client, _init_error, _mode, _last_auth_try
    async with _lock:
        now = asyncio.get_running_loop().time()
        if _client is not None and not (_mode == "guest_fallback" and now - _last_auth_try > RETRY_AUTH_AFTER):
            return _client
        psid, psidts = _read_cookies()
        if psid:
            _last_auth_try = now
            try:
                c = await _try_init(psid, psidts)
                if _client is not None:
                    await _client.close()
                _client, _mode, _init_error = c, "authenticated", None
                return c
            except BaseException as e:
                if isinstance(e, asyncio.CancelledError) and not isinstance(e.__cause__, TimeoutError):
                    raise
                _init_error = ("cookies rejected: init timed out after %ds (Google answered 401; "
                               "library deadlocks instead of raising)" % INIT_GUARD
                               if isinstance(e, (asyncio.TimeoutError, TimeoutError)) else f"{type(e).__name__}: {e}")
            if _client is not None:   # keep serving the existing guest client
                return _client
        try:
            _client = await _try_init(None, None)
        except Exception as e:
            _init_error = f"{type(e).__name__}: {e}"
            raise
        _mode = "guest_fallback" if psid else "no_cookies_guest"
        return _client


def _thinking(extended: bool):
    # PR #387 dropped the extended_thinking flag; the equivalent is thinking_level="high".
    return "high" if extended else None


def _err(e: Exception) -> dict:
    return {"error": f"{type(e).__name__}: {str(e)[:500]}"}


def _media_items(o) -> list:
    """ModelOutput -> [(item_dict, object)]; item = {type: image|video|audio, url, title}."""
    cand = o.candidates[o.chosen]
    out = []
    for im in cand.images:
        out.append(({"type": "image", "url": im.url, "title": getattr(im, "title", None)}, im))
    for v in cand.generated_videos:
        out.append(({"type": "video", "url": v.url, "title": getattr(v, "title", None)}, v))
    for m in cand.generated_media:
        out.append(({"type": "audio", "url": m.mp3_url or m.url, "title": getattr(m, "title", None)}, m))
    return out


async def _media_result(o, save_media: bool) -> list:
    pairs = _media_items(o)
    if save_media and pairs:
        d = MEDIA_DIR / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        for item, obj in pairs:
            try:
                if item["type"] == "audio":
                    r = await obj.save(path=str(d), download_type="audio")
                    item["saved_path"] = r.get("audio")
                elif item["type"] == "video":
                    item["saved_path"] = (await obj.save(path=str(d))).get("video")
                else:
                    item["saved_path"] = await obj.save(path=str(d))
                if not item["saved_path"]:
                    item["save_error"] = "save returned no path"
                    item.pop("saved_path")
            except BaseException as e:
                if isinstance(e, asyncio.CancelledError):
                    raise
                item["save_error"] = f"{type(e).__name__}: {str(e)[:300]}"
    return [i for i, _ in pairs]


@mcp.tool()
async def gemini_health() -> dict:
    """Server/client state: mode is authenticated | no_cookies_guest | guest_fallback (cookies present but rejected) | none. Never returns cookie values."""
    psid, _ = _read_cookies()
    out = {"server": "ok", "cookie_file_present": COOKIE_FILE.exists(), "cookies_loaded": bool(psid)}
    try:
        c = await get_client()
        out.update(mode=_mode, client_initialised=True, cookie_source=c._cookie_source,
                   account_status=c.account_status.name)
    except Exception as e:
        out.update(mode="none", client_initialised=False, error=_err(e)["error"])
    out["last_auth_error"] = _init_error
    return out


@mcp.tool()
async def gemini_models() -> dict:
    """List models the current session actually offers (dynamic, from the library)."""
    try:
        c = await get_client()
        ms = c.list_models() or []
        return {"models": [{"name": m.model_name, "display_name": m.display_name,
                            "description": m.description, "is_available": m.is_available,
                            "aliases": m.aliases} for m in ms]}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_ask(prompt: str, model: str | None = None, temporary: bool = False,
                     save_media: bool = False, extended_thinking: bool = False) -> dict:
    """One-shot question. model = name from gemini_models; temporary = not saved in Gemini history.
    Returns text, thoughts and media (list of {type: image|video|audio, url, title}; empty if none).
    save_media=true also downloads each item to GEMINI_MEDIA_DIR/<utc-timestamp>/ and adds saved_path
    (or save_error if that item failed)."""
    try:
        c = await get_client()
        o = await c.generate_content(prompt, model=model, temporary=temporary,
                                     thinking_level=_thinking(extended_thinking))
        return {"text": o.text, "thoughts": o.thoughts, "media": await _media_result(o, save_media)}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_chat_start(model: str | None = None) -> dict:
    """Start a multi-turn chat; returns session_id for gemini_chat_send."""
    try:
        c = await get_client()
        sid = uuid.uuid4().hex[:12]
        _chats[sid] = c.start_chat(model=model)
        return {"session_id": sid}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_chat_send(session_id: str, message: str, temporary: bool = False,
                           save_media: bool = False, extended_thinking: bool = False) -> dict:
    """Send a message in a chat session started with gemini_chat_start.
    Returns text, thoughts and media (list of {type: image|video|audio, url, title}; empty if none).
    save_media=true also downloads each item to GEMINI_MEDIA_DIR/<utc-timestamp>/ and adds saved_path
    (or save_error if that item failed)."""
    chat = _chats.get(session_id)
    if chat is None:
        return {"error": f"unknown session_id {session_id!r} (sessions are in-memory; lost on restart)"}
    try:
        o = await chat.send_message(message, temporary=temporary, thinking_level=_thinking(extended_thinking))
        return {"text": o.text, "thoughts": o.thoughts, "media": await _media_result(o, save_media)}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_deep_research_start(query: str, model: str | None = None) -> dict:
    """Create a Deep Research plan and confirm it (starts the run). research_id is the Gemini chat id."""
    try:
        c = await get_client()
        chat = c.start_chat(model=model)
        plan = await c.create_deep_research_plan(query, chat=chat)
        await c.start_deep_research(plan, chat=chat)
        rid = plan.cid
        _research[rid] = plan.model_dump(include={"title", "steps", "eta_text", "query"})
        return {"research_id": rid, "plan": _research[rid]}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_deep_research_status(research_id: str) -> dict:
    """State: 'done' once the report exists, else 'running'. Gemini exposes no progress, only completion."""
    try:
        c = await get_client()
        out = await c.fetch_latest_chat_response(research_id, limit=10, match=_has_report)
        done = bool(out and _has_report(out))
        return {"research_id": research_id, "state": "done" if done else "running",
                "plan": _research.get(research_id),
                "latest_text": None if done or not out else (out.text or "")[:500]}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_deep_research_result(research_id: str) -> dict:
    """Finished report as markdown with sources, or an error/not-ready state."""
    try:
        c = await get_client()
        out = await c.fetch_latest_chat_response(research_id, limit=10, match=_has_report)
        if not (out and _has_report(out)):
            return {"research_id": research_id, "state": "running", "report": None}
        doc = out.deep_research_document
        return {"research_id": research_id, "state": "done", "title": doc.title, "report": doc.markdown}
    except Exception as e:
        return _err(e)


class ApiKeyAuth:
    """ASGI middleware: 401 unless X-API-Key matches the key file."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            key = KEY_FILE.read_text().strip() if KEY_FILE.exists() else None
            got = dict(scope["headers"]).get(b"x-api-key", b"").decode()
            if not key or not hmac.compare_digest(got, key):
                body = b'{"error":"unauthorized"}'
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    app = ApiKeyAuth(mcp.streamable_http_app())
    uvicorn.run(app, host=HOST, port=PORT, ssl_certfile=CERT or None, ssl_keyfile=KEY or None)
