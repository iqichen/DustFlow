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

VERSION = "1.5.0"
ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
DEFAULT_IDLE_MINUTES = 30
IDLE_SECONDS = DEFAULT_IDLE_MINUTES * 60
LOGS_DIR = ROOT / "logs"
DEFAULTS = {"idle_minutes": DEFAULT_IDLE_MINUTES, "disk_cache": True,
            "cache_limit_mib": 4096, "prefix_checkpoint": "auto"}


def load_config(path):
    if not path.is_file():
        raise FileNotFoundError(f"{path} missing. Copy example.json and set the model paths.")
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict) or set(cfg) - {"models", "port", "default"} - DEFAULTS.keys():
        raise ValueError("expected default, models and optional port/cache/idle settings")
    cfg = {**DEFAULTS, **cfg}
    for field, minimum in (("idle_minutes", 0), ("cache_limit_mib", 256)):
        if type(cfg[field]) is not int or cfg[field] < minimum:
            raise ValueError(f"{field} must be an integer >= {minimum}")
    if type(cfg["disk_cache"]) is not bool:
        raise ValueError("disk_cache must be a boolean")
    prefix = cfg["prefix_checkpoint"]
    if prefix != "auto" and (type(prefix) is not int or prefix < 0):
        raise ValueError("prefix_checkpoint must be 'auto' or a non-negative integer")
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
        "ctx_checkpoints": "--ctx-checkpoints", "checkpoint_min_step": "--checkpoint-min-step",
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
        elif key == "reasoning_preserve" and type(value) is bool:
            args.append("--reasoning-preserve" if value else "--no-reasoning-preserve")
        elif key == "reasoning_budget_message" and type(value) is str and value.strip():
            args.extend(["--reasoning-budget-message", value])
        elif key == "load_mode" and value in ("auto", "none", "mmap", "mlock", "mmap+mlock", "dio"):
            args.extend(["--load-mode", value])
        elif key == "effort" and value in ("minimal", "low", "medium", "high", "xhigh"):
            args.extend(["--reasoning-effort", value])
        elif key in flags and type(value) is int and value >= (
            0 if key in ("cpu_moe", "cache_mib", "reasoning_budget",
                         "ctx_checkpoints", "checkpoint_min_step") else 1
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


def resolve_server():
    exe = "llama-server.exe" if os.name == "nt" else "llama-server"
    override = os.environ.get("DUSTFLOW_LLAMA_DIR")
    if override:
        directory = Path(os.path.expandvars(override)).expanduser()
        if not directory.is_absolute():
            raise ValueError("DUSTFLOW_LLAMA_DIR must be an absolute path")
        server = directory / exe
        if not server.is_file():
            raise FileNotFoundError(f"llama-server not found: {server}")
        return server.resolve()
    if os.name == "nt":
        server = Path(r"D:\Env\llama.cpp") / exe
        if server.is_file():
            return server.resolve()
    found = shutil.which(exe)
    if found:
        return Path(found).resolve()
    raise FileNotFoundError(f"{exe} not found. Set DUSTFLOW_LLAMA_DIR or add it to PATH.")


def command(config, name=None, *, cfg=None):
    if cfg is None:
        cfg = load_config(config)
    name = name or cfg["default"]
    if name not in cfg["models"]:
        raise ValueError(f"unknown model {name}. Run dustflow.py list for available IDs.")
    profile = cfg["models"][name]
    path = config.parent / Path(os.path.expandvars(profile["path"])).expanduser()
    check_model(path)
    server = resolve_server()
    port = cfg.get("port", 1260)

    cmd = [str(server), "-m", str(path.resolve()), "--alias", name,
           "--host", HOST, "--port", str(port), "--no-ui", "--no-mmproj",
           "--cors-origins", f"http://{HOST}:{port}", "-np", "1", "--fit", "on"]
    idle_s = cfg.get("idle_minutes", DEFAULT_IDLE_MINUTES) * 60
    if idle_s > 0:
        cmd.extend(["--sleep-idle-seconds", str(idle_s)])
    return port, cmd + options({"context": 8192, **profile.get("options", {})})


def checkpoint_value(value):
    return "auto" if value == "auto" else int(value)


def service_summary(state):
    parts = [state["state"]]
    if state.get("server_version"):
        parts.append("server=" + state["server_version"])
    if state.get("model"):
        parts.append(f'model={state["model"]} ({state["context"]:,} ctx)')
    if state.get("busy"):
        parts.append("busy")
    elif state.get("idle_remaining_s") is not None:
        parts.append(f'idle_in={state["idle_remaining_s"]}s')
    if state.get("base_url"):
        parts.append(state["base_url"])
    lines = [" | ".join(parts)]
    cache = state.get("cache")
    if cache and cache.get("enabled"):
        lines.append(f'disk_cache: {cache["entries"]} entries, {cache["size_mib"]} / {cache["limit_mib"]} MiB '
                     f'(saves={cache["saves"]}, restores={cache["restores"]})')
    elif cache:
        lines.append("disk_cache: disabled")
    return "\n".join(lines)


def output(action, **data):
    result = dict(ok=True, version=VERSION, action=action, **data)
    if "--json" in sys.argv:
        print(json.dumps(result))
    else:
        print(f"DustFlow {VERSION} | {action}")
        if "state" in data:
            print(service_summary(data))
        elif action == "list":
            print("default=" + data["default"] + " | models=" + ", ".join(data["models"]))
        elif action in ("check", "doctor"):
            disk = "on" if data["disk_cache"] else "off"
            prefix = data["prefix"] if data["prefix"] != 0 else "off"
            print(f'model={data["model"]} | context={data["context"]:,} | prefix={prefix} | disk_cache={disk}')
            if action == "doctor":
                print(f'python={data["python"]} | backend={data["backend"]}')
                print(service_summary(data["service"]))
            else:
                print("command=" + data["command"])
        elif action == "benchmark":
            fields = ("model", "first_visible_s", "total_s", "tokens_per_second", "preview")
            print(" | ".join(f"{key}={data[key]}" for key in fields if key in data))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="single JSON result for management commands")
    parser.add_argument("--timeout", type=int, default=120, help="startup or shutdown wait, seconds")
    parser.add_argument("--version", action="version", version=f"DustFlow {VERSION}")
    parser.add_argument("action", nargs="?", default="serve", choices=["list", "check", "serve", "status", "stop", "start", "restart", "doctor", "benchmark"])
    parser.add_argument("model", nargs="?")
    parser.add_argument("--config", type=Path, default=ROOT / "local.json")
    parser.add_argument("--prefix-checkpoint", type=checkpoint_value, default=None, metavar="auto|N",
                        help="reuse a shared Qwen text block on cold start (0 disables)")
    parser.add_argument("--no-disk-cache", action="store_true", help="use memory only for slot caching")
    args = parser.parse_args()
    config = args.config.resolve()
    action = args.action
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    if action == "serve" and args.json:
        parser.error("use start --json for background service control")
    if action == "list":
        cfg = load_config(config)
        return output(action, default=cfg["default"], models=list(cfg["models"]))
    if action in ("stop", "status", "benchmark"):
        import lifecycle
        port = load_config(config).get("port", 1260)
        if action == "stop":
            lifecycle.stop(port, args.timeout)
        state = lifecycle.inspect_service(port)
        if action == "benchmark":
            if not state["managed"] or state["state"] not in ("ready", "sleeping"):
                raise RuntimeError("Start DustFlow before running benchmark")
            from probe import probe
            metrics = probe(port, "Reply only with OK.", 256, quiet=True)
            return output(action, **metrics)
        return output(action, **state)
    cfg = load_config(config)
    port, cmd = command(config, args.model, cfg=cfg)
    if args.prefix_checkpoint is None:
        args.prefix_checkpoint = cfg["prefix_checkpoint"]
    args.no_disk_cache = args.no_disk_cache or not cfg["disk_cache"]
    if args.prefix_checkpoint not in ("auto", 0):
        context = int(cmd[cmd.index("-c") + 1])
        if not 512 <= args.prefix_checkpoint <= context - 512:
            parser.error("--prefix-checkpoint must leave at least 512 tokens on each side")
    if action != "serve":
        import gateway
        import lifecycle
        model = cmd[cmd.index("--alias")+1]
        if action in ("start", "restart"):
            if action == "restart":
                lifecycle.stop(port, args.timeout)
            return output(action, **lifecycle.start(port, config, model, args))
        info = dict(model=model, context=int(cmd[cmd.index("-c")+1]),
                    prefix=args.prefix_checkpoint, disk_cache=not args.no_disk_cache)
        if action == "doctor":
            return output(action, **info, python=sys.version.split()[0],
                          backend=cmd[0], service=lifecycle.inspect_service(port))
        backend = gateway.backend_command(cmd, disk=not args.no_disk_cache)
        return output(action, **info, command=subprocess.list2cmdline(backend))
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
    from diskcache import MIB
    from gateway import serve
    try:
        return asyncio.run(serve(port, cmd, cfg["idle_minutes"] * 60,
                                 prefix_checkpoint=args.prefix_checkpoint, disk=not args.no_disk_cache,
                                 cache_limit=cfg["cache_limit_mib"] * MIB, log_dir=LOGS_DIR))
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
        if "--json" in sys.argv and "--version" in sys.argv:
            sys.exit(output("version"))
        sys.exit(main())
    except SystemExit as error:
        if error.code == 2 and "--json" in sys.argv:
            print(json.dumps(dict(ok=False, version=VERSION, error="Invalid arguments")))
        raise
    except (OSError, ValueError, KeyError, TypeError, ImportError, RuntimeError) as error:
        if "--json" in sys.argv:
            print(json.dumps(dict(ok=False, version=VERSION, error=str(error))))
            sys.exit(1)
        sys.exit(f"DustFlow: {error}")
