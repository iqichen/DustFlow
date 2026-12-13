"""Loopback streaming gateway. Serialize inference and checkpoint operations on slot 0."""
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import time

import aiohttp
from aiohttp import web
from diskcache import Store, conversation, exclusive, model_id, MIB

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


def initial_text_chat(data):
    """Exclude continuations, multimodal inputs and requests opting out of reuse."""
    if not isinstance(data, dict) or not data.get("cache_prompt", True) or data.get("lora"):
        return False
    messages = data.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("system", "developer", "user"):
            return False
        content = message.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not content:
            return False
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                return False
    return messages[-1]["role"] == "user"


class Gateway:
    def __init__(self, client, store, version, idle, prefix_checkpoint=0):
        self.client = client
        self.store = store
        self.version = version
        self.idle = idle
        self.prefix_checkpoint = prefix_checkpoint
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

    async def prime_prefix(self, body):
        """Seed one earlier recurrent state on a cold slot. Never edit the chat."""
        try:
            data = json.loads(body)
            if not initial_text_chat(data):
                return
            async with self.client.post("/apply-template", json=data, timeout=30) as r:
                r.raise_for_status()
                prompt = (await r.json())["prompt"]
            async with self.client.post("/tokenize", json={
                "content": prompt, "add_special": False, "parse_special": True
            }, timeout=15) as r:
                r.raise_for_status()
                tokens = (await r.json())["tokens"]
            n = self.prefix_checkpoint
            if not isinstance(tokens, list) or len(tokens) < n + 512:
                return
            # One discarded token creates a checkpoint just before the split.
            # The next request is evaluated in full by the normal chat route.
            async with self.client.post("/completion", json={
                "prompt": tokens[:n], "n_predict": 1, "temperature": 0,
                "cache_prompt": True, "stream": False
            }, timeout=120) as r:
                r.raise_for_status()
                await r.read()
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError) as exc:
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
            if self.pending is not timer or self.closing or self.lock.locked():
                return
            if self.writer and not self.writer.done():
                self.schedule(key)
                return
            self.writer = asyncio.create_task(write())

        async def write():
            if self.pending is not timer or self.lock.locked():
                return
            self.cancel_pending()
            if key not in self.saved:
                await self.checkpoint(key, "save")

        timer = asyncio.get_running_loop().call_later(QUIET_SECONDS, start)
        self.pending = timer
        self.pending_key = key

    async def close(self):
        self.closing = True
        self.cancel_pending()
        if self.writer:
            await self.writer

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
        identity, eligible = conversation(self.version, body) if route == CHAT else (None, False)
        key = identity if eligible else None
        async with (nullcontext() if read else self.lock):
            if not read:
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
                    await self.prime_prefix(body)
                if not read and route not in ("/tokenize", "/detokenize", "/apply-template"):
                    self.slot_used = True
                async with self.client.request(
                    request.method, route, params=request.query, data=body or None,
                    headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
                ) as upstream:
                    response = web.StreamResponse(status=upstream.status, headers={
                        "Content-Type": upstream.headers.get("Content-Type", "application/json"),
                        "Cache-Control": "no-store",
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
                    return response
            except aiohttp.ClientConnectorError:
                raise web.HTTPServiceUnavailable(text="Model server starting")
            finally:
                if not read:
                    self.last = time.monotonic()


async def serve(port, cmd, idle, root=None, *, prefix_checkpoint=0):
    root = root or Path(os.environ["LOCALAPPDATA"]) / "DustFlow" / "cache-v1"
    with exclusive(root):
        store = Store(root)
        version = model_id(cmd)
        with socket.socket() as s:
            s.bind((HOST, 0))
            backend = s.getsockname()[1]
        args = cmd.copy()
        args[args.index("--port")+1] = str(backend)
        args += ["--slot-save-path", str(store.stage)]
        token = secrets.token_hex(32)
        async with aiohttp.ClientSession(
            f"http://{HOST}:{backend}", headers={"Authorization": "Bearer " + token},
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
        ) as client:
            gateway = Gateway(client, store, version, idle, prefix_checkpoint)
            app = web.Application(client_max_size=64*MIB)
            app.router.add_route("*", "/{tail:.*}", gateway.handle)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
            await runner.setup()
            proc = None
            try:
                await web.TCPSite(runner, HOST, port).start()
                proc = subprocess.Popen(args, env={**os.environ, "LLAMA_API_KEY": token})
                while proc.poll() is None:
                    await asyncio.sleep(.25)
                return proc.returncode
            finally:
                await gateway.close()
                await runner.cleanup()
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait()
                store.clear_temp()
