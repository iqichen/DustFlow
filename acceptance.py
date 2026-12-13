"""Run with the installed Desktop CLI in temporary workspaces, never the user's project."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

import aiohttp

import dustflow
import gateway


def run_cli(runtime, work, home, question):
    env = os.environ.copy()
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
        env[key] = str(home)
    env["DUSTFLOW_LOCAL_KEY"] = "local-only"
    proc = subprocess.run([
        runtime / "node/node.exe", runtime / "lib/cli-entry.js",
        "-p", question, "--max-session-turns", "4", "--output-format", "json",
    ], cwd=work, env=env, capture_output=True, timeout=180, check=True)
    events = json.loads(proc.stdout)
    results = [e["result"] for e in events if e.get("type") == "result"]
    return results[-1].strip(), any("tool_result" in json.dumps(e) for e in events if e.get("type") == "user")


async def run(runtime, profile, reference):
    if not (runtime / "lib/cli-entry.js").is_file():
        raise FileNotFoundError(runtime)
    configured, cmd = dustflow.command(dustflow.ROOT / "local.json", "qwen4-35b")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as check:
        try:
            async with check.get(f"http://127.0.0.1:{configured}/props") as r:
                if not (await r.json()).get("is_sleeping"):
                    raise RuntimeError("Stop the active model before running acceptance.py")
        except aiohttp.ClientConnectorError:
            pass
    with socket.socket() as s:
        s.bind((gateway.HOST, 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    cmd[cmd.index("--port")+1] = str(port)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        settings = root / ".qwen"
        settings.mkdir()
        profile["modelProviders"]["openai"][0]["baseUrl"] = base + "/v1"
        (settings / "settings.json").write_text(json.dumps(profile), encoding="utf8")
        a, b = root / "alpha", root / "bravo"
        a.mkdir()
        b.mkdir()
        (b / "build.txt").write_text("version=8\npassed=27\nfailed=3\n", encoding="utf8")
        options = dict(prefix_checkpoint=0, disk=False) if reference else {}
        server = asyncio.create_task(gateway.serve(port, cmd, 900, root / "cache", **options))
        try:
            async with aiohttp.ClientSession(base) as client:
                for _ in range(150):
                    if server.done():
                        raise RuntimeError(server.result())
                    try:
                        async with client.get("/health") as r:
                            if r.status == 200:
                                break
                    except aiohttp.ClientError:
                        pass
                    await asyncio.sleep(.5)
                else:
                    raise TimeoutError("model did not start")
                total = time.monotonic()
                passed = True
                for work, prompt, expected in [
                    (a, "不要调用工具，只回复：准备就绪", "准备就绪"),
                    (b, "只读当前目录的 build.txt，计算测试通过率。只回复百分比。", "90%"),
                    (a, "不要调用工具，只回复：核对完成", "核对完成"),
                ]:
                    start = time.monotonic()
                    answer, tool = await asyncio.to_thread(run_cli, runtime, work, root, prompt)
                    ok = answer == expected and tool == (work == b)
                    print(work.name, round(time.monotonic()-start, 3), ok, "tool", tool, ascii(answer[:80]), flush=True)
                    passed &= ok
                print("total", round(time.monotonic()-total, 3), "passed", passed, flush=True)
                if not passed:
                    raise RuntimeError("Unexpected answer")
        finally:
            server.cancel()
            try:
                await server
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    parser.add_argument("--reference", action="store_true", help="disable extra prefix and SSD caches")
    args = parser.parse_args()
    profile = json.loads((dustflow.ROOT / "qwen.example.json").read_text(encoding="utf8"))
    asyncio.run(run(args.desktop.resolve() / "runtime/qwen-code", profile, args.reference))
