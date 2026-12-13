"""Launch one named GGUF profile on a loopback-only llama.cpp endpoint."""
import argparse
import errno
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys

VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
IDLE_SECONDS = 15 * 60


def load_config(path):
    if not path.is_file():
        raise FileNotFoundError(f"{path} missing. Copy example.json and set the model paths.")
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict) or set(cfg) - {"models", "port", "default"}:
        raise ValueError("expected default, models and optional port")
    models = cfg.get("models")
    default = cfg.get("default")
    if not isinstance(models, dict) or not models or not isinstance(default, str) or default not in models:
        raise ValueError("default must name a configured model")
    port = cfg.get("port", 1260)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid port")
    for name, model in models.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise ValueError(f"invalid model ID: {name}")
        if not isinstance(model, dict) or not isinstance(model.get("path"), str) or not model["path"]:
            raise ValueError(f"missing path for {name}")
        if set(model) - {"path", "options"}:
            raise ValueError(f"unknown profile field for {name}")
        options(model.get("options", {}))
    return cfg


def options(values):
    if not isinstance(values, dict):
        raise ValueError("options must be a JSON object")
    flags = {
        "context": "-c", "threads": "-t", "batch_threads": "-tb",
        "cpu_moe": "--n-cpu-moe", "ubatch": "-ub",
        "reserve_mib": "--fit-target", "cache_mib": "--cache-ram",
        "reasoning_budget": "--reasoning-budget",
    }
    args = []
    for key, value in values.items():
        if key == "mtp_tokens" and type(value) is int and 0 <= value <= 3:
            if value:
                args.extend(["--spec-type", "draft-mtp", "--spec-draft-n-max", str(value)])
        elif key == "kv" and value in ("f16", "q8_0", "q4_0"):
            args.extend(["-ctk", value, "-ctv", value, "-fa", "on"])
        elif key == "reasoning" and value in ("on", "off", "auto"):
            args.extend(["--reasoning", value])
        elif key == "effort" and value in ("minimal", "low", "medium", "high"):
            args.extend(["--reasoning-effort", value])
        elif key in flags and type(value) is int and value >= (
            0 if key in ("cpu_moe", "cache_mib", "reasoning_budget") else 1
        ):
            args.extend([flags[key], str(value)])
        else:
            raise ValueError(f"unsupported option or value: {key}={value}")
    return args


def model_parts(path):
    if path.suffix.lower() != ".gguf":
        raise ValueError("expected a GGUF file")
    match = re.fullmatch(r"(.+)-(\d{5})-of-(\d{5})", path.stem)
    parts = [path]
    if match:
        base, index, count = match.groups()
        if int(index) != 1 or not int(count):
            raise ValueError("select the first GGUF shard")
        parts = [path.with_name(f"{base}-{i:05d}-of-{count}.gguf")
                 for i in range(1, int(count) + 1)]
    return parts


def check_model(path):
    parts = model_parts(path)
    for part in parts:
        with part.open("rb") as f:
            if f.read(4) != b"GGUF":
                raise ValueError(f"invalid GGUF header: {part}")
    return sum(p.stat().st_size for p in parts)


def command(config, name=None):
    cfg = load_config(config)
    name = name or cfg["default"]
    if name not in cfg["models"]:
        raise ValueError(f"unknown model {name}. Run dustflow.py list for available IDs.")
    profile = cfg["models"][name]
    path = config.parent / Path(os.path.expandvars(profile["path"])).expanduser()
    size = check_model(path)
    exe = "llama-server.exe" if os.name == "nt" else "llama-server"
    server = ROOT / "runtime" / exe
    if not server.is_file():
        server = shutil.which(exe)
    if not server:
        raise FileNotFoundError("install llama-server in runtime/ or PATH")
    port = cfg.get("port", 1260)
    print(f"{name} | {size / 2**30:.2f} GiB | http://{HOST}:{port}/v1", flush=True)
    cmd = [str(server), "-m", str(path.resolve()), "--alias", name,
           "--host", HOST, "--port", str(port), "--no-ui", "--no-mmproj",
           "--cors-origins", f"http://{HOST}:{port}", "-np", "1", "--fit", "on",
           "--sleep-idle-seconds", str(IDLE_SECONDS)]
    return port, cmd + options({"context": 8192, **profile.get("options", {})})


def checkpoint_value(value):
    return "auto" if value == "auto" else int(value)


def stop_event(port):
    return rf"Local\DustFlow-stop-{port}"


def stop(port):
    import win32event
    import pywintypes
    try:
        event = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, stop_event(port))
    except pywintypes.error as exc:
        if exc.winerror == 2:
            raise ValueError(f"No DustFlow 1.0 instance on port {port}") from exc
        raise
    win32event.SetEvent(event)
    print(f"Stopping DustFlow on port {port} after the current request.")


def status(port):
    from urllib.request import build_opener, ProxyHandler
    base = f"http://{HOST}:{port}"
    local = build_opener(ProxyHandler({}))
    with local.open(base + "/props", timeout=4) as r:
        props = json.load(r)
        version = r.headers.get("X-DustFlow-Version", "unknown")
    with local.open(base + "/v1/models", timeout=4) as r:
        model = json.load(r)["data"][0]["id"]
    ctx = props.get("default_generation_settings", {}).get("n_ctx", "?")
    state = "sleeping" if props.get("is_sleeping") else "ready"
    print(f"DustFlow {version} | {base}/v1 | {model} | context {ctx} | {state}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"DustFlow {VERSION}")
    parser.add_argument("action", nargs="?", default="serve", choices=["list", "check", "serve", "status", "stop"])
    parser.add_argument("model", nargs="?")
    parser.add_argument("--config", type=Path, default=ROOT / "local.json")
    parser.add_argument("--prefix-checkpoint", type=checkpoint_value, default="auto", metavar="auto|N",
                        help="reuse a shared Qwen text block on cold start (0 disables)")
    parser.add_argument("--no-disk-cache", action="store_true", help="use memory only for slot caching")
    args = parser.parse_args()
    config = args.config.resolve()
    if args.action in ("stop", "status"):
        port = load_config(config).get("port", 1260)
        (stop if args.action == "stop" else status)(port)
        return 0
    if args.action == "list":
        cfg = load_config(config)
        for name in cfg["models"]:
            print("*" if name == cfg["default"] else " ", name)
        return 0
    port, cmd = command(config, args.model)
    if args.prefix_checkpoint not in ("auto", 0):
        context = int(cmd[cmd.index("-c") + 1])
        if not 512 <= args.prefix_checkpoint <= context - 512:
            parser.error("--prefix-checkpoint must leave at least 512 tokens on each side")
    if args.action == "check":
        import gateway  # Check the same dependencies as serve without loading a model.
        print(f"DustFlow {VERSION} | prefix: {args.prefix_checkpoint} | disk cache: {not args.no_disk_cache}")
        print(subprocess.list2cmdline(cmd))
        return 0
    with socket.socket() as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((HOST, port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
                raise OSError(f"{HOST}:{port} is in use. Check http://{HOST}:{port}/health "
                              "before starting another instance.") from exc
            raise
    import asyncio
    from gateway import serve
    try:
        return asyncio.run(serve(port, cmd, IDLE_SECONDS, prefix_checkpoint=args.prefix_checkpoint,
                                 disk=not args.no_disk_cache))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    venv = ROOT / ".venv" / "Scripts" / "python.exe"
    if venv.is_file() and Path(sys.executable) != venv:
        child = subprocess.Popen([str(venv), __file__, *sys.argv[1:]])
        try:
            sys.exit(child.wait())
        except KeyboardInterrupt:
            sys.exit(child.wait())
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, ImportError) as error:
        sys.exit(f"DustFlow: {error}")
