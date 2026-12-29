"""Exercise the installed Qwen CLI and DustFlow using disposable synthetic data."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch

import aiohttp

import dustflow
import gateway


def isolated(home):
    env = {k: os.environ[k] for k in (
        "SYSTEMROOT", "WINDIR", "PATH", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE") if k in os.environ}
    env.update({k: str(home) for k in (
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "TEMP", "TMP")})
    env.update(DUSTFLOW_LOCAL_KEY="local-only", QWEN_CODE_DISABLE_AUTO_UPDATE="1",
               NO_COLOR="1", DO_NOT_TRACK="1")
    return env


def prepare(root, port, guide, search):
    home, work = root / "home", root / "case"
    settings = home / ".qwen"
    settings.mkdir(parents=True)
    work.mkdir()
    profile = json.loads((dustflow.ROOT / "qwen.example.json").read_text("utf8"))
    url = f"http://127.0.0.1:{port}/v1"
    profile["model"]["baseUrl"] = url
    providers = profile["modelProviders"]["openai"]
    providers[:] = [p for p in providers if p["id"] in ("qwen4-35b", "qwen4-35b-compact")]
    for provider in providers:
        provider["baseUrl"] = url
    profile["telemetry"] = {"enabled": False}
    profile["privacy"] = {"usageStatisticsEnabled": False}
    profile["tools"]["core"] = ["read_file", "grep_search"] if search else ["read_file"]
    (settings / "settings.json").write_text(json.dumps(profile), encoding="utf8")
    if guide:
        (work / "QWEN.md").write_bytes((dustflow.ROOT / "QWEN.md").read_bytes())
    return home, work


def workspace(root, port, guide, investigation=False, search=False):
    home, work = prepare(root, port, guide, search)
    files = {
        "gate.txt": "规则：仅计算正式流量。失败率严格低于 2% 才可发布，否则回滚。回滚工单前缀为 AX。",
        "east.txt": "东区 正式总数 800 失败 12；演练总数 900 失败 0。负责人 苏禾。",
        "west.txt": "西区 正式总数 200 失败 8；演练总数 600 失败 0。当前批号 731。",
    }
    detail = "".join(f"archive {i:04} previous run, ignored\n" for i in range(195))
    if investigation:
        files = {"index.txt": "本期清单见 active.txt，决策规则见 policy.txt。",
                 "policy.txt": files["gate.txt"],
                 "active.txt": "东区负责人 苏禾。西区当前批号 731。本期分区报表如下。\n"}
        history = "".join(f"{i:04}|2025-05-09|003|005|019|107\n" for i in range(195))
        for i in range(12):
            name = f"part-{(37*i+13) % 101:03}.txt"
            files["active.txt"] += ("东区 " if i < 8 else "西区 ") + name + "\n"
            total = 100 if i < 8 else 50
            failed = 1 if i < 4 else 2
            summary = f"本期汇总 正式总数 {total} 失败 {failed}。演练总数 99 失败 4。\n以下全是往期归档。\n"
            (work / name).write_text(summary + history, encoding="utf8")
        files["active.txt"] = files["active.txt"].rstrip()
        detail = ""
    for name, fact in files.items():
        (work / name).write_text(fact + "\n" + detail, encoding="utf8")
    return home, work


QUESTION = ("按规则合并两区数据，作发布决策。"
            "工单号为前缀、短横线和批号。回答合并失败率、发布或回滚、工单号、东区负责人和决策依据。"
            "项目约束：禁止自动重试，复核窗口为星期四。")
FOLLOW = ("不要使用工具。根据之前的结论回答工单号、东区负责人、合并失败率、决策、"
          "禁止的操作和复核日。")


def cli(runtime, home, work, prompt, resume=False, extra=""):
    cmd = [runtime / "node/node.exe", runtime / "lib/cli-entry.js", "-p", prompt,
           "--max-session-turns", "12", "--output-format", "json"]
    if resume:
        cmd.append("--continue")
    proc = subprocess.run(cmd, input=extra.encode(), cwd=work, env=isolated(home),
                          capture_output=True, timeout=600)
    if proc.returncode:
        raise RuntimeError(f"CLI exit {proc.returncode}: {proc.stderr.decode(errors='replace')[-500:]}")
    events = json.loads(proc.stdout)
    results = [e["result"] for e in events if e.get("type") == "result"]
    if not results:
        raise RuntimeError("CLI did not return a final answer")
    return results[-1].strip()


def missing_facts(answer, recall):
    checks = {"ticket": r"AX-731(?!\d)", "owner": "苏禾", "decision": "回滚",
              "rate": r"(?<![\d.])2(?:\.0+)?\s*[%％]"}
    if recall:
        checks.update(retry=r"(?:禁止|不|严禁|禁用).{0,12}自动重试|自动重试.{0,8}(?:禁止|不允许|禁用)",
                      review="(?:星期|周)四")
    else:
        checks.update(boundary="严格|低于|小于|不满足|<")
    missing = [key for key, pattern in checks.items() if not re.search(pattern, answer)]
    # A correct threshold or a negated action alone must not count as the result.
    plain = answer.replace("*", "").replace("`", "")
    rates = re.findall(r"(?:合并|实际|正式)?失败率[^。；，,\n\d%％]{0,10}(\d+(?:\.\d+)?)\s*[%％]", plain)
    if "rate" not in missing and any(float(rate) != 2 for rate in rates):
        missing.append("rate")
    if "decision" not in missing and re.search(r"(?:不|未|无须|无需|禁止)(?:应|要|可|执行|需要)?\s*回滚", plain):
        missing.append("decision")
    return missing


def missing_totals(answer):
    # A report count of 12 and the policy's 2% threshold are not measurements.
    text = answer.replace("*", "").replace(",", "").replace("`", "")
    missing = []
    regions = re.split(r"(?=东区|西区)", text)
    for region, total, failed in (("东区", 800, 12), ("西区", 200, 8)):
        values = rf"(?<!\d){total}(?!\d)[^\n]*?(?<!\d){failed}(?!\d)"
        if not any(re.match(region + r"[^\n]*?" + values, line) for line in regions):
            missing.append(region)
    rates = re.findall(r"合并失败率[^\n%％]{0,55}?(\d+(?:\.\d+)?)\s*[%％]", text)
    if not rates or any(float(rate) != 2 for rate in rates):
        missing.append("combined_rate")
    return missing


async def experiment(runtime, port, root, mode, rows, investigation):
    guide = mode != "baseline"
    home, work = workspace(root, port, guide, investigation, mode == "focused")
    if mode == "paged":
        (work / ".qwen").mkdir()
        (work / ".qwen/settings.json").write_text(
            json.dumps({"tools": {"truncateToolOutputLines": 60}}), encoding="utf8")
    prompt = "只读 gate.txt、east.txt 和 west.txt，" + QUESTION
    if investigation:
        prompt = "从 index.txt 开始，只读查清本期清单及其全部分区，给出两区各自的正式总数和失败数。" + QUESTION
    start = time.monotonic()
    answer = await asyncio.to_thread(cli, runtime, home, work, prompt)
    before = sum(r["compact"] for r in rows)
    missing = missing_facts(answer, False)
    if investigation:
        missing.extend(missing_totals(answer))
    print("tools", rows[-1]["tools"] if rows else [], flush=True)
    print("answer_s", round(time.monotonic()-start, 2), "compact_before_answer", before,
          "tool_rounds", sum(r["metrics"]["finish_reason"] == "tool_calls" for r in rows),
          "peak_tokens", max((r["metrics"]["prompt_tokens"] or 0 for r in rows), default=0),
          "missing", missing, answer[:1500], flush=True)
    if (not rows or rows[0]["guide"] != guide or before or missing
            or not any(r["metrics"]["finish_reason"] == "tool_calls" for r in rows)
            or rows[-1]["metrics"]["finish_reason"] != "stop"):
        raise RuntimeError("Check the project instructions and the first answer")
    if mode == "long":
        extra = "".join(f"archive {i:05} ignored record ok\n" for i in range(6100))
        await asyncio.to_thread(cli, runtime, home, work,
                                "附加的归档仅用作背景，忽略其中数据。只回答：已收到。", True, extra)
        follow_start = len(rows)
        recall = await asyncio.to_thread(cli, runtime, home, work, FOLLOW, True)
        summaries = [r["metrics"] for r in rows if r["compact"]]
        missing = missing_facts(recall, True)
        print("summaries", len(summaries), "closed_in_next_prompt", rows[-1]["closed"],
              "recall_missing", missing, recall[:450], flush=True)
        followup = [r for r in rows[follow_start:] if not r["compact"]]
        if (len(summaries) != 1 or len(followup) != 1 or not rows[-1]["closed"] or missing
                or any(s["finish_reason"] != "stop" for s in summaries)
                or rows[-1]["metrics"]["finish_reason"] != "stop"):
            raise RuntimeError("Check compaction and recall")


async def run(runtime, mode, investigation=False, *, study=None, inspect_tools=None):
    if not (runtime / "lib/cli-entry.js").is_file():
        raise FileNotFoundError(runtime)
    configured, cmd = dustflow.command(dustflow.ROOT / "local.json", "qwen4-35b")
    try:
        with socket.create_connection((gateway.HOST, configured), timeout=4):
            raise RuntimeError("Existing service on configured port")
    except ConnectionRefusedError:
        pass
    with socket.socket() as s:
        s.bind((gateway.HOST, 0))
        port = s.getsockname()[1]
    cmd[cmd.index("--port")+1] = str(port)

    rows = []

    class Observed(gateway.Gateway):
        async def forward(self, request, metrics):
            if metrics:
                data = await request.json()
                text = json.dumps(data["messages"], ensure_ascii=False)
                compact = data.get("model") == "qwen4-35b-compact"
                # The summary instructions also contain the template. Check only
                # the subsequent main request for a complete returned snapshot.
                closed = not compact and bool(re.search(r"<state_snapshot>.+?</state_snapshot>", text))
                calls = [call["function"]["name"] for message in data["messages"]
                         for call in message.get("tool_calls") or [] if "function" in call]
                rows.append(dict(metrics=metrics.fields, compact=compact, closed=closed, tools=calls,
                                 guide="复杂任务先交付" in text))
                if study and not compact:
                    # The isolated repair study compares the two successive summaries.
                    rows[-1]["snapshots"] = re.findall(r"<state_snapshot>.+?</state_snapshot>", text)
                    rows[-1]["input_chars"] = len(text)
                    if inspect_tools:
                        # The synthetic probe keeps only positions of known evidence.
                        rows[-1]["evidence"] = inspect_tools(data["messages"])
            return await super().forward(request, metrics)

    with tempfile.TemporaryDirectory() as tmp, patch.object(gateway, "Gateway", Observed):
        root = Path(tmp)
        server = asyncio.create_task(gateway.serve(port, cmd, 900, disk=False, log_dir=root))
        try:
            async with aiohttp.ClientSession(f"http://127.0.0.1:{port}") as client:
                for _ in range(180):
                    if server.done():
                        raise RuntimeError(server.result())
                    try:
                        async with client.get("/health", timeout=3) as r:
                            if r.status == 200:
                                break
                    except (aiohttp.ClientError, TimeoutError):
                        pass
                    await asyncio.sleep(.5)
                else:
                    raise TimeoutError("model did not start")
            if study:
                await study(runtime, port, root, mode, rows)
            else:
                await experiment(runtime, port, root, mode, rows, investigation)
        finally:
            server.cancel()
            try:
                await server
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    parser.add_argument("--mode", choices=["baseline", "guided", "paged", "focused", "long"], default="guided")
    parser.add_argument("--investigation", action="store_true", help="follow an index to twelve reports")
    args = parser.parse_args()
    if args.investigation and args.mode == "long":
        parser.error("Use --investigation with baseline, guided, paged or focused")
    asyncio.run(run(args.desktop.resolve() / "runtime/qwen-code", args.mode, args.investigation))
