"""Bounded per-user cache for disposable llama.cpp slot checkpoints."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import msvcrt
import os
from pathlib import Path
import shutil
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import win32crypt

MIB = 1024 ** 2
LIMIT = 4096 * MIB
TTL = 7 * 86400
HEADER = struct.Struct("<4sH12s")
TAG = 16


def model_id(cmd):
    """Include model shards, backend build and launch settings, excluding port."""
    from dustflow import model_parts
    files = model_parts(Path(cmd[cmd.index("-m") + 1]))
    server = Path(cmd[0])
    files += [server, *sorted(server.parent.glob("llama*.dll"))]
    version = [(str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in files]
    return hashlib.sha256(json.dumps([version, cmd[cmd.index("-np"):]]).encode()).digest()


def conversation(version, body):
    # Only choose a candidate. llama.cpp verifies the actual token prefix.
    try:
        data = json.loads(body)
        msgs = data["messages"]
        user = next(m["content"] for m in msgs if m["role"] == "user")
        if not isinstance(user, str) or not user.strip():
            return None, False
        eligible = len(body) >= 4096 and sum(
            len(m["content"]) for m in msgs if isinstance(m.get("content"), str)
        ) >= 4096
        prefix = json.dumps([data.get("model"), user[:2048]], ensure_ascii=True)
        return hmac.digest(version, prefix.encode(), "sha256").hex(), eligible
    except (ValueError, KeyError, TypeError, StopIteration, AttributeError, IndexError):
        return None, False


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
        self.root = root
        self.limit = limit
        self.stage = root / "stage"
        self.stage.mkdir(exist_ok=True)
        self.plain = self.stage / "transfer.bin"
        self.pending = root / "pending.tmp"
        self.clear_temp()
        self.prune()

    def clear_temp(self):
        self.plain.unlink(missing_ok=True)
        self.pending.unlink(missing_ok=True)

    def path(self, key):
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("invalid cache ID")
        return self.root / (key + ".dfc")

    def prune(self):
        remaining = self.limit
        now = time.time()
        for p in sorted(self.root.glob("*.dfc"), key=lambda p: p.stat().st_mtime, reverse=True):
            stat = p.stat()
            if now - stat.st_mtime > TTL or stat.st_size > remaining:
                p.unlink()
            else:
                remaining -= stat.st_size

    def save(self, key):
        dest = self.path(key)
        size = self.plain.stat().st_size
        if not 0 < size < self.limit or shutil.disk_usage(self.root).free < size + 512*MIB:
            return False
        secret, nonce = os.urandom(32), os.urandom(12)
        wrapped = win32crypt.CryptProtectData(secret, None, None, None, None, 1)
        header = HEADER.pack(b"DFC1", len(wrapped), nonce) + wrapped
        enc = Cipher(algorithms.AES(secret), modes.GCM(nonce)).encryptor()
        enc.authenticate_additional_data(key.encode() + header)
        try:
            with self.plain.open("rb") as src, self.pending.open("xb") as out:
                out.write(header)
                while block := src.read(MIB):
                    out.write(enc.update(block))
                out.write(enc.finalize() + enc.tag)
            if self.pending.stat().st_size > self.limit:
                return False
            self.pending.replace(dest)
            self.prune()
            return True
        finally:
            self.pending.unlink(missing_ok=True)

    def restore(self, key):
        self.prune()
        p = self.path(key)
        if not p.exists():
            return False
        if shutil.disk_usage(self.root).free < p.stat().st_size + 512*MIB:
            return False
        try:
            with p.open("rb") as src:
                header = src.read(HEADER.size)
                magic, count, nonce = HEADER.unpack(header)
                remaining = p.stat().st_size - HEADER.size - count - TAG
                if magic != b"DFC1" or remaining <= 0:
                    raise ValueError("invalid checkpoint")
                wrapped = src.read(count)
                secret = win32crypt.CryptUnprotectData(wrapped, None, None, None, 1)[1]
                dec = Cipher(algorithms.AES(secret), modes.GCM(nonce)).decryptor()
                dec.authenticate_additional_data(key.encode() + header + wrapped)
                with self.plain.open("xb") as out:
                    while remaining:
                        block = src.read(min(MIB, remaining))
                        if not block:
                            raise ValueError("truncated checkpoint")
                        remaining -= len(block)
                        out.write(dec.update(block))
                    out.write(dec.finalize_with_tag(src.read(TAG)))
            p.touch()
            return True
        except Exception:
            self.plain.unlink(missing_ok=True)
            raise
