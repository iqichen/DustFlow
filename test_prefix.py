"""Loopback integration tests for the optional cold-slot checkpoint."""
import asyncio
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from gateway import ChatMetrics, CHAT, Gateway, VERSION, backend_session, is_auxiliary_request


class PrefixTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.paths = []
        self.length = 1300
        self.failure = False
        self.prompt = "rendered"

        async def backend(request):
            payload = await request.json()
            self.paths.append((request.path, payload))
            if payload.get("stream"):
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                await response.write(b'data: {"cho')
                await self.resume.wait()
                await response.write(b'ices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
                return response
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
        client = backend_session(server.port, "test")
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

    async def test_backend_disables_connection_reuse(self):
        self.assertTrue(self.g.client.connector.force_close)

    async def test_prime_metrics_and_request_limits(self):
        with patch("builtins.print") as log, patch("gateway.time.time_ns", return_value=1798282572384123456):
            await self.send()
            self.payload.update(max_completion_tokens=123)
            await self.send()
            self.payload.update(max_completion_tokens="private", max_tokens=True)
            await self.send()
        cold, warm, invalid = [json.loads(c.args[0]) for c in log.call_args_list]
        self.assertEqual(cold["started_at_ms"], 1798282572384)
        self.assertEqual(cold["primed_tokens"], 512)
        self.assertGreaterEqual(cold["prime_ms"], 0)
        self.assertIsNone(cold["max_tokens"])
        self.assertEqual(warm["max_tokens"], 123)
        self.assertEqual((warm["prime_ms"], warm["primed_tokens"]), (0, 0))
        self.assertIsNone(invalid["max_tokens"])
        self.assertNotIn("private", str(invalid))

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
                                        idle_remaining_s=None, cache={"enabled": False, "ram_evictions": 0}))
        self.g.ready.set()
        self.g.store = Mock()
        self.g.store.stats.return_value = dict(entries=2, size_mib=3.0, limit_mib=4096.0)
        self.g.on_ram_eviction()
        async with self.g.lock:
            ready = await asyncio.wait_for(self.status(), 2)
        self.assertEqual(ready["state"], "ready")
        self.assertTrue(ready["busy"])
        self.assertTrue(0 < ready["idle_remaining_s"] <= 1800)
        self.assertEqual(ready["cache"], dict(enabled=True, entries=2, size_mib=3.0,
                                             limit_mib=4096.0, saves=0, restores=0, last_event=None,
                                             ram_evictions=1))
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
        self.g.active_key = "main"
        self.payload["max_tokens"] = 64
        await asyncio.wait_for(self.send(), 2)
        self.g.checkpoint.assert_not_awaited()
        self.assertIsNone(self.g.writer)
        self.assertIsNone(self.g.pending_key)
        self.assertIsNone(self.g.active_key)

    async def test_compact_forwards_unchanged_without_slot_io(self):
        self.g.store = Mock()
        self.g.checkpoint = AsyncMock()
        self.g.schedule("main")
        self.payload.update(model="sample-compact", max_tokens=20000)
        self.payload["messages"][0]["content"] = "private" * 1000
        with patch("builtins.print") as log:
            await self.send()
        self.assertEqual(len(self.paths), 1)
        self.g.checkpoint.assert_not_awaited()
        self.assertIsNone(self.g.pending_key)
        self.assertIsNone(self.g.active_key)
        log.assert_called_once()
        line = log.call_args.args[0]
        self.assertEqual(json.loads(line)["model"], "sample-compact")
        self.assertEqual(json.loads(line)["max_tokens"], 20000)
        self.assertEqual(json.loads(line)["primed_tokens"], 0)
        self.assertNotIn("private", line)

    async def test_tool_metrics_are_window_totals_without_content(self):
        with patch("builtins.print") as log:
            await self.send()
            self.payload["messages"].extend([
                {"role": "tool", "content": "private"},
                {"role": "assistant", "content": "excluded"},
                {"role": "tool", "content": [{"type": "text", "text": "统计"},
                                            {"type": "text", "text": "abc"}]},
            ])
            await self.send()
            self.payload.update(model="sample-compact")
            await self.send()
        empty, window, compact = [json.loads(c.args[0]) for c in log.call_args_list]
        keys = ("tool_messages", "tool_chars", "largest_tool_chars")
        self.assertEqual([empty[k] for k in keys], [0, 0, 0])
        self.assertEqual([window[k] for k in keys], [2, 12, 7])
        self.assertNotIn("private", str(window))
        self.assertTrue(all(k not in compact for k in keys))

    async def test_qwen_compact_disables_inherited_effort_only(self):
        self.g.model = "qwen4-35b"
        self.payload.update(model="qwen4-35b-compact", max_tokens=20000,
                            chat_template_kwargs={"enable_thinking": False, "other": 7})
        with patch("builtins.print") as log:
            async with self.client.post(CHAT, json=self.payload) as r:
                self.assertEqual(await r.json(), {"ok": True})
        expected = {**self.payload, "chat_template_kwargs": {
            **self.payload["chat_template_kwargs"], "reasoning_effort": "off"}}
        self.assertEqual(self.paths, [(CHAT, expected)])
        self.assertEqual(json.loads(log.call_args.args[0])["http_status"], 200)

    async def test_explicit_effort_and_non_compact_chats_pass_through(self):
        self.g.model = "qwen4-35b"
        self.g.prefix_checkpoint = 0
        for overrides in ({"reasoning_effort": "low"},
                          {"chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"}},
                          {"chat_template_kwargs": {"enable_thinking": True}},
                          {"chat_template_kwargs": None},
                          {"model": "qwen4-35b", "reasoning_effort": "high"},
                          {"model": "qwen4-35b"}):
            self.payload = {"model": "qwen4-35b-compact", "messages": self.payload["messages"],
                            "chat_template_kwargs": {"enable_thinking": False}, **overrides}
            await self.send()
        self.g.model = "other"
        self.payload["model"] = "other-compact"
        await self.send()

    async def test_partial_sse_reaches_client_before_event_completes(self):
        self.g.prefix_checkpoint = 0
        self.resume = asyncio.Event()
        self.payload.update(model="sample-compact", cache_prompt=False, stream=True)
        with patch("builtins.print") as log:
            response = await self.client.post(CHAT, json=self.payload)
            try:
                first = await asyncio.wait_for(response.content.readexactly(11), 2)
                self.assertEqual(first, b'data: {"cho')
            finally:
                self.resume.set()
            self.assertEqual(await response.read(), b'ices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        log.assert_called_once()
        fields = json.loads(log.call_args.args[0])
        self.assertEqual(fields["model"], "sample-compact")
        self.assertEqual(fields["finish_reason"], "stop")

    async def test_cancel_in_queue_logged_once(self):
        request = Mock(method="POST", path=CHAT, headers={}, read=AsyncMock(return_value=b"{}"))
        with patch("builtins.print") as log:
            async with self.g.lock:
                task = asyncio.create_task(self.g.handle(request))
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        log.assert_called_once()
        fields = json.loads(log.call_args.args[0])
        self.assertTrue(fields["cancelled"])
        self.assertIsNotNone(fields["queue_ms"])
        self.assertIsNone(fields["ttft_ms"])

    def test_metrics_fragmented_sse(self):
        stats = ChatMetrics("sample")
        events = (b'data: {"choices":[{"delta":{"role":"assistant"}}]}\r\n\r\n'
                  b'data: {"choices":[{"delta":{"reasoning_content":"secret"}}]}\n\n'
                  b'data: {"choices":[{"finish_reason":"length"}]}\n\n'
                  b'data: {"choices":[],"usage":{"prompt_tokens":50,"completion_tokens":4,'
                  b'"prompt_tokens_details":{"cached_tokens":42}}}\n\ndata: [DONE]\n\n')
        for byte in events:
            stats.observe(bytes([byte]), True)
        with patch("builtins.print") as log:
            stats.finish()
        log.assert_called_once()
        line = log.call_args.args[0]
        self.assertNotIn("secret", line)
        fields = json.loads(line)
        self.assertEqual(fields["finish_reason"], "length")
        self.assertEqual(fields["cached_tokens"], 42)
        self.assertEqual(fields["prompt_tokens"], 50)
        self.assertEqual(fields["completion_tokens"], 4)
        self.assertIsNotNone(fields["ttft_ms"])
        self.assertFalse(fields["cancelled"])

    def test_first_text_excludes_reasoning_and_tools(self):
        stats = ChatMetrics("sample")
        with patch.object(stats, "elapsed", return_value=10) as clock:
            for delta in ({"reasoning_content": "private"}, {"tool_calls": [{}]}, {"content": "  "}):
                stats.event(json.dumps({"choices": [{"delta": delta}]}))
            self.assertEqual(stats.fields["ttft_ms"], 10)
            self.assertIsNone(stats.fields["first_text_ms"])
            clock.return_value = 2500
            for chunk in (b'data: {"choices":[{"delta":{"con', b'tent":"answer"}}]}\n\n'):
                stats.observe(chunk, True)
            clock.return_value = 3100
            stats.observe(b'data: {"choices":[{"delta":{"content":"more"}}]}\n\n', True)
        self.assertEqual(stats.fields["first_text_ms"], 2500)
        self.assertNotIn("answer", str(stats.fields))

    def test_metrics_nonstream_and_invalid_data(self):
        stats = ChatMetrics("sample")
        stats.observe(b'data: broken\n', True)
        stats.observe(b'{"choices":[{"message":{"content":"secret"},', False)
        stats.observe(b'"finish_reason":"stop"}],"usage":{"completion_tokens":3}}', False)
        with patch("builtins.print") as log:
            stats.finish()
        line = log.call_args.args[0]
        self.assertNotIn("secret", line)
        self.assertEqual(json.loads(line)["finish_reason"], "stop")
        self.assertEqual(json.loads(line)["completion_tokens"], 3)
        self.assertIsNotNone(json.loads(line)["first_text_ms"])

    async def test_disconnect_closes_upstream_and_clears_slot(self):
        async def chunks():
            yield b"data"

        request = Mock(method="POST", path=CHAT, headers={}, query={}, read=AsyncMock(return_value=b"{}"))
        request.transport.is_closing.return_value = False
        self.g.prefix_checkpoint = 0
        self.g.idle = 0
        self.g.client = MagicMock()
        for method in ("prepare", "write", "write_eof"):
            with self.subTest(method=method), patch("gateway.web.StreamResponse") as response:
                self.g.active_key = "main"
                context = MagicMock()
                self.g.client.request.return_value = context
                upstream = context.__aenter__.return_value
                upstream.status = 200
                upstream.headers = {}
                upstream.content = Mock()
                upstream.content.iter_any.return_value = chunks()
                stream = response.return_value
                stream.prepare, stream.write, stream.write_eof = AsyncMock(), AsyncMock(), AsyncMock()
                getattr(stream, method).side_effect = ConnectionResetError()
                with patch("builtins.print") as log:
                    self.assertIs(await self.g.handle(request), stream)
                log.assert_called_once()
                self.assertTrue(json.loads(log.call_args.args[0])["cancelled"])
                context.__aexit__.assert_awaited_once()
                self.assertIsNone(self.g.active_key)
                self.assertFalse(self.g.active_inference)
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
        self.g.store = Mock()
        self.g.store.size.return_value = 0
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
