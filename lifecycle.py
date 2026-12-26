"""Local service lifecycle. Only DustFlow's per-port Windows event can stop a server."""
import json
import os
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler

import pywintypes
import win32event

from dustflow import LOGS_DIR, ROOT


def rotate_log(directory, name):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.log"
    if path.exists():
        target = directory / f"{name}.prev.log"
        for attempt in range(20):
            try:
                path.replace(target)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.1)
    return path


def log_tail(path):
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 8192))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
        return next((line.strip()[-300:] for line in reversed(lines) if line.strip()), "")
    except OSError:
        return ""


def event_name(port):
    return rf"Local\DustFlow-stop-{port}"


def signal(port, send=False):
    try:
        event = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, event_name(port))
    except pywintypes.error as exc:
        if exc.winerror == 2:
            return False
        raise
    try:
        if send:
            win32event.SetEvent(event)
        return True
    finally:
        event.Close()


def inspect_service(port):
    url = f"http://127.0.0.1:{port}"
    result = dict(base_url=url + "/v1", managed=signal(port), server_version=None)
    if not result["managed"]:
        # Windows can spend over two seconds reporting a refused local connection.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                pass
            else:
                return dict(result, state="stopped")
    client = build_opener(ProxyHandler({}))
    try:
        try:
            with client.open(url + "/dustflow/status", timeout=2) as r:
                status = json.load(r)
            fields = ("state", "model", "context", "busy", "idle_remaining_s", "cache")
            return {**result, "server_version": status["version"],
                    **{key: status[key] for key in fields}}
        except HTTPError as exc:
            if exc.code != 404:
                raise
            exc.close()
        except (KeyError, ValueError, TypeError):
            pass  # Older gateways may return a generic response.
        with client.open(url + "/props", timeout=4) as r:
            result["server_version"] = r.headers.get("X-DustFlow-Version")
            props = json.load(r)
        with client.open(url + "/v1/models", timeout=2) as r:
            model = json.load(r)["data"][0]["id"]
        context = props["default_generation_settings"]["n_ctx"]
        return dict(result, state="sleeping" if props.get("is_sleeping") else "ready",
                    model=model, context=context)
    except HTTPError as exc:
        if exc.code == 503 and result["managed"]:
            return dict(result, state="starting")
    except URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return dict(result, state="starting" if result["managed"] else "stopped")
    except (ValueError, OSError, KeyError, IndexError, TypeError):
        pass
    return dict(result, state="unavailable")


def stop(port, timeout):
    deadline = time.monotonic() + timeout
    if not signal(port, send=True):
        if inspect_service(port)["state"] != "stopped":
            raise RuntimeError(f"Port {port} is not managed by DustFlow 1.x. Close the old service manually.")
        return
    while signal(port):
        if time.monotonic() >= deadline:
            raise TimeoutError("Still stopping. The current request may be draining.")
        time.sleep(.15)


def start(port, config, model, args):
    deadline = time.monotonic() + args.timeout
    state = inspect_service(port)
    child = None
    if state["state"] == "stopped":
        command = [sys.executable, "-u", str(ROOT / "dustflow.py"),
                   "serve", model, "--config", str(config)]
        if args.prefix_checkpoint is not None:
            command.extend(["--prefix-checkpoint", str(args.prefix_checkpoint)])
        if args.no_disk_cache:
            command.append("--no-disk-cache")
        with rotate_log(LOGS_DIR, "dustflow").open("wb") as log:
            child = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    elif not state["managed"]:
        raise RuntimeError(f"Port {port} is occupied by an unmanaged service. Close it before starting.")
    if not getattr(args, "json", False) and state["state"] in ("stopped", "starting"):
        print("Starting DustFlow...", flush=True)
    while True:
        if child and child.poll() is not None:
            details = []
            for name in ("dustflow.log", "backend.log"):
                line = log_tail(LOGS_DIR / name)
                if line:
                    details.append(f"{name}: {line}")
            raise RuntimeError("\n".join([f"Startup failed (exit {child.returncode})", *details]))
        state = inspect_service(port)
        if state["state"] in ("ready", "sleeping"):
            if not state["managed"] or not state["server_version"] or state["model"] != model:
                raise RuntimeError(f"Port {port} serves another instance or model.")
            return dict(state, changed=child is not None)
        if time.monotonic() >= deadline:
            raise TimeoutError("Startup still pending. Check status and logs/ before retrying.")
        time.sleep(.3)
