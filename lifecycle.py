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
        command = [sys.executable, "-u", os.path.join(os.path.dirname(__file__), "dustflow.py"),
                   "serve", model, "--config", str(config),
                   "--prefix-checkpoint", str(args.prefix_checkpoint)]
        if args.no_disk_cache:
            command.append("--no-disk-cache")
        child = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif not state["managed"]:
        raise RuntimeError(f"Port {port} is occupied by an unmanaged service. Close it before starting.")
    while True:
        if child and child.poll() is not None:
            raise RuntimeError(f"Startup failed ({child.returncode}). Run serve in the foreground for details.")
        state = inspect_service(port)
        if state["state"] in ("ready", "sleeping"):
            if not state["managed"] or not state["server_version"] or state["model"] != model:
                raise RuntimeError(f"Port {port} serves another instance or model.")
            return dict(state, changed=child is not None)
        if time.monotonic() >= deadline:
            raise TimeoutError("Startup still pending. Check status before retrying.")
        time.sleep(.3)
