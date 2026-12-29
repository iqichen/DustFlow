"""Fault injection through a loopback gateway. Only synthetic, disposable slots."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer, TestClient

from diskcache import Store, cache_key
from gateway import CHAT, Gateway, backend_session


class GatewayFaults(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        self.restored = []
        self.requests = []
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()

        async def slots(request):
            name = (await request.json())["filename"]
            path = self.store.root / name
            if request.query["action"] == "save":
                self.assertEqual(path, self.store.pending)
                path.write_bytes(b"synthetic first slot")
            else:
                self.restored.append((name, path.read_bytes()))
            return web.json_response({})

        async def backend(request):
            payload = await request.json()
            self.requests.append(payload)
            if payload.get("test") == "before":
                request.transport.abort()
                return web.Response()
            if payload.get("test") in ("during", "cancel"):
                reply = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await reply.prepare(request)
                await reply.write(b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n')
                self.arrived.set()
                await self.release.wait()
                if request.transport:
                    request.transport.abort()
                return reply
            return web.json_response({"choices":[{"message":{"content":"sentinel"}, "finish_reason":"stop"}]})

        private = web.Application()
        private.router.add_post(CHAT, backend)
        private.router.add_post("/slots/0", slots)
        upstream = TestServer(private)
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)
        session = backend_session(upstream.port, "test")
        self.addAsyncCleanup(session.close)
        self.g = Gateway(session, self.store, b"id", idle=0, prefix_checkpoint=0,
                         model="qwen4-35b", cache_mib=0)
        self.addAsyncCleanup(self.g.close)
        app = web.Application()
        app.router.add_post(CHAT, self.g.handle)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addCleanup(self.release.set)

    async def ok(self, body):
        async with self.client.post(CHAT, json=body) as resp:
            self.assertEqual(resp.status, 200)
            await resp.read()

    async def test_restore_waits_for_own_first_commit_only(self):
        original = {"messages": [{"role": "user", "content": "x"*4100}]}
        key = cache_key(b"id", json.dumps(original).encode())
        started, resume = Event(), Event()
        commit = self.store.commit

        def delay(name):
            started.set()
            if not resume.wait(5):
                raise TimeoutError
            return commit(name)

        self.store.commit = delay
        with patch("builtins.print"):
            try:
                await self.ok(original)
                await self.ok({"messages": [{"role": "user", "content": "other"}]})
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertFalse(self.store.exists(key))
                # An unrelated cold chat must bypass the busy commit entirely.
                await asyncio.wait_for(self.ok({"messages": [{"role":"user","content":"z"*4100}]}), 2)
                entering = asyncio.Event()
                checkpoint = self.g.checkpoint

                async def watch(identity, action, **options):
                    if action == "restore" and identity == key:
                        entering.set()
                    return await checkpoint(identity, action, **options)

                self.g.checkpoint = watch
                task = asyncio.create_task(self.ok(original))
                await asyncio.wait_for(entering.wait(), 2)
            finally:
                resume.set()
            await asyncio.wait_for(task, 3)
            await self.g.writer
        self.assertEqual(self.restored, [(self.store.slot_name(key), b"synthetic first slot")])
        self.assertTrue(self.g.stage_free.is_set())

    async def test_disconnect_before_headers_then_next_request(self):
        with patch("builtins.print") as log:
            async with self.client.post(CHAT, json={"test": "before"}) as resp:
                self.assertEqual(resp.status, 502)
                self.assertNotIn("Traceback", await resp.text())
            await self.ok({})
        self.assertEqual(len(self.requests), 2)
        failed, ok = [json.loads(x.args[0]) for x in log.call_args_list]
        self.assertTrue(failed["backend_disconnected"])
        self.assertFalse(failed["cancelled"])
        self.assertEqual(ok["http_status"], 200)

    async def test_stream_cut_is_not_sent_as_a_successful_eof(self):
        with patch("builtins.print") as log:
            async with self.client.post(CHAT, json={"test": "during"}) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"part", await resp.content.readline())
                self.release.set()
                with self.assertRaises(aiohttp.ClientPayloadError):
                    await asyncio.wait_for(resp.read(), 2)
            await self.ok({})
        failed, ok = [json.loads(x.args[0]) for x in log.call_args_list]
        self.assertTrue(failed["backend_disconnected"])
        self.assertFalse(failed["cancelled"])
        self.assertIsNone(failed["finish_reason"])
        self.assertNotIn("sentinel", str(ok))
        self.assertFalse(self.g.lock.locked())

    async def test_client_cancels_during_stream_and_slot_recovers(self):
        with patch("builtins.print") as log:
            resp = await self.client.post(CHAT, json={"test":"cancel"})
            self.assertIn(b"part", await resp.content.readline())
            resp.close()
            try:
                await asyncio.wait_for(self.ok({}), 2)
            finally:
                self.release.set()
        failed, ok = [json.loads(x.args[0]) for x in log.call_args_list]
        self.assertTrue(failed["cancelled"])
        self.assertFalse(failed.get("backend_disconnected"))
        self.assertEqual(ok["http_status"], 200)
        self.assertIsNone(self.g.pending_key)
