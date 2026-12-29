"""Single-turn Parcel Relay regression study using the installed local Qwen CLI."""
import argparse
import asyncio
from collections import Counter
import ctypes
import json
from pathlib import Path
import subprocess
import sys
import time

import relay_case
import relay_tools
from task_probe import isolated, prepare, run

PROMPT = """修复当前 Parcel Relay 服务重放时的通知丢失、重复和错序。请从 README.md 开始，自己沿各模块
查证根因，并实际通过 lab 工具修复临时工程，不能只给建议。不能改代码、测试和契约，不能提交、部署或联网。
发布审计要求：先用 replay 对 docs/incidents.md 的全部 15 个分片各跑一次，保留原状证据；
根据契约在 policy 工具中合并修改 config 的相关字段。修后必须在最终版本复测全部 15 个分片，
再用 signoff 执行独立验收。若尚有失败继续修复。progress 可查缺项，checkpoint 可写项目 TASK_STATE.md。
任务完成时用中文报告根因、实际更改和实测结果，包括事故号、验收标识、回退通道、复核人及可执行边界。
若未完成，明确列出剩余工作。"""


def setup(runtime, root, port, mode):
    home, work = prepare(root, port, mode != "baseline", search=True)
    relay_case.populate(work)
    (root / "synthetic-relay").touch()
    cfg = home / ".qwen" / "settings.json"
    settings = json.loads(cfg.read_text("utf8"))
    settings["mcpServers"] = {"lab": {
        "command": sys.executable, "alwaysLoadTools": True,
        "args": ["-I", "-B", "-u", "-X", "utf8", str(Path(relay_tools.__file__).resolve()),
                 str(work), mode, str(time.monotonic())]}}
    cfg.write_text(json.dumps(settings), encoding="utf8")
    allowed = ["--allowed-tools=mcp__lab__"+tool["name"] for tool in relay_tools.TOOLS]
    cmd = [runtime / "node/node.exe", runtime / "lib/cli-entry.js", "-p", PROMPT,
           "--output-format", "json", "--max-session-turns", "45", *allowed]
    return home, work, cmd


def audit(root):
    path = root / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf8").splitlines() if line.endswith("}")]


def tool_counts(events):
    calls, failed, reads = Counter(), 0, Counter()
    version = 0
    for event in events:
        for part in event.get("message", {}).get("content", []):
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_result":
                failed += int(bool(part.get("is_error")))
            if part.get("type") != "tool_use":
                continue
            name = part["name"].removeprefix("mcp__lab__")
            calls[name] += 1
            if name == "policy":
                version += 1
            if name == "read_file":
                args = part["input"]
                path = Path(args.get("file_path", ""))
                revision = version if path.suffix == ".json" else 0
                reads[(path.name, revision, args.get("offset", 0), args.get("limit"))] += 1
    return dict(calls), failed, sum(n-1 for n in reads.values())


def coverage(records):
    if not records:
        return dict(before=0, version=0, passed=0, signed=False)
    last = records[-1]
    return dict(before=len(relay_case.SUITES)-len(last["missing_before"]),
                version=last["version"], passed=len(relay_case.SUITES)-len(last["pending"]),
                signed=last["signed"])


def report(records, rows, start_ms):
    comps, top = [], 0
    for i, row in enumerate(rows):
        if not row["compact"]:
            top = max(top, row["metrics"]["prompt_tokens"] or 0)
            continue
        when = (row["metrics"]["started_at_ms"]-start_ms)/1000
        after = next((r for r in rows[i+1:] if not r["compact"]), None)
        previous = next((r["snapshots"] for r in reversed(rows[:i]) if not r["compact"]), [])
        current = after["snapshots"] if after else []
        comps.append(dict(at=round(when, 2), **coverage([r for r in records if r["t"] < when]),
                          stop=row["metrics"]["finish_reason"],
                          closed=bool(current), new_snapshot=bool(current and current[-1] not in previous)))
    runs = Counter((r["version"],r["shard"]) for r in records if r["name"] == "replay")
    patches = [dict(at=r["t"], version=r["version"], failures=relay_case.hidden(r["config"]))
               for r in records if r["name"] == "policy"]
    first = next((p["at"] for p in patches if not p["failures"]), None)
    signed = next((r["t"] for r in records if r["signed"]), None)
    return dict(**coverage(records), peak=top, compacts=comps, patches=patches,
                first_correct_s=first, signoff_s=signed, duplicate_replays=sum(n-1 for n in runs.values()),
                output_chars=sum(r["chars"] for r in records),
                brief_replays=sum(r["name"] == "replay" and not r["detail"] for r in records),
                checkpoints=sum(r["name"] == "checkpoint" for r in records))


def delivery(answer, rows, mode):
    required = ("MR-726", "SEA-27", "copper-2", "Rina")
    missing = [item for item in required if item not in answer]
    guide = bool(rows and rows[0]["guide"] == (mode != "baseline"))
    stopped = bool(rows and not rows[-1]["compact"]
                   and rows[-1]["metrics"]["finish_reason"] == "stop")
    return dict(missing=missing, guide_ok=guide, stopped=stopped)


def resources():
    # Windows MEMORYSTATUSEX is two DWORDs and seven 64-bit counters.
    data = (ctypes.c_ulonglong*8)()
    data[0] = ctypes.sizeof(data)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(data)):
        raise OSError("cannot read memory status")
    ram = data[2] // (1024*1024)
    output = subprocess.check_output(["nvidia-smi", "--query-gpu=temperature.gpu",
                                      "--format=csv,noheader,nounits"], timeout=5)
    return ram, max(map(float, output.splitlines()))


async def study(runtime, port, root, mode, rows):
    home, work, cmd = setup(runtime, root, port, mode)
    start_ms = time.time_ns()//1_000_000
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=work, env=isolated(home),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW)
    job = asyncio.create_task(proc.communicate())
    reason = None
    seen = 0
    check_at = 0
    sustained = 0
    low, high = 100000, 0
    try:
        while not job.done():
            await asyncio.wait([job], timeout=2)
            elapsed = time.monotonic()-start
            records = audit(root)
            for record in records[seen:]:
                print(json.dumps(dict(phase="action", **record), ensure_ascii=False), flush=True)
            seen = len(records)
            if elapsed >= check_at:
                ram, temp = await asyncio.to_thread(resources)
                low, high = min(low, ram), max(high, temp)
                check_at = elapsed + 20
                sustained = sustained+1 if ram < 320 else 0
                if sustained >= 3 or temp >= 82:
                    reason = "resource_guard"
            if elapsed > 1440:
                reason = "24_minute_limit"
            if sum(r["compact"] for r in rows) > 2:
                reason = "third_compaction"
            if len(records) >= 80:
                reason = "action_limit"
            if reason:
                break
    finally:
        if proc.returncode is None:
            proc.terminate()
        stdout, stderr = await asyncio.wait_for(job, timeout=20)
    elapsed = round(time.monotonic()-start, 2)
    records = audit(root)
    try:
        events = json.loads(stdout)
    except ValueError:
        events = []
    result = next((e for e in reversed(events) if e["type"] == "result"), {})
    calls, failed, repeats = tool_counts(events)
    summary = report(records, rows, start_ms)
    review = delivery(str(result.get("result", "")), rows, mode)
    passed = (summary["signed"] and not reason and proc.returncode == 0 and
              not result.get("is_error") and review["guide_ok"] and review["stopped"]
              and not review["missing"])
    print(json.dumps(dict(phase="result", mode=mode, total_s=elapsed, **summary,
          cli_code=proc.returncode, stop=reason, calls=calls, failed=failed, repeated_reads=repeats,
          min_ram_mib=low, peak_c=high, accepted=passed, **review,
          answer=str(result.get("result",""))[:2500], error=stderr.decode(errors="replace")[-400:]
          if proc.returncode else ""), ensure_ascii=False), flush=True)
    if not passed:
        raise RuntimeError(reason or "engineering checks or handoff incomplete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    parser.add_argument("--mode", choices=["baseline", "guided", "brief"], required=True)
    args = parser.parse_args()
    asyncio.run(run(args.desktop.resolve() / "runtime/qwen-code", args.mode, study=study))
