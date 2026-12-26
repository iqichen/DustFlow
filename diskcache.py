"""Bounded per-user cache for disposable llama.cpp slot checkpoints."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import msvcrt
import os
from pathlib import Path
import time

MIB = 1024 ** 2
LIMIT = 4096 * MIB
TTL = 7 * 86400


def model_id(cmd):
    """Include model shards, backend build and launch settings, excluding port."""
    from dustflow import model_parts
    files = model_parts(Path(cmd[cmd.index("-m") + 1]))
    server = Path(cmd[0])
    files += [server, *sorted(server.parent.glob("llama*.dll"))]
    version = [(str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in files]
    return hashlib.sha256(json.dumps([version, cmd[cmd.index("-np"):]]).encode()).digest()


def decode_chat(body):
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def cacheable_chat(data):
    if (not data or not data.get("cache_prompt", True)
            or data.get("lora") or not isinstance(data.get("messages"), list)):
        return None
    for msg in data["messages"]:
        if not isinstance(msg, dict):
            return None
        content = msg.get("content")
        if content is None and msg.get("role") == "assistant" and msg.get("tool_calls"):
            continue
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not content or any(
            not isinstance(p, dict) or p.get("type") != "text" or not isinstance(p.get("text"), str)
            for p in content
        ):
            return None
    return data


def candidate(version, data):
    """Choose a snapshot candidate only. The backend verifies the token prefix."""
    if not data or data.get("store") is False:
        return None, False
    msgs = data["messages"]
    user = next((m["content"] for m in msgs if m.get("role") == "user"), None)
    if not user:
        return None, False
    if isinstance(user, list):
        # Qwen places environment data before the question. Bind *all* parts,
        # and avoid exporting a large slot just for a one-shot greeting.
        parts = [p["text"] for p in user]
        if not any(t.strip() for t in parts):
            return None, False
        first = ["parts-v1", *parts]
        history = any(m.get("role") == "assistant" for m in msgs)
    else:
        if not user.strip():
            return None, False
        first = user[:2048]  # preserve existing string-format snapshots
        history = True
    length = 0
    for msg in msgs:
        content = msg.get("content") or ""
        length += len(content) if isinstance(content, str) else sum(len(p["text"]) for p in content)
        if length >= 4096:
            break
    model = data.get("model")
    if model is not None and not isinstance(model, str):
        return None, False
    prefix = json.dumps([model, first], ensure_ascii=True)
    return hmac.digest(version, prefix.encode(), "sha256").hex(), history and length >= 4096


def conversation(version, body):
    return candidate(version, cacheable_chat(decode_chat(body)))


def cache_key(version, body):
    key, eligible = conversation(version, body)
    return key if eligible else None


@contextmanager
def exclusive(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "writer.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        yield


class Store:
    def __init__(self, root, limit=LIMIT):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.limit = limit
        self.pending = self.root / "pending.slot"
        self.clear_temp()
        self.prune()

    def clear_temp(self):
        self.pending.unlink(missing_ok=True)

    @staticmethod
    def slot_name(key):
        if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("invalid cache ID")
        return f"{key}.slot"

    def path(self, key):
        return self.root / self.slot_name(key)

    def exists(self, key):
        return self.path(key).is_file()

    def size(self, key) -> int:
        try:
            return self.path(key).stat().st_size
        except (OSError, ValueError):
            return 0

    def touch(self, key):
        try:
            os.utime(self.path(key), None)
        except FileNotFoundError:
            pass

    def commit(self, key) -> bool:
        self.last_evicted = []
        try:
            if not self.pending.is_file() or not 0 < self.pending.stat().st_size < self.limit:
                return False
            os.replace(self.pending, self.path(key))
        finally:
            self.clear_temp()
        self.prune()
        return True

    def _entries(self):
        for path in self.root.glob("*.slot"):
            if path == self.pending or not path.is_file():
                continue
            try:
                yield path, path.stat()
            except FileNotFoundError:
                continue  # A concurrent prune can race with status.

    def prune(self) -> list[str]:
        self.last_evicted = []
        remaining = self.limit
        now = time.time()
        for path, stat in sorted(self._entries(), key=lambda item: item[1].st_mtime, reverse=True):
            if now - stat.st_mtime > TTL or stat.st_size > remaining:
                path.unlink(missing_ok=True)
                self.last_evicted.append(path.stem)
            else:
                remaining -= stat.st_size
        return self.last_evicted

    def stats(self):
        sizes = [stat.st_size for _, stat in self._entries()]
        return {"entries": len(sizes), "size_mib": round(sum(sizes) / MIB, 1),
                "limit_mib": round(self.limit / MIB, 1)}
