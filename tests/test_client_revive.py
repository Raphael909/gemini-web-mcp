"""Host tests for client liveness / self-healing in server.py (no network, no docker).
Covers: dead client revival (re-init same object, else new client + chat rebind), the single bounded
"not initialized" retry for gemini_ask / gemini_chat_send (with fresh attachment copies), the revive cooldown,
and truthful gemini_health.
Run: python3 -m unittest discover -s tests -p 'test_client_revive.py'"""
import asyncio, os, sys, tempfile, time, unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_thinking_levels  # noqa: F401,E402  (stubs gemini_webapi.types.thinking if missing, imports server)
import test_stream_recovery  # noqa: F401,E402  (installs gemini_webapi stubs if needed)
import server  # noqa: E402

REAL_GET_CLIENT = server.get_client          # other test modules replace server.get_client in their setUp
NOT_INIT = "Invalid request: client is not initialized. Call `GeminiClient.init()` first."


class APIError(Exception):
    pass


def out(text="ok"):
    cand = NS(images=[], generated_videos=[], generated_media=[])
    return NS(text=text, thoughts=None, candidates=[cand], chosen=0)


class FakeClient:
    """Mimics the library's lifecycle state: init() sets _running + client, close() clears both."""
    def __init__(self, running=True, init_fail=False):
        self._running = running
        self.client = object() if running else None
        self.init_fail = init_fail
        self.inits = self.closes = 0
        self._cookie_source = "test"
        self.account_status = NS(name="AVAILABLE")
        self.gen_calls = []
        self.gen_script = []   # list of callables(client, files) -> output or raise

    async def init(self, **kw):
        self.inits += 1
        if self.init_fail:
            raise APIError("init failed (test)")
        self._running, self.client = True, object()

    async def close(self, delay=0):
        self.closes += 1
        self._running, self.client = False, None

    def die(self):   # what @running does after exhausting retries
        self._running, self.client = False, None

    async def generate_content(self, prompt, files=None, **kw):
        self.gen_calls.append([f.read() for f in files] if files else None)
        for f in files or []:
            f.close()   # the library closes what it uploads
        step = self.gen_script.pop(0) if self.gen_script else (lambda c: out())
        return step(self)

    def start_chat(self, **kw):
        return FakeChat(self)


class FakeChat:
    def __init__(self, client):
        self.geminiclient, self.cid, self.rcid = client, None, None
        self.sends = []

    async def send_message(self, message, files=None, **kw):
        return await self.geminiclient.generate_content(message, files=files, **kw)


def fail_not_init(c):
    c.die()
    raise APIError(NOT_INIT)


def fail_1167(c):
    c.die()
    raise APIError("Couldn't load conversation. (1167)")


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(server, k) for k in (
            "_client", "_mode", "_init_error", "_last_revive_try", "_last_revive_error", "_last_client_error",
            "_revive_count", "_try_init", "_read_cookies", "FILES_DIR", "REVIVE_COOLDOWN", "_lock")}
        server.get_client = REAL_GET_CLIENT
        server._lock = asyncio.Lock()
        server._chats.clear(); server._chat_levels.clear(); server._send_locks.clear()
        server._mode, server._init_error = "authenticated", None
        server._last_revive_try = server._last_revive_error = server._last_client_error = None
        server._revive_count = 0
        server.REVIVE_COOLDOWN = 30.0
        server._read_cookies = lambda: ("psid-test", "psidts-test")
        self.new_clients = []

        async def fake_try_init(psid, psidts):
            c = FakeClient(running=True)
            self.new_clients.append(c)
            return c
        server._try_init = fake_try_init
        self.tmp = tempfile.TemporaryDirectory()
        server.FILES_DIR = Path(self.tmp.name)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(server, k, v)
        server._chats.clear(); server._chat_levels.clear(); server._send_locks.clear()
        self.tmp.cleanup()

    def run_(self, coro):
        return asyncio.run(coro)


class Liveness(Base):
    def test_client_alive_reads_library_state(self):
        self.assertFalse(server._client_alive(None))
        self.assertTrue(server._client_alive(FakeClient(running=True)))
        c = FakeClient(running=True); c.die()
        self.assertFalse(server._client_alive(c))
        c = FakeClient(running=True); c.client = None      # running flag set but HTTP session gone
        self.assertFalse(server._client_alive(c))

    def test_live_client_returned_untouched(self):
        c = server._client = FakeClient(running=True)
        self.assertIs(self.run_(server.get_client()), c)
        self.assertEqual((c.inits, self.new_clients), (0, []))


class Revive(Base):
    def test_dead_client_revived_by_reinit_of_same_object(self):
        c = server._client = FakeClient(running=True); c.die()
        got = self.run_(server.get_client())
        self.assertIs(got, c)
        self.assertEqual(c.inits, 1)
        self.assertTrue(server._client_alive(c))
        self.assertEqual(self.new_clients, [])
        self.assertEqual(server._revive_count, 1)
        self.assertIsNone(server._last_revive_error)

    def test_reinit_fails_then_new_client_and_chats_rebound(self):
        old = server._client = FakeClient(running=True, init_fail=True)
        ch = old.start_chat()
        server._chats["s1"] = ch
        server._chats["s2"] = ch        # alias of the same conversation
        old.die()
        got = self.run_(server.get_client())
        self.assertEqual(len(self.new_clients), 1)
        self.assertIs(got, self.new_clients[0])
        self.assertIs(server._client, got)
        self.assertIs(ch.geminiclient, got)
        self.assertEqual(old.inits, 1)
        self.assertGreaterEqual(old.closes, 1)
        self.assertEqual(server._mode, "authenticated")

    def test_revive_fails_both_ways_is_clear_error(self):
        c = server._client = FakeClient(running=True, init_fail=True); c.die()

        async def failing_try_init(psid, psidts):
            raise APIError("new client failed (test)")
        server._try_init = failing_try_init
        with self.assertRaises(RuntimeError) as cm:
            self.run_(server.get_client())
        self.assertIn("could not be revived", str(cm.exception))
        self.assertIn("new client failed", server._last_revive_error)
        self.assertIs(server._client, c)     # old object kept; next revive retries it


class Cooldown(Base):
    def _dead_unrevivable(self):
        c = server._client = FakeClient(running=True, init_fail=True); c.die()
        self.tries = 0

        async def failing_try_init(psid, psidts):
            self.tries += 1
            raise APIError("new client failed (test)")
        server._try_init = failing_try_init
        return c

    def test_second_attempt_inside_cooldown_does_not_touch_backend(self):
        c = self._dead_unrevivable()
        with self.assertRaises(RuntimeError):
            self.run_(server.get_client())
        self.assertEqual((c.inits, self.tries), (1, 1))
        with self.assertRaises(RuntimeError) as cm:
            self.run_(server.get_client())
        self.assertIn("next attempt allowed", str(cm.exception))
        self.assertEqual((c.inits, self.tries), (1, 1))   # no new init, no new client

    def test_attempt_allowed_again_after_cooldown(self):
        c = self._dead_unrevivable()
        with self.assertRaises(RuntimeError):
            self.run_(server.get_client())
        server._last_revive_try -= server.REVIVE_COOLDOWN + 1   # pretend the cooldown elapsed
        c.init_fail = False
        self.assertIs(self.run_(server.get_client()), c)
        self.assertEqual(c.inits, 2)
        self.assertIsNone(server._last_revive_error)

    def test_successful_revive_also_starts_cooldown(self):
        c = server._client = FakeClient(running=True); c.die()
        self.run_(server.get_client())
        c.die()
        with self.assertRaises(RuntimeError):
            self.run_(server.get_client())
        self.assertEqual(c.inits, 1)


class AskRetry(Base):
    def _attach(self, name="doc.md", data=b"hello attachment"):
        p = Path(self.tmp.name) / name
        p.write_bytes(data)
        return str(p)

    def test_previously_dead_client_revived_before_ask(self):
        c = server._client = FakeClient(running=True); c.die()
        res = self.run_(server.gemini_ask("hi", files=[self._attach()]))
        self.assertEqual(res.get("text"), "ok", res)
        self.assertEqual(c.inits, 1)
        self.assertEqual(c.gen_calls, [[b"hello attachment"]])

    def test_not_init_retried_once_with_fresh_files(self):
        c = server._client = FakeClient(running=True)
        c.gen_script = [fail_not_init]
        res = self.run_(server.gemini_ask("hi", files=[self._attach()]))
        self.assertEqual(res.get("text"), "ok", res)
        self.assertEqual(c.gen_calls, [[b"hello attachment"], [b"hello attachment"]])   # 2nd got readable copies
        self.assertEqual(c.inits, 1)
        self.assertIn("not initialized", server._last_client_error)

    def test_not_init_twice_gives_up_after_one_retry(self):
        c = server._client = FakeClient(running=True)
        c.gen_script = [fail_not_init, fail_not_init, fail_not_init]
        res = self.run_(server.gemini_ask("hi"))
        self.assertIn("not initialized", res.get("error", ""))
        self.assertEqual(len(c.gen_calls), 2)

    def test_other_errors_not_retried_but_next_request_heals(self):
        c = server._client = FakeClient(running=True)
        c.gen_script = [fail_1167]
        res = self.run_(server.gemini_ask("hi"))
        self.assertIn("1167", res.get("error", ""))
        self.assertEqual(len(c.gen_calls), 1)
        self.assertIn("1167", server._last_client_error)
        # the 1167 path left the client closed (as @running does); the next ask must revive, not fail instantly
        res = self.run_(server.gemini_ask("again", files=[self._attach()]))
        self.assertEqual(res.get("text"), "ok", res)
        self.assertEqual(c.inits, 1)

    def test_not_init_inside_cooldown_returns_clear_error(self):
        c = server._client = FakeClient(running=True)
        server._last_revive_try = time.monotonic()   # loop.time() clock: pretend a revive just happened
        c.gen_script = [fail_not_init]
        res = self.run_(server.gemini_ask("hi"))
        self.assertIn("next attempt allowed", res.get("error", ""))
        self.assertEqual(len(c.gen_calls), 1)
        self.assertEqual(c.inits, 0)


class ChatRetry(Base):
    def test_chat_send_not_init_retried_once(self):
        c = server._client = FakeClient(running=True)
        sid = self.run_(server.gemini_chat_start())["session_id"]
        c.gen_script = [fail_not_init]
        res = self.run_(server.gemini_chat_send(sid, "hello"))
        self.assertEqual(res.get("text"), "ok", res)
        self.assertEqual(len(c.gen_calls), 2)
        self.assertEqual(c.inits, 1)

    def test_chat_send_on_new_client_after_revive(self):
        old = server._client = FakeClient(running=True, init_fail=True)
        sid = self.run_(server.gemini_chat_start())["session_id"]
        old.die()
        res = self.run_(server.gemini_chat_send(sid, "hello"))
        self.assertEqual(res.get("text"), "ok", res)
        new = self.new_clients[0]
        self.assertIs(server._chats[sid].geminiclient, new)
        self.assertEqual((len(old.gen_calls), len(new.gen_calls)), (0, 1))

    def test_chat_send_other_error_single_call(self):
        c = server._client = FakeClient(running=True)
        sid = self.run_(server.gemini_chat_start())["session_id"]
        c.gen_script = [fail_1167]
        res = self.run_(server.gemini_chat_send(sid, "hello"))
        self.assertIn("1167", res.get("error", ""))
        self.assertEqual(len(c.gen_calls), 1)


class Health(Base):
    def test_health_live(self):
        server._client = FakeClient(running=True)
        h = self.run_(server.gemini_health())
        self.assertTrue(h["client_initialised"])
        self.assertEqual(h["mode"], "authenticated")
        self.assertEqual(h["account_status"], "AVAILABLE")
        for k in ("last_client_error", "last_revive_error", "revives"):
            self.assertIn(k, h)

    def test_health_revives_dead_client_and_says_so(self):
        c = server._client = FakeClient(running=True); c.die()
        h = self.run_(server.gemini_health())
        self.assertTrue(h["client_initialised"])
        self.assertEqual(h["revives"], 1)

    def test_health_dead_and_unrevivable_is_false(self):
        c = server._client = FakeClient(running=True, init_fail=True); c.die()

        async def failing_try_init(psid, psidts):
            raise APIError("new client failed (test)")
        server._try_init = failing_try_init
        h = self.run_(server.gemini_health())
        self.assertFalse(h["client_initialised"])
        self.assertEqual(h["mode"], "none")
        self.assertIn("new client failed", h["last_revive_error"])
        h2 = self.run_(server.gemini_health())   # inside cooldown: still false, no new attempt
        self.assertFalse(h2["client_initialised"])
        self.assertIn("next attempt allowed", h2["error"])

    def test_health_reports_last_client_error(self):
        c = server._client = FakeClient(running=True)
        c.gen_script = [fail_1167]
        self.run_(server.gemini_ask("hi"))
        h = self.run_(server.gemini_health())
        self.assertIn("1167", h["last_client_error"])
        self.assertTrue(h["client_initialised"])   # health revived the client the 1167 left closed

    def test_health_never_contains_cookie_values(self):
        server._client = FakeClient(running=True)
        h = self.run_(server.gemini_health())
        self.assertNotIn("psid-test", repr(h))
        self.assertNotIn("psidts-test", repr(h))


if __name__ == "__main__":
    unittest.main()
