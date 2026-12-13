import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from diskcache import Store, cache_key, TTL, MIB


class DiskCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)
        self.key = "a" * 64

    def test_round_trip_and_binding(self):
        data = b"private prefix " + os.urandom(MIB + 32)
        self.store.plain.write_bytes(data)
        self.assertTrue(self.store.save(self.key))
        self.store.clear_temp()
        path = self.store.path(self.key)
        self.assertNotIn(b"private prefix", path.read_bytes())
        other = Store(self.root)
        self.assertTrue(other.restore(self.key))
        self.assertEqual(other.plain.read_bytes(), data)
        other.clear_temp()
        changed = "b" * 64
        path.rename(other.path(changed))
        from cryptography.exceptions import InvalidTag
        with self.assertRaises(InvalidTag):
            other.restore(changed)
        self.assertFalse(other.plain.exists())

    def test_interrupted_save_and_invalid_tag(self):
        self.store.plain.write_bytes(b"message")
        self.store.save(self.key)
        self.store.pending.write_bytes(b"incomplete")
        store = Store(self.root)
        self.assertFalse(store.pending.exists())
        self.assertFalse(store.plain.exists())
        path = store.path(self.key)
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        from cryptography.exceptions import InvalidTag
        with self.assertRaises(InvalidTag):
            store.restore(self.key)
        self.assertFalse(store.plain.exists())

    def test_eviction_and_expiration(self):
        now = time.time()
        for ch, age in [("a", 20), ("b", 10), ("c", TTL+60)]:
            p = self.store.path(ch * 64)
            p.write_bytes(bytes(20))
            os.utime(p, (now-age, now-age))
        self.store.prune()
        self.assertFalse(self.store.path("c"*64).exists())
        Store(self.root, limit=30)
        self.assertFalse(self.store.path(self.key).exists())
        self.assertTrue(self.store.path("b"*64).exists())

    def test_history_and_isolation(self):
        messages = [{"role":"user","content":"x"*5000}]
        def key(version=b"model"):
            return cache_key(version, json.dumps({"messages":messages}).encode())
        original = key()
        self.assertIsNotNone(original)
        messages.append({"role":"assistant","content":"ok"})
        self.assertEqual(original,key())
        self.assertNotEqual(original,key(b"other"))
        self.assertIsNone(cache_key(b"model",b"{}"))

class SchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_switch_exports_old_slot_and_continues_during_encryption(self):
        import asyncio
        from contextlib import asynccontextmanager
        from threading import Event
        from unittest.mock import AsyncMock, Mock
        from gateway import Gateway

        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            release = Event()
            def stalled(key):
                return release.wait(3)

            @asynccontextmanager
            async def post(url, **kwargs):
                yield Mock(read=AsyncMock())

            store.save = Mock(side_effect=stalled)
            g = Gateway(Mock(post=post), store, b"test", 900)
            try:
                async with g.lock:
                    g.schedule("main")
                    await asyncio.wait_for(g.before_chat("child"), 1)
                    self.assertFalse(g.stage_free.is_set())
                    g.schedule("child")
                    await g.before_chat("other")
                    self.assertIsNone(g.pending_key)
            finally:
                release.set()
                await g.close()
            store.save.assert_called_once_with("main")
            self.assertTrue(g.stage_free.is_set())

    async def test_no_switch_save_on_followup_or_unknown_identity(self):
        from gateway import Gateway
        g = Gateway(None, None, b"test", 900)
        for identity in ("main", None):
            g.schedule("main")
            await g.before_chat(identity)
            self.assertIsNone(g.writer)
            self.assertIsNone(g.pending_key)
        await g.close()

    async def test_export_failure_does_not_block_next_chat(self):
        import asyncio
        from unittest.mock import Mock
        from gateway import Gateway
        with TemporaryDirectory() as tmp:
            client = Mock()
            client.post.side_effect = OSError("export failure")
            g = Gateway(client, Store(Path(tmp)), b"test", 900)
            async with g.lock:
                g.schedule("main")
                await asyncio.wait_for(g.before_chat("child"), 1)
            await g.close()
            client.post.assert_called_once()
            self.assertTrue(g.stage_free.is_set())
            self.assertFalse(g.saved)

    def test_short_chats_displace_snapshots_without_triggering_writes(self):
        from diskcache import conversation
        from gateway import Gateway
        g = Gateway(None, None, b"test", 900)
        g.remember("main", True)
        for name in ("b", "c", "b"):
            body = json.dumps({"messages": [{"role":"user","content":name}]}).encode()
            identity, eligible = conversation(g.version, body)
            self.assertFalse(eligible)
            self.assertIsNone(cache_key(g.version, body))
            g.remember(identity, eligible)
        self.assertTrue(g.warm["main"])
        g.remember("third", False)
        self.assertNotIn("main", g.warm)

    def test_recent_access_refreshes_order_and_preserves_restore_eligibility(self):
        from gateway import Gateway
        g = Gateway(None, None, b"test", 900)
        g.remember("a", False)
        self.assertFalse(g.warm.get("a"))
        g.remember("a", True)
        g.remember("b", True)
        g.remember("c", True)
        g.remember("a", False)
        g.remember("d", True)
        self.assertTrue(g.warm["a"])
        self.assertNotIn("b", g.warm)

    async def test_background_save_releases_slot_and_protects_staging_file(self):
        import asyncio
        from contextlib import asynccontextmanager
        from threading import Event
        from unittest.mock import AsyncMock, Mock
        from gateway import Gateway

        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.plain.write_bytes(b"previous")
            store.save("b"*64)
            store.clear_temp()
            started, resume = Event(), Event()
            save = store.save
            restored = []

            def delayed_save(key):
                started.set()
                if not resume.wait(5):
                    raise TimeoutError
                return save(key)

            @asynccontextmanager
            async def post(url, **kwargs):
                if url.endswith("save"):
                    store.plain.write_bytes(b"current")
                else:
                    restored.append(store.plain.read_bytes())
                yield Mock(read=AsyncMock())

            store.save = delayed_save
            g = Gateway(Mock(post=post), store, b"test", 900)
            g.writer = asyncio.create_task(g.checkpoint("a"*64, "save"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertFalse(g.lock.locked())
                async with g.lock:
                    await asyncio.wait_for(g.checkpoint("c"*64, "restore"), 0.5)
                    self.assertEqual(store.plain.read_bytes(), b"current")
                    hit = asyncio.create_task(g.checkpoint("b"*64, "restore"))
                    await asyncio.sleep(0)
                    self.assertFalse(hit.done())
                    resume.set()
                    await asyncio.wait_for(hit, 2)
            finally:
                resume.set()
                await g.close()
            self.assertEqual(restored, [b"previous"])
            self.assertFalse(store.plain.exists())
            self.assertTrue(store.restore("a"*64))
            self.assertEqual(store.plain.read_bytes(), b"current")

    async def test_followup_cancels_pending_save(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from gateway import Gateway
        g = Gateway(None, None, b"test", 900)
        g.checkpoint = AsyncMock()
        with patch("gateway.QUIET_SECONDS", 0.01):
            g.schedule("stale")
            g.cancel_pending()
            g.schedule("fresh")
            await asyncio.sleep(0.1)
            await g.close()
        g.checkpoint.assert_awaited_once_with("fresh", "save")

class DesktopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.parts = [{"type": "text", "text": "system context" * 500},
                      {"type": "text", "text": "alpha"}, {"type": "text", "text": "hello"}]
        self.messages = [{"role": "user", "content": self.parts}]

    def key(self, **options):
        return cache_key(b"version", json.dumps(dict(messages=self.messages, **options)).encode())

    def test_only_history_exports_and_all_text_parts_count(self):
        self.assertIsNone(self.key())
        self.messages += [{"role":"assistant", "content":None, "tool_calls":[{}]},
                          {"role":"tool", "content":"ok"}]
        original = self.key()
        self.assertIsNotNone(original)
        self.messages.append({"role":"user","content":"again"})
        self.assertEqual(self.key(), original)
        self.parts[-2]["text"] = "bravo"
        self.assertNotEqual(self.key(), original)
        self.parts[-2]["text"] = "alpha"
        self.parts[-1]["text"] = "other"
        self.assertNotEqual(self.key(), original)

    def test_opt_out_and_mixed_media(self):
        self.messages.append({"role":"assistant", "content":"done"})
        for opt in ({"cache_prompt":False}, {"store":False}, {"lora":[{}]}):
            self.assertIsNone(self.key(**opt))
        self.parts.append({"type":"image_url"})
        self.assertIsNone(self.key())

    async def test_stop_flushes_once(self):
        from unittest.mock import AsyncMock
        from gateway import Gateway
        g = Gateway(None, None, b"test", 900)
        g.checkpoint = AsyncMock()
        g.schedule("final")
        await g.close(flush=True)
        await g.close(flush=True)
        g.checkpoint.assert_awaited_once_with("final", "save")
