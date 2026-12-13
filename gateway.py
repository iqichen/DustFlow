"""Loopback streaming gateway. Serialize inference and checkpoint operations on slot 0."""
import asyncio
from contextlib import nullcontext
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import time

import aiohttp
from aiohttp import web
import win32event
from dustflow import VERSION
from lifecycle import event_name
from diskcache import Store, candidate, chat_request, exclusive, model_id, MIB

HOST = "127.0.0.1"
CHAT = "/v1/chat/completions"
READ = {"/health", "/v1/models", "/models", "/props"}
WRITE = {CHAT, "/v1/completions", "/v1/responses", "/v1/embeddings",
         "/completion", "/tokenize", "/detokenize", "/apply-template"}
SAVE_INTERVAL = 60
QUIET_SECONDS = 3
# With 768 MiB of prompt cache, three other chats evicted the original
# even at ~830 tokens each. This estimates residency, not cache validity.
RECENT_CHATS = 3


def shared_block(data):
    """The leading text block of a multipart first turn often spans workspaces."""
    messages = data["messages"]
    if len(messages) < 2 or not all(m.get("role") in ("system", "developer") for m in messages[:-1]):
        return None
    parts = messages[-1]["content"]
    if (not isinstance(parts, list) or len(parts) < 2 or len(parts[0]["text"]) < 1024
            or sum(len(p["text"]) for p in parts[1:]) < 256):
        return None
    return parts[0]["text"]


class Gateway:
    def __init__(self, client, store, version, idle, prefix_checkpoint="auto", context=65536):
        self.client = client
        self.store = store
        self.version = version
        self.idle = idle
        self.prefix_checkpoint = prefix_checkpoint
        self.context = context
        self.slot_used = False
        self.lock = asyncio.Lock()
        # The slot can serve new requests while the exported file is encrypted.
        self.stage_free = asyncio.Event()
        self.stage_free.set()
        self.last = 0
        self.warm = {}
        self.saved = {}
        self.pending = None
        self.pending_key = None
        self.writer = None
        self.closing = False
        self.ready = asyncio.Event()
        self.ready.set()

    async def prime_prefix(self, data):
        """Seed one earlier recurrent state on a cold slot. Never edit the chat."""
        try:
            if not data or not data["messages"] or data["messages"][-1].get("role") != "user":
                return
            if any(m.get("role") not in ("system", "developer", "user") for m in data["messages"]):
                return
            auto = self.prefix_checkpoint == "auto"
            block = shared_block(data) if auto else None
            if auto and not block:
                return
            async with self.client.post("/apply-template", json=data, timeout=30) as r:
                r.raise_for_status()
                prompt = (await r.json())["prompt"]
            if auto:
                # Use the rendered template. Never infer token offsets from character counts.
                if prompt.count(block) != 1:
                    return
                prompt = prompt[:prompt.index(block) + len(block)]
            async with self.client.post("/tokenize", json={
                "content": prompt, "add_special": False, "parse_special": True
            }, timeout=15) as r:
                r.raise_for_status()
                tokens = (await r.json())["tokens"]
            if not isinstance(tokens, list):
                return
            n = len(tokens) - 8 if auto else self.prefix_checkpoint
            if n < 512 or n > self.context - 512 or (not auto and len(tokens) < n + 512):
                return
            # One discarded token creates a checkpoint just before the split.
            # The next request is evaluated in full by the normal chat route.
            async with self.client.post("/completion", json={
                "prompt": tokens[:n], "n_predict": 1, "temperature": 0,
                "cache_prompt": True, "stream": False
            }, timeout=120) as r:
                r.raise_for_status()
                await r.read()
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as exc:
            print(f"DustFlow prefix: skipped ({type(exc).__name__})", flush=True)

    def remember(self, identity, eligible):
        if identity is None:
            return
        previous = self.warm.pop(identity, False)
        self.warm[identity] = previous or eligible
        if len(self.warm) > RECENT_CHATS:
            del self.warm[next(iter(self.warm))]

    def cancel_pending(self):
        if self.pending:
            self.pending.cancel()
            self.pending = None
        self.pending_key = None

    async def before_chat(self, identity):
        # Caller owns the slot. Only wait for export; encryption can run
        # alongside inference. Never queue another export behind a busy disk.
        old = self.pending_key
        self.cancel_pending()
        if (self.closing or not old or not identity or old == identity
                or old in self.saved or (self.writer and not self.writer.done())):
            return
        exported = asyncio.Event()
        self.writer = asyncio.create_task(self.checkpoint(old, "save", exported=exported))
        try:
            await exported.wait()
        except asyncio.CancelledError:
            # A disconnected caller must not release the slot mid-export.
            await exported.wait()
            raise

    def schedule(self, key):
        def start():
            if self.pending is not timer or self.closing:
                return
            if self.lock.locked() or (self.writer and not self.writer.done()):
                self.schedule(key)
                return
            self.writer = asyncio.create_task(write())

        async def write():
            if self.pending is not timer or self.closing:
                return
            if self.lock.locked():
                self.schedule(key)
                return
            self.cancel_pending()
            if key not in self.saved:
                await self.checkpoint(key, "save")

        timer = asyncio.get_running_loop().call_later(QUIET_SECONDS, start)
        self.pending = timer
        self.pending_key = key

    async def close(self, flush=False):
        self.closing = True
        self.ready.set()
        async with (self.lock if flush else nullcontext()):
            key = self.pending_key
            self.cancel_pending()
        if self.writer:
            await self.writer
        if flush and key and key not in self.saved:
            await self.checkpoint(key, "save")

    async def checkpoint(self, key, action, *, exported=None):
        # Restores are called with the slot locked. An absent key must never
        # queue behind an unrelated background write.
        store = self.store
        if action == "restore" and not self.stage_free.is_set():
            if not store.path(key).exists():
                return
            await self.stage_free.wait()
        try:
            if action == "save" and shutil.disk_usage(store.root).free < store.limit + 512*MIB:
                return
            if action == "restore":
                if not await asyncio.to_thread(store.restore, key):
                    return
                if shutil.disk_usage(store.root).free < 512*MIB:
                    return
            async with (self.lock if action == "save" and exported is None else nullcontext()):
                async with self.client.post("/slots/0?action=" + action,
                                            json={"filename": store.plain.name}, timeout=90) as r:
                    r.raise_for_status()
                    await r.read()
                if action == "save":
                    self.stage_free.clear()
                    if exported is not None:
                        exported.set()
            if action == "save":
                if not await asyncio.to_thread(store.save, key):
                    return
                self.saved[key] = time.monotonic()
            print(f"DustFlow cache: {action} OK", flush=True)
            return True
        except Exception as exc:
            print(f"DustFlow cache: {action} skipped ({type(exc).__name__})", flush=True)
        finally:
            try:
                store.clear_temp()
            except OSError as exc:
                print(f"DustFlow cache: temporary file cleanup failed ({exc})", flush=True)
            finally:
                if action == "save":
                    self.stage_free.set()
                    if exported is not None:
                        exported.set()

    async def handle(self, request):
        route = request.path
        read = request.method == "GET" and route in READ
        if not read and not (request.method == "POST" and route in WRITE):
            raise web.HTTPNotFound()
        if request.headers.get("Origin") not in (None, f"http://{HOST}:{request.url.port}"):
            raise web.HTTPForbidden()
        body = await request.read()
        data = chat_request(body) if route == CHAT else None
        identity, eligible = candidate(self.version, data) if self.store is not None else (None, False)
        key = identity if eligible else None
        inference = not read and route not in ("/tokenize", "/detokenize", "/apply-template")
        if not read:
            await self.ready.wait()
        async with (nullcontext() if read else self.lock):
            if self.closing:
                raise web.HTTPServiceUnavailable(text="DustFlow stopping")
            if inference:
                if request.transport is None or request.transport.is_closing():
                    raise web.HTTPBadRequest(text="Client disconnected")
                if time.monotonic() - self.last >= self.idle:
                    self.warm.clear()
                    self.cancel_pending()
                    self.slot_used = False
                if route == CHAT:
                    await self.before_chat(identity)
                else:
                    self.cancel_pending()
            try:
                if key and not self.warm.get(key) and await self.checkpoint(key, "restore"):
                    self.slot_used = True
                if route == CHAT and self.prefix_checkpoint and not self.slot_used:
                    await self.prime_prefix(data)
                if request.transport is None or request.transport.is_closing():
                    raise web.HTTPBadRequest(text="Client disconnected")
                if inference:
                    self.slot_used = True
                async with self.client.request(
                    request.method, route, params=request.query, data=body or None,
                    headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
                ) as upstream:
                    response = web.StreamResponse(status=upstream.status, headers={
                        "Content-Type": upstream.headers.get("Content-Type", "application/json"),
                        "Cache-Control": "no-store",
                        "X-DustFlow-Version": VERSION,
                    })
                    await response.prepare(request)
                    async for chunk in upstream.content.iter_any():
                        await response.write(chunk)
                    await response.write_eof()
                    if upstream.status == 200:
                        self.remember(identity, eligible)
                    if key and upstream.status == 200:
                        now = time.monotonic()
                        self.saved = {k: t for k, t in self.saved.items() if now - t < SAVE_INTERVAL}
                        if key not in self.saved and not self.closing:
                            self.schedule(key)
                        elif key not in self.saved:
                            self.pending_key = key
                    return response
            except aiohttp.ClientConnectorError:
                raise web.HTTPServiceUnavailable(text="Model server not available")
            finally:
                if inference:
                    self.last = time.monotonic()


async def serve(port, cmd, idle, root=None, *, prefix_checkpoint="auto", disk=True):
    root = root or Path(os.environ["LOCALAPPDATA"]) / "DustFlow" / "cache-v1"
    with (exclusive(root) if disk else nullcontext()):
        store = Store(root) if disk else None
        version = model_id(cmd) if disk else b""
        with socket.socket() as s:
            s.bind((HOST, 0))
            backend = s.getsockname()[1]
        args = cmd.copy()
        args[args.index("--port")+1] = str(backend)
        if store:
            args += ["--slot-save-path", str(store.stage)]
        token = secrets.token_hex(32)
        async with aiohttp.ClientSession(
            f"http://{HOST}:{backend}", headers={"Authorization": "Bearer " + token},
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
        ) as client:
            gateway = Gateway(client, store, version, idle, prefix_checkpoint, int(cmd[cmd.index("-c")+1]))
            gateway.ready.clear()
            app = web.Application(client_max_size=64*MIB)
            app.router.add_route("*", "/{tail:.*}", gateway.handle)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
            await runner.setup()
            proc = None
            stopping = False
            try:
                await web.TCPSite(runner, HOST, port).start()
                event = win32event.CreateEvent(None, True, False, event_name(port))
                proc = subprocess.Popen(args, env={**os.environ, "LLAMA_API_KEY": token})
                while proc.poll() is None:
                    if win32event.WaitForSingleObject(event, 0) == win32event.WAIT_OBJECT_0:
                        stopping = True
                        return 0
                    if not gateway.ready.is_set():
                        try:
                            async with client.get("/health", timeout=2) as r:
                                if r.status == 200:
                                    gateway.ready.set()
                                    print(f"DustFlow {VERSION} ready | http://{HOST}:{port}/v1", flush=True)
                        except (aiohttp.ClientError, TimeoutError):
                            pass
                    await asyncio.sleep(.25)
                return proc.returncode
            finally:
                try:
                    await gateway.close(flush=stopping)
                    await runner.cleanup()
                finally:
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                        proc.wait()
                    if store:
                        store.clear_temp()
