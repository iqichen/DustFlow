"""Loopback integration tests for the optional cold-slot checkpoint."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from gateway import CHAT, Gateway


class PrefixTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.paths = []
        self.length = 1300
        self.failure = False

        async def backend(request):
            payload = await request.json()
            self.paths.append((request.path, payload))
            if request.path == "/apply-template":
                if self.failure:
                    raise web.HTTPBadRequest()
                return web.json_response({"prompt": "rendered"})
            if request.path == "/tokenize":
                return web.json_response({"tokens": list(range(self.length))})
            return web.json_response({"ok": True})

        upstream = web.Application()
        upstream.router.add_post("/{path:.*}", backend)
        server = TestServer(upstream)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        client = ClientSession(base_url=server.make_url("/"))
        self.addAsyncCleanup(client.close)
        self.g = Gateway(client, None, b"test", 900, prefix_checkpoint=512)
        self.addAsyncCleanup(self.g.close)
        app = web.Application()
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
        self.g.last -= 901
        await self.send()
        self.assertEqual(self.paths[-2][0], "/completion")

    async def test_short(self):
        self.length = 1023
        await self.send()
        self.assertNotIn("/completion", [p for p,_ in self.paths])

    async def test_backend_failure_falls_back(self):
        self.failure = True
        await self.send()
        self.assertEqual(len(self.paths), 2)

    async def test_restored_slot_is_not_primed(self):
        self.payload["messages"][0]["content"] = "a"*5000
        self.g.checkpoint = AsyncMock(return_value=True)
        await self.send()
        self.g.checkpoint.assert_awaited_once()
        self.assertEqual(len(self.paths), 1)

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
