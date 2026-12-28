"""Gemini web MCP server: wraps gemini_webapi as MCP tools (Streamable HTTP, X-API-Key auth)."""
import asyncio, errno, hmac, io, json, logging, os, re, stat, uuid
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from curl_cffi.requests import Cookies
from gemini_webapi import GeminiClient
from gemini_webapi.components.research_mixin import _has_report
from gemini_webapi.types.thinking import resolve_thinking_level

COOKIE_FILE = Path(os.getenv("GEMINI_COOKIE_FILE", "/data/cookies/gemini_cookies.json"))
KEY_FILE = Path(os.getenv("API_KEY_FILE", "/data/api_key"))
HOST = os.getenv("BIND_HOST", "127.0.0.1")
PORT = int(os.getenv("BIND_PORT", "8444"))
CERT, KEY = os.getenv("TLS_CERT", ""), os.getenv("TLS_KEY", "")
MEDIA_DIR = Path(os.getenv("GEMINI_MEDIA_DIR", "/data/media"))
FILES_DIR = Path(os.getenv("GEMINI_FILES_DIR", "/app/files"))   # the only place attachments may be read from

log = logging.getLogger("gemini-web-mcp")
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

mcp = FastMCP("gemini-web", host=HOST, port=PORT,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

_client: GeminiClient | None = None
_init_error: str | None = None
_lock = asyncio.Lock()
_chats: dict = {}
_chat_levels: dict = {}  # session_id -> default thinking level set at gemini_chat_start
_research: dict = {}  # research_id (= Gemini chat id) -> plan info
_send_locks: dict = {}  # chat cid (or id(chat) before the first send assigns one) -> asyncio.Lock


def _send_lock(chat) -> asyncio.Lock:
    """Per-conversation send lock, created on demand. Keyed by the chat's cid so every session alias of one
    conversation (e.g. several gemini_chat_resume of the same chat) shares it; a brand-new chat with no cid yet
    is keyed by the chat object."""
    key = getattr(chat, "cid", None) or id(chat)
    lock = _send_locks.get(key)
    if lock is None:
        lock = _send_locks[key] = asyncio.Lock()
    return lock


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


async def _init_obj(c, guest: bool):
    """Run c.init() (first init or re-init of a closed client) with the server's settings, bounded by INIT_GUARD.
    Guest mode uses its own empty cache dir: the library otherwise reuses cached (rejected) cookies."""
    if guest:
        os.environ["GEMINI_COOKIE_PATH"] = "/tmp/gemini_guest_cache"
    try:
        # language="en" keeps model names stable (account language would localise them)
        await asyncio.wait_for(c.init(timeout=300, auto_refresh=not guest, language="en"), INIT_GUARD)
    finally:
        if AUTH_CACHE:
            os.environ["GEMINI_COOKIE_PATH"] = AUTH_CACHE
        else:
            os.environ.pop("GEMINI_COOKIE_PATH", None)


async def _try_init(psid, psidts):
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
    t0 = asyncio.get_running_loop().time()
    await _init_obj(c, guest=not psid)
    log.info("gemini client init took %.1fs (%s)", asyncio.get_running_loop().time() - t0,
             "authenticated" if psid else "guest")
    return c


# --- client liveness / self-healing -------------------------------------------------------------------------
# The library's @running decorator (utils/decorators.py) calls client.close() when a call's retries are exhausted
# (e.g. a 1167 APIError after retry=5). close() sets _running=False and client=None, but the GeminiClient object
# is still referenced here. Request paths that touch client._live_client before any @running method (file upload
# in generate_content) then fail instantly with "client is not initialized". So liveness is read from the
# library's real state, and a dead client is revived on the next request.
REVIVE_COOLDOWN = float(os.getenv("GEMINI_REVIVE_COOLDOWN", "30"))   # min seconds between revive attempts
NOT_INIT_MARK = "client is not initialized"
_last_revive_try: float | None = None
_last_revive_error: str | None = None
_last_client_error: str | None = None
_revive_count = 0


def _client_alive(c) -> bool:
    """True only if the library itself considers the client running and its HTTP session exists."""
    return c is not None and bool(getattr(c, "_running", False)) and getattr(c, "client", None) is not None


def _is_not_init(e: BaseException) -> bool:
    return NOT_INIT_MARK in str(e)


def _stamp(msg: str) -> str:
    return f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}"


def _init_exc_text(e: BaseException) -> str:
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return ("init timed out after %ds (if cookies were rejected, Google answered 401 and the library "
                "deadlocks instead of raising)" % INIT_GUARD)
    return f"{type(e).__name__}: {str(e)[:300]}"


def _is_init_failure(e: BaseException) -> bool:
    """An init failure we handle: any Exception, or a CancelledError that is really our INIT_GUARD timeout.
    A real cancellation (and KeyboardInterrupt/SystemExit) must propagate."""
    return isinstance(e, Exception) or (isinstance(e, asyncio.CancelledError) and isinstance(e.__cause__, TimeoutError))


async def _swap_client(new):
    """Install a new client: rebind every stored ChatSession that pointed at the old one, then close the old one."""
    global _client
    old, _client = _client, new
    if old is not None and old is not new:
        n = 0
        for ch in {id(ch): ch for ch in _chats.values()}.values():
            if getattr(ch, "geminiclient", None) is old:
                try:
                    ch.geminiclient = new
                    n += 1
                except Exception as ex:
                    log.info("could not rebind chat to new client: %s", ex)
        if n:
            log.info("rebound %d chat session(s) to the new client", n)
        try:
            await old.close()
        except Exception as ex:
            log.info("closing old client failed (ignored): %s: %s", type(ex).__name__, ex)


async def _revive_locked(now: float):
    """Called with _lock held and _client dead. Re-init the same object; if that fails, build a new client.
    At most one attempt per REVIVE_COOLDOWN seconds; inside the cooldown raise a clear error instead of hammering."""
    global _last_revive_try, _last_revive_error, _init_error, _mode, _revive_count
    if _last_revive_try is not None and now - _last_revive_try < REVIVE_COOLDOWN:
        wait = REVIVE_COOLDOWN - (now - _last_revive_try)
        raise RuntimeError(f"Gemini client is down and a revive was attempted {now - _last_revive_try:.0f}s ago; "
                           f"next attempt allowed in {wait:.0f}s. Last revive error: {_last_revive_error}")
    _last_revive_try = now
    guest = _mode != "authenticated"
    log.warning("gemini client is not running (mode=%s); reviving: re-init of the same client object", _mode)
    t0 = asyncio.get_running_loop().time()
    try:
        await _init_obj(_client, guest=guest)
        if not _client_alive(_client):
            raise RuntimeError("re-init returned but the client is still not running")
        log.info("gemini client revived by re-init in %.1fs", asyncio.get_running_loop().time() - t0)
        _last_revive_error, _revive_count = None, _revive_count + 1
        return _client
    except BaseException as e:
        if not _is_init_failure(e):
            raise
        first = _init_exc_text(e)
        log.warning("re-init of the same client failed: %s; building a new client", first)
    psid, psidts = (None, None) if guest else _read_cookies()
    try:
        c = await _try_init(psid, psidts)
    except BaseException as e:
        if not _is_init_failure(e):
            raise
        _last_revive_error = _stamp(f"re-init: {first}; new client: {_init_exc_text(e)}")
        _init_error = _last_revive_error
        log.error("gemini client revive failed: %s", _last_revive_error)
        raise RuntimeError(f"Gemini client is down and could not be revived: {_last_revive_error}") from None
    await _swap_client(c)
    if psid:
        _mode = "authenticated"
    _last_revive_error, _revive_count = None, _revive_count + 1
    log.info("gemini client revived with a new client object in %.1fs", asyncio.get_running_loop().time() - t0)
    return c


async def get_client() -> GeminiClient:
    """Lazy init. Starts without cookies; falls back to guest if cookies are rejected; retries later.
    A client the library has closed (not running) is revived here, under the revive cooldown."""
    global _client, _init_error, _mode, _last_auth_try
    async with _lock:
        now = asyncio.get_running_loop().time()
        if _client is not None and not _client_alive(_client):
            return await _revive_locked(now)
        if _client is not None and not (_mode == "guest_fallback" and now - _last_auth_try > RETRY_AUTH_AFTER):
            return _client
        psid, psidts = _read_cookies()
        if psid:
            _last_auth_try = now
            try:
                c = await _try_init(psid, psidts)
                await _swap_client(c)
                _mode, _init_error = "authenticated", None
                return c
            except BaseException as e:
                if not _is_init_failure(e):
                    raise
                _init_error = "cookies rejected: " + _init_exc_text(e)
            if _client is not None:   # keep serving the existing guest client
                return _client
        try:
            c = await _try_init(None, None)
        except Exception as e:
            _init_error = f"{type(e).__name__}: {e}"
            raise
        await _swap_client(c)
        _mode = "guest_fallback" if psid else "no_cookies_guest"
        return _client


def _note_client_error(e: BaseException):
    """Remember the last request failure (for gemini_health). Validation errors are not client errors."""
    global _last_client_error
    if isinstance(e, (ValueError, AssertionError, KeyError)) and not _is_not_init(e):
        return
    _last_client_error = _stamp(f"{type(e).__name__}: {str(e)[:300]}")


def _snapshot_files(files):
    """(name, bytes) pairs taken before the first attempt: the library closes the BytesIO objects it uploads."""
    return [(getattr(b, "name", "file"), b.getvalue()) for b in files] if files else None


def _fresh_files(snap):
    if not snap:
        return None
    out = []
    for name, data in snap:
        b = io.BytesIO(data)
        b.name = name
        out.append(b)
    return out


async def _with_revive_retry(call, files):
    """Run call(client, files). If it fails with the library's "client is not initialized" error (the client was
    closed between get_client() and use), revive via get_client() and retry exactly once with fresh attachments."""
    snap = _snapshot_files(files)
    c = await get_client()
    try:
        return await call(c, _fresh_files(snap))
    except Exception as e:
        if not _is_not_init(e):
            raise
        log.warning("request hit a closed client (%s); reviving and retrying once", str(e)[:200])
        _note_client_error(e)
    c = await get_client()
    return await call(c, _fresh_files(snap))


def _thinking(extended: bool, level: str | None = None):
    """Effective thinking level. Precedence: explicit level (validated by the library's
    resolve_thinking_level, which raises on a bad value) > extended_thinking=True -> "high" > None (library default)."""
    if level is not None:
        r = resolve_thinking_level(level)
        return getattr(r, "value", r)
    return "high" if extended else None


STREAM_END_MARK = "before the turn completed"
RECOVER_INTERVAL = float(os.getenv("GEMINI_RECOVER_INTERVAL", "10"))
RECOVER_TOTAL = float(os.getenv("GEMINI_RECOVER_TOTAL", "90"))


def _is_stream_end(e: BaseException) -> bool:
    return STREAM_END_MARK in str(e)


def _turn_rcid(turn):
    """(model_output, rcid) for a model turn with output, else (None, None)."""
    mo = getattr(turn, "model_output", None)
    if getattr(turn, "role", None) != "model" or mo is None:
        return None, None
    try:
        return mo, mo.candidates[mo.chosen].rcid
    except (AttributeError, IndexError, TypeError):
        return None, None


def _adopt(chat, mo, rcid, temporary=False):
    """Update ChatSession state from the recovered turn: the fields gemini_chat_resume sets (rid=metadata[1], rcid)
    plus the completed-turn state the library sets itself (last_output, _temporary, _turn_index + 1)."""
    try:
        chat.last_output = mo   # library __setattr__ also syncs metadata/rcid; rid/rcid are set explicitly below
    except Exception as ex:
        log.info("could not set last_output after recovery: %s", ex)
    try:
        chat.rcid = rcid
        if getattr(mo, "metadata", None) and len(mo.metadata) > 1:
            chat.rid = mo.metadata[1]
    except Exception as ex:
        log.info("could not update chat state after recovery: %s", ex)
    try:
        chat._temporary = temporary
    except Exception as ex:
        log.info("could not set _temporary after recovery: %s", ex)
    try:
        chat._turn_index = (getattr(chat, "_turn_index", 0) or 0) + 1
    except Exception as ex:
        log.info("could not advance _turn_index after recovery: %s", ex)


async def _recover_turn(client, chat, start_rcid, temporary=False):
    """Poll read_chat after a stream-ended error; return the recovered ModelOutput or None.
    Accepts only the newest model turn, and only if its rcid differs from start_rcid.
    The whole recovery (sleeps and each read_chat) is bounded by RECOVER_TOTAL."""
    cid = chat.cid
    log.info("processSession stream ended early (chat cid=%s, start_rcid=%s); starting recovery polling "
             "via read_chat every %ss for up to %ss", cid, start_rcid, RECOVER_INTERVAL, RECOVER_TOTAL)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RECOVER_TOTAL
    attempt = 0
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(RECOVER_INTERVAL, remaining))
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        attempt += 1
        h = None
        try:
            h = await asyncio.wait_for(client.read_chat(cid, limit=10), remaining)
        except Exception as ex:   # includes TimeoutError from wait_for
            log.info("recovery poll %d for %s failed: %s: %s", attempt, cid, type(ex).__name__, str(ex)[:200])
        if h is not None:
            for t in list(h.turns):   # library order is newest first (README: read_chat)
                mo, rcid = _turn_rcid(t)
                if mo is not None:
                    if rcid and rcid != start_rcid:
                        log.info("recovered completed turn for %s on poll %d (rcid=%s)", cid, attempt, rcid)
                        _adopt(chat, mo, rcid, temporary)
                        return mo
                    break   # newest model turn is the old one: not done yet
    log.info("recovery for %s exhausted after %d polls; re-raising original error", cid, attempt)
    return None


async def _send_with_recovery(client, chat, message, **kw):
    """chat.send_message, but recover a turn lost to a stream-ended APIError. Success path is untouched."""
    start_rcid = getattr(chat, "rcid", None)
    try:
        return await chat.send_message(message, **kw)
    except Exception as e:
        if not _is_stream_end(e):
            raise
        if not getattr(chat, "cid", None):
            log.info("processSession stream ended early with no chat cid; cannot recover")
            raise
        mo = await _recover_turn(client, chat, start_rcid, kw.get("temporary", False))
        if mo is None:
            raise
        return mo


async def _generate_with_logging(client, prompt, **kw):
    """generate_content; a one-shot has no cid so it cannot be recovered: log the early end, re-raise unchanged.
    No retry for any error."""
    try:
        return await client.generate_content(prompt, **kw)
    except Exception as e:
        if _is_stream_end(e):
            log.info("processSession stream ended early in one-shot gemini_ask (no chat cid); cannot recover")
        raise


TOOLS = ("image", "video", "music", "canvas", "search", "deep_research", "guided_learning")


def _tool_kw(tool, image_options, video_options, music_options):
    """Validate tool + options. Returns (kwargs_for_library, error_or_None). Nothing given -> {} (behaviour as before).
    tool is checked against the library's set; option values are passed through for the library to validate
    (a library error comes back via _err, before anything is sent)."""
    if tool is not None and tool not in TOOLS:
        return {}, f"invalid tool {tool!r}: must be one of {', '.join(TOOLS)}"
    kw = {}
    if tool is not None:
        kw["tool"] = tool
    for name, val, need in (("image_options", image_options, "image"), ("video_options", video_options, "video"),
                            ("music_options", music_options, "music")):
        if val is not None:
            if tool != need:
                return {}, f"{name} requires tool={need!r}"
            kw[name] = val
    return kw, None


def _read_rooted(root: Path, rel_parts: list[str]) -> bytes:
    """Read root/<rel_parts> through directory descriptors: every component is opened with O_NOFOLLOW relative to
    its already-open parent, so no symlink swap between check and read can escape root (ELOOP/ENOTDIR on a symlink)."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in rel_parts[:-1]:
            nfd = os.open(part, flags | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(rel_parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(ffd, "rb") as fh:        # takes ownership of ffd
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise IsADirectoryError("not a regular file")
        return fh.read()


def _check_files(files):
    """Validate attachment paths and capture their content. Returns (list_of_BytesIO_or_None, error_or_None).
    Each path must be absolute, inside FILES_DIR, and a readable regular file. Symlinks are rejected in any
    component: the file is read through O_NOFOLLOW descriptors rooted at FILES_DIR (no check-then-reopen race),
    and the library gets that BytesIO (named after the file) instead of the path.
    The directory restriction keeps /data (cookies, api_key, TLS key) unreachable through this parameter."""
    if not files:
        return None, None
    root = FILES_DIR.resolve()
    lex_roots = [Path(os.path.normpath(FILES_DIR)), root]
    out = []
    for f in files:
        try:
            p = Path(f)
            if not p.is_absolute():
                return None, f"bad file path {f!r}: must be an absolute path under {FILES_DIR}"
            r = p.resolve()
            if root not in r.parents:
                return None, f"bad file path {f!r}: outside the files directory {FILES_DIR}"
            if not r.exists():
                return None, f"bad file path {f!r}: does not exist"
            if not r.is_file():
                return None, f"bad file path {f!r}: not a regular file"
            if not os.access(r, os.R_OK):
                return None, f"bad file path {f!r}: not readable by the server process"
            lex = Path(os.path.normpath(f))
            rel = next((lex.relative_to(lr) for lr in lex_roots if lr in lex.parents), None)
            if rel is None:
                return None, f"bad file path {f!r}: outside the files directory {FILES_DIR}"
            try:
                data = _read_rooted(root, list(rel.parts))
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    return None, f"bad file path {f!r}: symlinks are not allowed; attachments must be real files inside {FILES_DIR}"
                raise
            b = io.BytesIO(data)
            b.name = rel.name
            out.append(b)
        except (OSError, ValueError, TypeError) as e:
            return None, f"bad file path {f!r}: {type(e).__name__}: {str(e)[:200]}"
    return out, None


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


def _citations(o) -> list:
    """ModelOutput.citations -> [{id, title, url, favicon}] (fields of gemini_webapi Citation; None fields omitted)."""
    out = []
    for c in getattr(o, "citations", None) or []:
        item = {k: getattr(c, k, None) for k in ("id", "title", "url", "favicon")}
        out.append({k: v for k, v in item.items() if v is not None})
    return out


def _canvas_artifacts(o) -> list:
    """ModelOutput.canvas_artifacts -> list of dicts holding exactly the fields the artifact type carries (None omitted).
    Pydantic models -> model_dump(mode="json"); dataclasses -> asdict; dicts as is; anything else -> public attributes."""
    import dataclasses
    out = []
    for a in getattr(o, "canvas_artifacts", None) or []:
        if hasattr(a, "model_dump"):
            d = a.model_dump(mode="json")
        elif dataclasses.is_dataclass(a) and not isinstance(a, type):
            d = dataclasses.asdict(a)
        elif isinstance(a, dict):
            d = dict(a)
        else:
            d = {k: v for k, v in vars(a).items() if not k.startswith("_")}
        out.append({k: v for k, v in d.items() if v is not None})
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
        c = await get_client()   # revives a closed client (subject to the revive cooldown)
        alive = _client_alive(c)  # the library's own state, not "we hold an object"
        out.update(mode=_mode if alive else "none", client_initialised=alive,
                   cookie_source=getattr(c, "_cookie_source", None),
                   account_status=getattr(getattr(c, "account_status", None), "name", None))
        if not alive:
            out["error"] = "client object exists but the library reports it is not running"
    except Exception as e:
        out.update(mode="none", client_initialised=False, error=_err(e)["error"])
    out["last_auth_error"] = _init_error
    out["last_client_error"] = _last_client_error
    out["last_revive_error"] = _last_revive_error
    out["revives"] = _revive_count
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
                     save_media: bool = False, extended_thinking: bool = False,
                     thinking_level: str | None = None, files: list[str] | None = None,
                     tool: str | None = None, image_options: dict | None = None,
                     video_options: dict | None = None, music_options: dict | None = None) -> dict:
    """One-shot question.
    tool = optional: image | video | music | canvas | search | deep_research | guided_learning (invalid -> error, nothing sent).
    image_options / video_options / music_options = optional dict of options, only with the matching tool, e.g. image_options={"aspect_ratio": "16:9"} (library validates: unknown fields rejected, single-select enforced). model = name from gemini_models; temporary = not saved in Gemini history.
    files = optional absolute paths of documents/images to attach (as in the Gemini web app); each must be a readable
    file inside the server's files directory (GEMINI_FILES_DIR, default /app/files). Bad path -> error, nothing sent.
    thinking_level = low | medium | high (wins over extended_thinking; absent: extended_thinking=true -> high, else default).
    Returns text, thoughts and media (list of {type: image|video|audio, url, title}; empty if none).
    Also citations (list of {id, title, url, favicon} for the [cite: N] markers) only when the reply has any.
    Also canvas_artifacts (list of dicts of the Canvas file artifacts attached to the reply) only when it has any.
    save_media=true also downloads each item to GEMINI_MEDIA_DIR/<utc-timestamp>/ and adds saved_path
    (or save_error if that item failed)."""
    files, ferr = _check_files(files)
    if ferr:
        return {"error": ferr}
    tkw, terr = _tool_kw(tool, image_options, video_options, music_options)
    if terr:
        return {"error": terr}
    try:
        level = _thinking(extended_thinking, thinking_level)

        async def call(c, fs):
            return await _generate_with_logging(c, prompt, model=model, temporary=temporary, files=fs,
                                                thinking_level=level, **tkw)
        o = await _with_revive_retry(call, files)
        res = {"text": o.text, "thoughts": o.thoughts, "media": await _media_result(o, save_media)}
        if cites := _citations(o):
            res["citations"] = cites
        if arts := _canvas_artifacts(o):
            res["canvas_artifacts"] = arts
        return res
    except Exception as e:
        _note_client_error(e)
        return _err(e)


@mcp.tool()
async def gemini_chat_start(model: str | None = None, thinking_level: str | None = None) -> dict:
    """Start a multi-turn chat; returns session_id for gemini_chat_send.
    thinking_level = low | medium | high: session default for gemini_chat_send (overridable per send)."""
    try:
        level = _thinking(False, thinking_level)   # validate up front
        c = await get_client()
        sid = uuid.uuid4().hex[:12]
        _chats[sid] = c.start_chat(model=model)
        if level is not None:
            _chat_levels[sid] = level
        return {"session_id": sid}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_chat_send(session_id: str, message: str, temporary: bool = False,
                           save_media: bool = False, extended_thinking: bool = False,
                           thinking_level: str | None = None, files: list[str] | None = None,
                           tool: str | None = None, image_options: dict | None = None,
                           video_options: dict | None = None, music_options: dict | None = None) -> dict:
    """Send a message in a chat session started with gemini_chat_start.
    tool = optional: image | video | music | canvas | search | deep_research | guided_learning (invalid -> error, nothing sent).
    image_options / video_options / music_options = optional dict of options, only with the matching tool, e.g. image_options={"aspect_ratio": "16:9"} (library validates: unknown fields rejected, single-select enforced).
    files = optional absolute paths to attach to this message; each must be a readable file inside the server's
    files directory (GEMINI_FILES_DIR, default /app/files). Bad path -> error, nothing sent.
    thinking_level = low | medium | high overrides the session default. Precedence: this > session default >
    extended_thinking=true (high) > library default.
    Returns text, thoughts and media (list of {type: image|video|audio, url, title}; empty if none).
    Also citations (list of {id, title, url, favicon} for the [cite: N] markers) only when the reply has any.
    Also canvas_artifacts (list of dicts of the Canvas file artifacts attached to the reply) only when it has any.
    save_media=true also downloads each item to GEMINI_MEDIA_DIR/<utc-timestamp>/ and adds saved_path
    (or save_error if that item failed)."""
    chat = _chats.get(session_id)
    if chat is None:
        return {"error": f"unknown session_id {session_id!r} (sessions are in-memory; lost on restart)"}
    files, ferr = _check_files(files)
    if ferr:
        return {"error": ferr}
    tkw, terr = _tool_kw(tool, image_options, video_options, music_options)
    if terr:
        return {"error": terr}
    try:
        eff = _thinking(extended_thinking,
                        thinking_level if thinking_level is not None else _chat_levels.get(session_id))

        async def call(c, fs):
            # a revive that built a new client rebinds stored chats; make sure this one points at c
            if getattr(chat, "geminiclient", c) is not c:
                chat.geminiclient = c
            return await _send_with_recovery(c, chat, message, temporary=temporary, files=fs,
                                             thinking_level=eff, **tkw)
        async with _send_lock(chat):   # one send (+ its recovery and single revive retry) at a time per conversation
            o = await _with_revive_retry(call, files)
        res = {"text": o.text, "thoughts": o.thoughts, "media": await _media_result(o, save_media)}
        if cites := _citations(o):
            res["citations"] = cites
        if arts := _canvas_artifacts(o):
            res["canvas_artifacts"] = arts
        return res
    except Exception as e:
        _note_client_error(e)
        return _err(e)


def _chat_id(ref: str) -> str:
    """Accept a bare id (c_xxx or xxx) or a gemini.google.com chat URL; return the 'c_...' chat id."""
    ref = (ref or "").strip()
    m = re.search(r"/app/([A-Za-z0-9_\-]+)", ref) if "/" in ref else None
    cid = m.group(1) if m else ref.split("?")[0].strip("/")
    if not cid:
        raise ValueError("empty chat id")
    return cid if cid.startswith("c_") else "c_" + cid


@mcp.tool()
async def gemini_chat_list(limit: int = 20) -> dict:
    """List the account's recent Gemini web chats (newest first): chat_id, title (as in the web sidebar), updated (UTC ISO), pinned."""
    try:
        c = await get_client()
        chats = await c.list_chats(limit=limit, refresh=True)
        if chats is None:
            return {"error": "library returned no chat list (no session cache / not authenticated)"}
        return {"chats": [{"chat_id": x.cid, "title": x.title, "pinned": x.is_pinned,
                           "updated": datetime.fromtimestamp(x.timestamp, timezone.utc).isoformat()} for x in chats]}
    except Exception as e:
        return _err(e)


@mcp.tool()
async def gemini_chat_resume(chat_id: str, model: str | None = None) -> dict:
    """Join an existing Gemini web chat. chat_id = id from gemini_chat_list, or a full gemini.google.com/app/<id> URL.
    Binds the chat to a new session_id usable with gemini_chat_send; new messages append to that same conversation."""
    try:
        c = await get_client()
        cid = _chat_id(chat_id)
        h = await c.read_chat(cid, limit=10)
        if h is None:
            return {"error": f"chat {cid!r} could not be read (no turns, still generating, or not found)"}
        last = next((t for t in h.turns if t.role == "model" and t.model_output), None)
        if last is None:
            return {"error": f"chat {cid!r} has no model turn to continue from"}
        mo = last.model_output
        sid = uuid.uuid4().hex[:12]
        # one canonical chat object per conversation: aliases of the same cid share rid/rcid state
        existing = next((s for s, ch in _chats.items() if getattr(ch, "cid", None) == cid), None)
        if existing is not None:
            _chats[sid] = _chats[existing]
            if existing in _chat_levels:
                _chat_levels[sid] = _chat_levels[existing]
        else:
            _chats[sid] = c.start_chat(model=model, cid=cid, rid=mo.metadata[1], rcid=mo.candidates[mo.chosen].rcid)
        return {"session_id": sid, "chat_id": cid, "turns_loaded": len(h.turns),
                "last_model_text": last.text[:300]}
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
