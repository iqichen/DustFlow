"""Loopback streaming gateway. Serialize inference and checkpoint operations on slot 0."""
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time

import aiohttp
from aiohttp import web
import win32event
from dustflow import VERSION, LOGS_DIR
from lifecycle import event_name, rotate_log
from diskcache import Store, candidate, cacheable_chat, decode_chat, exclusive, model_id, MIB, LIMIT

HOST = "127.0.0.1"
CHAT = "/v1/chat/completions"
READ = {"/dustflow/status", "/health", "/v1/models", "/models", "/props"}
WRITE = {CHAT, "/v1/completions", "/v1/responses", "/v1/embeddings",
         "/completion", "/tokenize", "/detokenize", "/apply-template"}
SAVE_INTERVAL = 180
QUIET_SECONDS = 10
# Fallback for profiles without an explicit RAM budget.
RECENT_CHATS = 3
EVICTION = re.compile(rb"removing oldest entry \(size = ([0-9.]+) MiB\)")


def forward_log(pipe, log, loop, gateway):
    for line in pipe:
        if log is not None:
            try:
                log.write(line)
                log.flush()
            except OSError as exc:
                # Keep draining stdout so a full disk cannot stall inference.
                print(f"DustFlow: backend log write failed ({exc})", flush=True)
                log = None
        if b"removing oldest entry" in line:
            match = EVICTION.search(line)
            try:
                size = float(match[1]) if match else None
            except ValueError:
                size = None
            loop.call_soon_threadsafe(gateway.on_ram_eviction, size)


def message_length(message):
    content = message.get("content") or ""
    return len(content) if isinstance(content, str) else sum(len(part["text"]) for part in content)


def is_auxiliary_request(data):
    if not data or type(data.get("max_tokens")) is not int or data["max_tokens"] > 64:
        return False
    messages = data.get("messages")
    if not isinstance(messages, list) or len(messages) != 1:
        return False
    return message_length(messages[0]) < 1500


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


class ChatMetrics:
    """Observe a copy of each forwarded SSE line. Never log request or response text."""

    def __init__(self, model):
        self.start = time.monotonic()
        self.queued = None
        self.pending = bytearray()
        self.fields = dict(request_id=secrets.token_hex(8), model=model, queue_ms=None,
                           started_at_ms=time.time_ns() // 1_000_000, max_tokens=None,
                           prime_ms=0, primed_tokens=0,
                           snapshot_ms=0, ttft_ms=None, first_text_ms=None,
                           prompt_tokens=None, cached_tokens=None,
                           completion_tokens=None, finish_reason=None, cancelled=False)

    def elapsed(self):
        return round((time.monotonic() - self.start) * 1000)

    def observe(self, chunk, sse):
        if not sse:
            self.pending.extend(chunk)
            return
        for part in chunk.splitlines(keepends=True):
            self.pending.extend(part)
            if part.endswith((b"\n", b"\r")):
                if self.pending.startswith(b"data:"):
                    self.event(self.pending[5:])
                self.pending.clear()

    def event(self, raw):
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        choices = event.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choice = choices[0]
            delta = choice.get("delta") or choice.get("message")
            if (self.fields["ttft_ms"] is None and isinstance(delta, dict)
                    and any(delta.get(k) for k in ("content", "reasoning_content", "tool_calls"))):
                self.fields["ttft_ms"] = self.elapsed()
            # A tool call or reasoning delta can precede user-facing text by minutes.
            if self.fields["first_text_ms"] is None and isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str) and content.strip():
                    self.fields["first_text_ms"] = self.elapsed()
            reason = choice.get("finish_reason")
            if reason in ("stop", "length", "tool_calls", "function_call", "content_filter"):
                self.fields["finish_reason"] = reason
        usage = event.get("usage")
        if isinstance(usage, dict):
            details = usage.get("prompt_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else usage.get("cached_tokens")
            for key, value in (("prompt_tokens", usage.get("prompt_tokens")),
                               ("completion_tokens", usage.get("completion_tokens")),
                               ("cached_tokens", cached)):
                if type(value) is int:
                    self.fields[key] = value

    def finish(self):
        if self.queued is not None and self.fields["queue_ms"] is None:
            self.fields["queue_ms"] = round((time.monotonic() - self.queued) * 1000)
        if self.pending:
            self.event(self.pending[5:] if self.pending.startswith(b"data:") else self.pending)
        try:
            print(json.dumps(dict(self.fields, total_ms=self.elapsed()), separators=(",", ":")), flush=True)
        except OSError:
            pass  # A failed log write must not break a completed response.


class Gateway:
    def __init__(self, client, store, version, idle, prefix_checkpoint="auto", context=65536,
                 model="", cache_mib=None):
        self.client = client
        self.store = store
        self.version = version
        self.idle = idle
        self.prefix_checkpoint = prefix_checkpoint
        self.context = context
        self.model = model
        self.started_at = time.monotonic()
        self.cache_saves = self.cache_restores = 0
        self.last_cache_event = None
        self.active_inference = False
        self.slot_used = False
        self.lock = asyncio.Lock()
        # The slot can serve new requests while the exported file is committed.
        self.stage_free = asyncio.Event()
        self.committing_key = None
        self.stage_free.set()
        self.last = 0
        self.warm = {}
        self.active_key = None
        self.cache_mib = cache_mib
        self.ram_sizes = {}
        self.ram_evictions = 0
        self.saved = {}
        self.pending = None
        self.pending_key = None
        self.writer = None
        self.closing = False
        self.ready = asyncio.Event()
        self.ready.set()

    async def status(self):
        state = "starting"
        if self.ready.is_set():
            try:
                async with self.client.get("/props", timeout=2) as response:
                    response.raise_for_status()
                    props = await response.json()
                    state = "sleeping" if props.get("is_sleeping") else "ready"
                    if state == "sleeping" and not self.lock.locked():
                        self.reset_slot()
            except (aiohttp.ClientError, OSError, ValueError, AttributeError, TimeoutError, RuntimeError):
                state = "unavailable"
        remaining = None
        if self.idle > 0 and state == "ready":
            remaining = max(0, int(self.idle - (time.monotonic() - (self.last or self.started_at))))
        cache = {"enabled": False}
        if self.store is not None:
            stats = await asyncio.to_thread(self.store.stats)
            cache = dict(enabled=True, **stats,
                         saves=self.cache_saves, restores=self.cache_restores,
                         last_event=self.last_cache_event)
        cache["ram_evictions"] = self.ram_evictions
        return web.json_response(dict(version=VERSION, state=state, model=self.model,
                                      context=self.context, busy=self.lock.locked(),
                                      idle_seconds=self.idle, idle_remaining_s=remaining, cache=cache),
                                 headers={"X-DustFlow-Version": VERSION, "Cache-Control": "no-store"})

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
                return n
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as exc:
            print(f"DustFlow prefix: skipped ({type(exc).__name__})", flush=True)

    def reset_slot(self):
        self.active_key = None
        self.slot_used = False
        self.warm.clear()
        self.ram_sizes.clear()
        self.cancel_pending()

    def forget(self, key):
        self.warm.pop(key, None)
        self.ram_sizes.pop(key, None)

    def on_ram_eviction(self, evicted_mib=None):
        self.ram_evictions += 1
        oldest = next((k for k in self.warm if k != self.active_key), None)
        self.forget(oldest)
        # Backend logs carry no identity. A large entry may belong to any long chat.
        if evicted_mib is not None and evicted_mib >= 256:
            for key in list(self.warm):
                if key != self.active_key and self.warm[key]:
                    self.forget(key)

    def trim_ram(self):
        if self.cache_mib is None:
            if len(self.warm) > RECENT_CHATS:
                self.forget(next(iter(self.warm)))
            return
        total = sum(self.ram_sizes.values())
        while self.warm and (not self.cache_mib or total > self.cache_mib * MIB):
            oldest = next(iter(self.warm))
            total -= self.ram_sizes[oldest]
            self.forget(oldest)

    def remember(self, identity, eligible, size_bytes=None):
        if identity is None:
            return
        previous = self.warm.pop(identity, False)
        self.warm[identity] = previous or eligible
        self.ram_sizes[identity] = size_bytes or self.ram_sizes.get(identity, 256 * MIB)
        self.trim_ram()

    def recently_saved(self, key):
        if key not in self.saved:
            return False
        if time.monotonic() - self.saved[key] < SAVE_INTERVAL and self.store.exists(key):
            return True
        del self.saved[key]
        return False

    def cancel_pending(self):
        if self.pending:
            self.pending.cancel()
            self.pending = None
        self.pending_key = None

    async def before_chat(self, identity, data=None):
        # Caller owns the slot. Only wait for export; commit can run
        # alongside inference. Never queue another export behind a busy disk.
        old = self.pending_key
        self.cancel_pending()
        if (is_auxiliary_request(data) or self.closing or not old or not identity or old == identity
                or self.recently_saved(old) or (self.writer and not self.writer.done())):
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
            if not self.recently_saved(key):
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
        if flush and key and not self.recently_saved(key):
            await self.checkpoint(key, "save")

    async def checkpoint(self, key, action, *, exported=None):
        # Restores are called with the slot locked. An absent key must never
        # queue behind an unrelated background write.
        store = self.store
        owns_pending = False
        try:
            if action == "restore":
                # First save may still be in pending.slot before its atomic rename.
                if key != self.committing_key and not store.exists(key):
                    return
                if not self.stage_free.is_set():
                    await self.stage_free.wait()
                    if not store.exists(key):
                        return
                async with self.client.post("/slots/0?action=restore",
                                            json={"filename": store.slot_name(key)}, timeout=90) as r:
                    r.raise_for_status()
                    await r.read()
                store.touch(key)
                self.cache_restores += 1
                self.last_cache_event = "restore_ok"
                return True

            # before_chat already holds the slot lock through exported.set().
            async with (self.lock if exported is None else nullcontext()):
                await self.stage_free.wait()
                owns_pending = True
                minimum = max(1024 * MIB, int(store.size(key) * 1.2) + 512 * MIB)
                if shutil.disk_usage(store.root).free < minimum:
                    return
                async with self.client.post("/slots/0?action=save",
                                            json={"filename": store.pending.name}, timeout=90) as r:
                    r.raise_for_status()
                    await r.read()
                self.committing_key = key
                self.stage_free.clear()
                if exported is not None:
                    exported.set()
            # Cancellation cannot stop a worker thread. Keep pending.slot reserved
            # until the rename and eviction have actually finished.
            commit = asyncio.create_task(asyncio.to_thread(store.commit, key))
            try:
                committed = await asyncio.shield(commit)
            except asyncio.CancelledError:
                await commit
                raise
            finally:
                for evicted in store.last_evicted:
                    self.saved.pop(evicted, None)
            if committed:
                if key not in store.last_evicted:
                    self.saved[key] = time.monotonic()
                if key in self.warm:
                    self.ram_sizes[key] = store.size(key) or self.ram_sizes[key]
                    self.trim_ram()
                self.cache_saves += 1
                self.last_cache_event = "save_ok"
                return True
        except Exception as exc:
            print(f"DustFlow cache: {action} skipped ({type(exc).__name__})", flush=True)
        finally:
            if owns_pending:
                try:
                    store.clear_temp()
                except OSError as exc:
                    print(f"DustFlow cache: temporary file cleanup failed ({exc})", flush=True)
                finally:
                    self.committing_key = None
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
        if route == "/dustflow/status":
            return await self.status()
        if route != CHAT:
            return await self.forward(request, None)
        metrics = ChatMetrics(self.model)
        try:
            return await self.forward(request, metrics)
        except (asyncio.CancelledError, ConnectionResetError):
            metrics.fields["cancelled"] = True
            raise
        except web.HTTPBadRequest:
            metrics.fields["cancelled"] = request.transport is None or request.transport.is_closing()
            raise
        finally:
            metrics.finish()

    async def forward(self, request, metrics):
        route = request.path
        read = request.method == "GET"
        body = await request.read()
        data = decode_chat(body) if metrics else None
        if data:
            limit = data.get("max_tokens")
            if type(limit) is not int:
                limit = data.get("max_completion_tokens")
            if type(limit) is int:
                metrics.fields["max_tokens"] = limit
        if data and data.get("model") == self.model + "-compact":
            # Native alias, same slot. Never export, restore or prime a summary.
            metrics.fields["model"] = self.model + "-compact"
            # Qwen Desktop disables thinking for summaries. Swift's template
            # rejects that flag together with the server's inherited high effort.
            template = data.get("chat_template_kwargs")
            if (self.model == "qwen4-35b" and isinstance(template, dict)
                    and template.get("enable_thinking") is False
                    and "reasoning_effort" not in data and "reasoning_effort" not in template):
                template["reasoning_effort"] = "off"
                body = json.dumps(data, separators=(",", ":")).encode()
            data = None
        data = cacheable_chat(data)
        if data and metrics:
            # Whole input window, including prior rounds. Never log tool text or names.
            sizes = [message_length(m) for m in data["messages"] if m.get("role") == "tool"]
            metrics.fields.update(tool_messages=len(sizes), tool_chars=sum(sizes),
                                  largest_tool_chars=max(sizes, default=0))
        identity, eligible = candidate(self.version, data) if self.store is not None else (None, False)
        key = identity if eligible else None
        inference = not read and route not in ("/tokenize", "/detokenize", "/apply-template")
        if metrics:
            metrics.queued = time.monotonic()
        if not read:
            await self.ready.wait()
        async with (nullcontext() if read else self.lock):
            if metrics:
                metrics.fields["queue_ms"] = round((time.monotonic() - metrics.queued) * 1000)
            if self.closing:
                raise web.HTTPServiceUnavailable(text="DustFlow stopping")
            completed = None
            response = None
            try:
                if inference:
                    if request.transport is None or request.transport.is_closing():
                        raise web.HTTPBadRequest(text="Client disconnected")
                    if self.idle > 0 and time.monotonic() - self.last >= self.idle:
                        self.reset_slot()
                    snapshot = time.monotonic()
                    if route == CHAT:
                        await self.before_chat(identity, data)
                    else:
                        self.cancel_pending()
                    self.active_inference = True
                if (key and key != self.active_key and not self.warm.get(key)
                        and await self.checkpoint(key, "restore")):
                    self.active_key = key
                    self.slot_used = True
                if metrics:
                    metrics.fields["snapshot_ms"] = round((time.monotonic() - snapshot) * 1000)
                if data and self.prefix_checkpoint and not self.slot_used:
                    started = time.monotonic()
                    primed = await self.prime_prefix(data)
                    if primed:
                        metrics.fields["prime_ms"] = round((time.monotonic() - started) * 1000)
                        metrics.fields["primed_tokens"] = primed
                if request.transport is None or request.transport.is_closing():
                    raise web.HTTPBadRequest(text="Client disconnected")
                if inference:
                    self.slot_used = True
                    # Once inference starts the previous slot can enter the backend LRU.
                    self.active_key = None
                async with self.client.request(
                    request.method, route, params=request.query, data=body or None,
                    headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
                ) as upstream:
                    if metrics:
                        metrics.fields["http_status"] = upstream.status
                    response = web.StreamResponse(status=upstream.status, headers={
                        "Content-Type": upstream.headers.get("Content-Type", "application/json"),
                        "Cache-Control": "no-store",
                        "X-DustFlow-Version": VERSION,
                    })
                    try:
                        sse = "text/event-stream" in upstream.headers.get("Content-Type", "").lower()
                        await response.prepare(request)
                        async for chunk in upstream.content.iter_any():
                            await response.write(chunk)
                            if metrics:
                                metrics.observe(chunk, sse)
                        await response.write_eof()
                    except (aiohttp.ClientConnectionResetError, ConnectionResetError):
                        if metrics:
                            metrics.fields["cancelled"] = True
                        return response
                if identity and upstream.status == 200 and not is_auxiliary_request(data):
                    size = self.store.size(identity)
                    if not size:
                        # Allow for recurrent state plus roughly 16 KiB per input character.
                        length = sum(map(message_length, data["messages"]))
                        size = 256 * MIB + length * 16 * 1024
                    self.remember(identity, eligible, size)
                    if key and not self.recently_saved(key):
                        if self.closing:
                            self.pending_key = key
                        else:
                            self.schedule(key)
                    completed = identity
                return response
            except aiohttp.ClientConnectorError:
                raise web.HTTPServiceUnavailable(text="Model server not available")
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as exc:
                if metrics:
                    metrics.fields["backend_disconnected"] = True
                if response is None or not response.prepared:
                    raise web.HTTPBadGateway(text="Model server disconnected") from exc
                # Headers already reached the client. A normal EOF would falsely
                # certify this truncated stream as a complete response.
                response.force_close()
                if request.transport is not None:
                    request.transport.close()
                return response
            finally:
                if inference:
                    self.active_key = completed
                    if completed is None:
                        self.forget(identity)
                    self.active_inference = False
                    self.last = time.monotonic()


def cache_root(root):
    return Path(root) if root else Path(os.environ["LOCALAPPDATA"]) / "DustFlow" / "cache-v2"


def backend_command(cmd, *, disk, root=None):
    """Build the same private server command for check and serve."""
    args = cmd.copy()
    with socket.socket() as s:
        s.bind((HOST, 0))
        args[args.index("--port")+1] = str(s.getsockname()[1])
    if "--alias" in args:
        index = args.index("--alias") + 1
        name = args[index].split(",")[0]
        args[index] = f"{name},{name}-compact"
    if disk:
        args += ["--slot-save-path", str(cache_root(root))]
    return args


def backend_session(port, token):
    # Avoid reusing a connection the local server closed while idle.
    return aiohttp.ClientSession(
        f"http://{HOST}:{port}", headers={"Authorization": "Bearer " + token},
        connector=aiohttp.TCPConnector(force_close=True),
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
    )


async def serve(port, cmd, idle, root=None, *, prefix_checkpoint="auto", disk=True,
                cache_limit=None, log_dir=None):
    if disk:
        root = cache_root(root)
    log_dir = Path(log_dir or LOGS_DIR)
    with (exclusive(root) if disk else nullcontext()):
        store = Store(root, limit=cache_limit or LIMIT) if disk else None
        version = model_id(cmd) if disk else b""
        args = backend_command(cmd, disk=disk, root=root)
        backend = args[args.index("--port")+1]
        token = secrets.token_hex(32)
        async with backend_session(backend, token) as client:
            gateway = Gateway(client, store, version, idle, prefix_checkpoint, int(cmd[cmd.index("-c")+1]),
                              model=cmd[cmd.index("--alias")+1] if "--alias" in cmd else "",
                              cache_mib=int(cmd[cmd.index("--cache-ram")+1]) if "--cache-ram" in cmd else None)
            gateway.ready.clear()
            app = web.Application(client_max_size=64*MIB)
            app.router.add_route("*", "/{tail:.*}", gateway.handle)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=5, handler_cancellation=True)
            await runner.setup()
            proc = log = reader = None
            stopping = False
            try:
                await web.TCPSite(runner, HOST, port).start()
                event = win32event.CreateEvent(None, True, False, event_name(port))
                log = rotate_log(log_dir, "backend").open("wb")
                proc = subprocess.Popen(args, env={**os.environ, "LLAMA_API_KEY": token},
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                reader = threading.Thread(target=forward_log, daemon=True,
                                          args=(proc.stdout, log, asyncio.get_running_loop(), gateway))
                reader.start()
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
                    try:
                        if proc is not None and proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=5)
                    finally:
                        if reader is not None and reader.ident is not None:
                            reader.join()
                        if proc is not None:
                            proc.stdout.close()
                        if log is not None:
                            log.close()
                        if store:
                            store.clear_temp()
