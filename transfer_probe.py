"""Generalization checks with the real local Desktop CLI and synthetic, read-only jobs."""
import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import time

from relay_probe import resources
from task_probe import isolated, prepare, run
import transfer_case as cases


def setup(runtime, root, port, test, guide, *, schema=False):
    home, work = prepare(root, port, guide, search=True)
    cases.populate(work, test)
    if schema:
        with (work / "contract.txt").open("a", encoding="utf8") as out:
            out.write("\nField order: week, entry type, revision, trip, disposition, reference.\n")
    cmd = [runtime / "node/node.exe", runtime / "lib/cli-entry.js", "-p", test["prompt"],
           "--output-format", "json", "--max-session-turns", "25"]
    if test is cases.SUITE:
        (root / "synthetic-packing").touch()
        cfg = home / ".qwen" / "settings.json"
        settings = json.loads(cfg.read_text("utf8"))
        settings["mcpServers"] = {"qa": {"command": sys.executable, "alwaysLoadTools": True,
            "args": ["-I", "-B", "-u", "-X", "utf8", str(Path(cases.__file__).resolve()), str(work)]}}
        cfg.write_text(json.dumps(settings), encoding="utf8")
        cmd.append("--allowed-tools=mcp__qa__verify")
    return home, work, cmd


def unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate field")
    return result


def fields(data):
    if not isinstance(data, dict):
        return {}
    flat = {key: val for key, val in data.items() if key != "issues"}
    if isinstance(data.get("issues"), dict):
        flat.update({"issues."+k: v for k, v in data["issues"].items()})
    return flat


def score(answer, test):
    expected = test["expected"]
    obj = {}
    try:
        obj = json.loads(answer, object_pairs_hook=unique)
        strict = isinstance(obj, dict)
    except ValueError:
        strict = False
        # A fenced or verbose reply still allows a separate fact check.
        try:
            obj = json.loads(answer[answer.index("{"):answer.rindex("}")+1], object_pairs_hook=unique)
        except ValueError:
            pass
    target = fields(expected)
    actual = fields(obj)
    wrong = [k for k, v in target.items() if type(actual.get(k)) is not type(v) or actual[k] != v]
    return dict(strict_object=strict, correct=len(target)-len(wrong), checks=len(target),
                missed=wrong, exact=strict and not wrong and obj == expected)


def markers(test):
    expected = test["expected"]
    if test is cases.SUITE:
        return [*expected["issues"], expected["waiver"]]
    return [v[-1] for v in expected.values() if isinstance(v, list)]


def positions(test, messages):
    bodies = [json.dumps(m.get("content"), ensure_ascii=False)
              for m in messages if m.get("role") == "tool"]
    return {key: next((n for n, body in enumerate(bodies, 1) if key in body), None)
            for key in markers(test)}


def evidence(events):
    calls, attempts, actions = Counter(), Counter(), []
    failed = 0
    for event in events:
        for part in event.get("message", {}).get("content", []):
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_result":
                failed += int(bool(part.get("is_error")))
            if part.get("type") != "tool_use":
                continue
            name = part["name"].removeprefix("mcp__qa__")
            calls[name] += 1
            args = part.get("input") or {}
            attempts[(name, json.dumps(args, sort_keys=True))] += 1
            if name == "verify":
                actions.append(["verify", args.get("detail", True)])
            elif name == "read_file":
                actions.append([name, Path(args.get("file_path") or "").name,
                                args.get("offset", 0), args.get("limit")])
            else:
                actions.append([name])
    return dict(calls=dict(calls), errors=failed, actions=actions,
                repeats=sum(n-1 for n in attempts.values()))


async def study(runtime, port, root, mode, rows):
    case, style = mode.split("-")
    test = cases.SUITE if case == "verify" else cases.ROUTES
    guide = style == "guided"
    home, work, cmd = setup(runtime, root, port, test, guide, schema=case == 'schema')
    start = time.monotonic()
    epoch_ms = time.time_ns()//1_000_000
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=work, env=isolated(home),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW)
    job = asyncio.create_task(proc.communicate())
    reason = None
    low = 0
    try:
        while not job.done():
            await asyncio.wait([job], timeout=15)
            if job.done():
                break
            ram, temp = await asyncio.to_thread(resources)
            low = low+1 if ram < 320 else 0
            if low >= 3 or temp >= 82:
                reason = "resource_guard"
            elif time.monotonic()-start > 585:
                reason = "ten_minutes"
            elif sum(r["compact"] for r in rows) >= 2:
                reason = "second_compaction"
            if reason:
                break
    finally:
        if proc.returncode is None:
            proc.terminate()
        stdout, stderr = await asyncio.wait_for(job, timeout=20)
    elapsed = round(time.monotonic()-start, 2)
    try:
        events = json.loads(stdout)
    except ValueError:
        events = []
    result = next((e for e in reversed(events) if e["type"] == "result"), {})
    answer = str(result.get("result", ""))
    facts = score(answer, test)
    details = evidence(events)
    details["evidence_result"] = {
        k: next((r["evidence"][k] for r in rows if r.get("evidence", {}).get(k)), None)
        for k in markers(test)}
    guide_ok = bool(rows and rows[0]["guide"] == guide)
    ran = test is not cases.SUITE or (work / "reports/checks.log").exists()
    accepted = bool(guide_ok and ran and facts["exact"] and not reason and proc.returncode == 0
                    and not result.get("is_error") and rows[-1]["metrics"]["finish_reason"] == "stop")
    main = [r["metrics"] for r in rows if not r["compact"]]
    first = next((round((r["started_at_ms"]+r["first_text_ms"]-epoch_ms)/1000, 2)
                  for r in main if r["first_text_ms"] is not None), None)
    print(json.dumps(dict(phase="result", mode=mode, total_s=elapsed, first_text_s=first,
          delivered_s=elapsed if accepted else None, accepted=accepted, guide_ok=guide_ok, ran=ran,
          compacts=len(rows)-len(main), peak=max((r["prompt_tokens"] or 0 for r in main), default=0),
          peak_tool_chars=max((r.get("tool_chars", 0) for r in main), default=0),
          stop=reason, cli_code=proc.returncode, **facts, **details, answer=answer[:1200],
          error=stderr.decode(errors="replace")[-300:] if proc.returncode else ""),
          ensure_ascii=False), flush=True)
    if reason or proc.returncode or not guide_ok:
        raise RuntimeError("check transfer study stop, CLI or guide status")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    parser.add_argument("--mode", choices=["verify-baseline", "verify-guided",
                        "routes-baseline", "routes-guided", "schema-baseline", "schema-guided"], required=True)
    args = parser.parse_args()
    test = cases.SUITE if args.mode.startswith("verify-") else cases.ROUTES
    asyncio.run(run(args.desktop.resolve() / "runtime/qwen-code", args.mode, study=study,
                    inspect_tools=lambda messages: positions(test, messages)))
