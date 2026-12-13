"""Loopback integration tests for the optional cold-slot checkpoint."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from gateway import CHAT, Gateway, VERSION, is_auxiliary_request


class PrefixTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.paths = []
        self.length = 1300
        self.failure = False
        self.prompt = "rendered"

        async def backend(request):
            payload = await request.json()
            self.paths.append((request.path, payload))
            if request.path == "/apply-template":
                if self.failure:
                    raise web.HTTPBadRequest()
                return web.json_response({"prompt": self.prompt})
            if request.path == "/tokenize":
                return web.json_response({"tokens": list(range(self.length))})
            return web.json_response({"ok": True})

        self.sleeping = False

        async def props(request):
            if self.failure:
                raise web.HTTPServiceUnavailable()
            return web.json_response({"is_sleeping": self.sleeping})

        upstream = web.Application()
        upstream.router.add_get("/props", props)
        upstream.router.add_post("/{path:.*}", backend)
        server = TestServer(upstream)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        client = ClientSession(base_url=server.make_url("/"))
        self.addAsyncCleanup(client.close)
        self.g = Gateway(client, None, b"test", 1800, prefix_checkpoint=512, model="sample")
        self.addAsyncCleanup(self.g.close)
        app = web.Application()
        app.router.add_get("/dustflow/status", self.g.handle)
        app.router.add_post(CHAT, self.g.handle)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.payload = {"messages": [{"role":"user","content":[{"type":"text","text":"hello"}]}]}

    async def send(self):
        r = await self.client.post(CHAT, json=self.payload)
        self.assertEqual(await r.json(), {"ok":True})
        self.assertEqual(self.paths[-1], (CHAT, self.payload))

    async def test_first_only_and_reprime_after_idle(self):
        await self.send()
        await self.send()
        self.assertEqual([p for p,_ in self.paths], ["/apply-template","/tokenize","/completion",CHAT,CHAT])
        self.assertEqual(self.paths[2][1]["prompt"], list(range(512)))
        self.g.last -= 1801
        await self.send()
        self.assertEqual(self.paths[-2][0], "/completion")

    async def status(self):
        response = await self.client.get("/dustflow/status")
        self.assertEqual(response.headers["X-DustFlow-Version"], VERSION)
        return await response.json()

    async def test_status(self):
        self.g.ready.clear()
        starting = await self.status()
        self.assertEqual(starting, dict(version=VERSION, model="sample", context=65536,
                                        state="starting", busy=False, idle_seconds=1800,
                                        idle_remaining_s=None, cache={"enabled": False}))
        self.g.ready.set()
        self.g.store = Mock()
        self.g.store.stats.return_value = dict(entries=2, size_mib=3.0, limit_mib=4096.0)
        async with self.g.lock:
            ready = await asyncio.wait_for(self.status(), 2)
        self.assertEqual(ready["state"], "ready")
        self.assertTrue(ready["busy"])
        self.assertTrue(0 < ready["idle_remaining_s"] <= 1800)
        self.assertEqual(ready["cache"], dict(enabled=True, entries=2, size_mib=3.0,
                                             limit_mib=4096.0, saves=0, restores=0, last_event=None))
        self.sleeping = True
        sleeping = await self.status()
        self.assertEqual(sleeping["state"], "sleeping")
        self.assertIsNone(sleeping["idle_remaining_s"])
        self.failure = True
        self.assertEqual((await self.status())["state"], "unavailable")

    async def test_disabled_sleep_keeps_warm_slot(self):
        self.g.idle = 0
        await self.send()
        self.g.remember("main", True)
        self.g.last -= 3600
        await self.send()
        self.assertTrue(self.g.warm["main"])
        self.assertEqual([p for p, _ in self.paths].count("/completion"), 1)
        self.assertIsNone((await self.status())["idle_remaining_s"])

    async def test_auxiliary_chat_does_not_export(self):
        self.g.store = object()
        self.g.checkpoint = AsyncMock()
        self.g.last = self.g.started_at
        self.g.schedule("main")
        self.payload["max_tokens"] = 64
        await asyncio.wait_for(self.send(), 2)
        self.g.checkpoint.assert_not_awaited()
        self.assertIsNone(self.g.writer)
        self.assertIsNone(self.g.pending_key)

    def test_auxiliary_boundaries(self):
        self.payload["max_tokens"] = 64
        self.assertTrue(is_auxiliary_request(self.payload))
        for value in (65, True, "1", None):
            self.assertFalse(is_auxiliary_request(dict(self.payload, max_tokens=value)))
        self.assertFalse(is_auxiliary_request(dict(self.payload, messages=self.payload["messages"]*2)))
        self.payload["messages"][0]["content"].append({"type":"text", "text":"x"*1495})
        self.assertFalse(is_auxiliary_request(self.payload))

    async def test_short(self):
        self.length = 1023
        await self.send()
        self.assertNotIn("/completion", [p for p,_ in self.paths])

    async def test_backend_failure_falls_back(self):
        self.failure = True
        await self.send()
        self.assertEqual(len(self.paths), 2)

    async def test_restored_slot_is_not_primed(self):
        self.g.store = object()
        self.payload["messages"][0]["content"] = "a"*5000
        self.g.checkpoint = AsyncMock(return_value=True)
        await self.send()
        self.g.checkpoint.assert_awaited_once()
        self.assertEqual(len(self.paths), 1)

    def multipart(self):
        self.g.prefix_checkpoint = "auto"
        block = "a"*4096
        self.payload = {"messages":[{"role":"system","content":"system"},
                                    {"role":"user","content":[{"type":"text","text":block},
                                                              {"type":"text","text":"b"*512}]}]}
        self.prompt = "template" + block + "b"*512

    async def test_auto_uses_rendered_boundary_and_preserves_body(self):
        self.multipart()
        await self.send()
        self.assertEqual(self.paths[1][1]["content"], "template"+"a"*4096)
        self.assertEqual(self.paths[2][1]["prompt"], list(range(1292)))
        self.assertIsNone(self.g.pending_key)

    async def test_ambiguous_boundary_and_small_window_skip_priming(self):
        self.multipart()
        self.prompt *= 2
        await self.send()
        self.g.slot_used = False
        self.multipart()
        self.g.context = 1500
        await self.send()
        self.assertNotIn("/completion", [p for p,_ in self.paths])

    async def test_loading_holds_request_until_ready(self):
        self.g.ready.clear()
        sender = asyncio.create_task(self.send())
        await asyncio.sleep(.05)
        self.assertFalse(self.paths)
        self.g.ready.set()
        await asyncio.wait_for(sender, 2)

    async def test_no_disk_cache_does_not_attempt_restore_or_export(self):
        self.g.checkpoint = AsyncMock()
        self.payload["messages"][0]["content"] = "a"*5000
        await self.send()
        self.g.checkpoint.assert_not_awaited()
        self.assertIsNone(self.g.pending_key)

    async def test_disabled(self):
        self.g.prefix_checkpoint = 0
        await self.send()
        self.assertEqual(len(self.paths), 1)

    async def test_bypass(self):
        for opts in ({"cache_prompt":False}, {"messages":[{"role":"assistant","content":"hi"}]},
                     {"messages":[{"role":"user","content":[{"type":"image_url"}]}]}):
            self.g.slot_used = False
            self.payload = {"messages":[{"role":"user","content":"hi"}], **opts}
            await self.send()
        self.assertEqual(len(self.paths), 3)
