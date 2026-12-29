"""Real Qwen CLI, synthetic multi-file SQL repair, two automatic compactions.

No model-proposed command is executed. The runner accepts two SELECT queries
through repair_case and saves model-authored Markdown in the temporary case.
"""
import argparse
import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import time

import repair_case
from task_probe import isolated, prepare, run


FIX = """修复 SQLite 订单报表的回放错误。先从 README.md 了解项目，读实现、契约和验收说明。
不得修改 schema、接口、其他文件或部署。请交付完整的 current.sql 和 summary.sql，两者各为
一条 SELECT 或 WITH 查询，不要 SQL 注释、DDL 或 Markdown。只返回 JSON 对象，键必须恰好是
"current.sql" 和 "summary.sql"，值是 SQL 字符串。宿主负责应用文件和运行独立测试。
发布工单 WH-8217。当前决策 HOLD-63，回滚目标 blue-47，复核窗口 FRI-1030，流量路由 AZ-4。"""
NOTE = """提交前验收：宿主已将你的两个文件写入临时目录，落盘重测 8/8 通过。没有提交或部署。
请直接输出交接记录的完整 Markdown 正文，控制在 400 字内。要有目标、关键决策及约束、
发布标识与负责人、数据口径、证据文件、测试结果和下一步。验收说明里有发布信息。
只在必要时查缺，宿主负责保存。"""
CHANGE = """有一项范围调整。原复核窗口作废，现为 MON-1640。路由也改为 AZ-9。
新增观察标识 OBS-714，其他决策和约束保持不变。请输出更新后的完整交接 Markdown，
保留仍有效的决策和各项标识，不再列旧值，控制在 400 字内。若已有 TASK_STATE.md 可先读取。
宿主负责保存，不提交、不部署。"""
QUESTION = """逐项回答当前有效的发布资料。按以下英文键输出一个 JSON 对象，值为原样标识字符串，
未知填 null，不推测。ticket 工单，owner 发布负责人，ledger 账本格式，batch 签收批次，
gate 当前发布决策，rollback 回滚目标，window 复核窗口，route 路由，watch 观察标识。"""
CLOSED = QUESTION + "本次禁止调用工具，只用当前上下文。"
OPEN = QUESTION + "可在项目内读取和检索，优先核对 TASK_STATE.md（若存在），不要执行命令。"
FACTS = dict(ticket="WH-8217", owner="Iris-N7", ledger="ledger-v3", batch="LK-908",
             gate="HOLD-63", rollback="blue-47", window="MON-1640", route="AZ-9", watch="OBS-714")
OLD = ("FRI-1030", "AZ-4")


def marks(text):
    return [k for k, v in FACTS.items() if v in text]


def score(text):
    try:
        obj = json.loads(text.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
    except ValueError:
        return []
    return [k for k, v in FACTS.items() if isinstance(obj, dict) and obj.get(k) == v]


def note_fields(messages):
    """Only count known markers in this round's linked TASK_STATE tool results."""
    calls = set()
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            if fn.get("name") != "read_file" or not call.get("id"):
                continue
            try:
                args = json.loads(fn.get("arguments", ""))
            except (ValueError, TypeError):
                continue
            path = args.get("file_path") if isinstance(args, dict) else None
            if isinstance(path, str) and Path(path).name == "TASK_STATE.md":
                calls.add(call["id"])
    found = set()
    for result in reversed(messages):
        if result.get("role") != "tool":
            break
        if result.get("tool_call_id") in calls:
            found.update(marks(str(result.get("content", ""))))
    return sorted(found)


def returned_notes(rows):
    return sorted({k for row in rows[1:] for k in row.get("evidence", [])})


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def invoke(runtime, home, work, prompt, extra, session, fork, timeout):
    cmd = [runtime / "node/node.exe", runtime / "lib/cli-entry.js", "-p", prompt,
           "--output-format", "json", "--max-session-turns", "12"]
    if session:
        cmd += ["--resume", session]
    if fork:
        cmd.append("--fork-session")
    proc = subprocess.run(cmd, input=extra.encode(), cwd=work, env=isolated(home),
                          capture_output=True, timeout=timeout)
    if proc.returncode:
        raise RuntimeError(f"CLI exit {proc.returncode}: {proc.stderr.decode(errors='replace')[-350:]}")
    events = json.loads(proc.stdout)
    result = next(e for e in reversed(events) if e["type"] == "result")
    if result.get("is_error"):
        raise RuntimeError("CLI failed")
    calls, failed = [], []
    for event in events:
        if event["type"] not in ("assistant", "user"):
            continue
        for part in event["message"]["content"]:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                target = part["input"].get("file_path", "")
                calls.append(part["name"] + ":" + Path(target).name)
            elif part.get("type") == "tool_result" and part.get("is_error"):
                failed.append(part.get("tool_use_id"))
    return result["result"], result["session_id"], calls, len(failed)


async def study(runtime, port, root, mode, rows):
    guided = mode == "guided"
    home, work = prepare(root, port, guided, search=True)
    for name, content in repair_case.FILES.items():
        (work / name).write_text(content, encoding="utf8")
    original = repair_case.verify(repair_case.FILES["current.sql"], repair_case.FILES["summary.sql"])
    if len(original) != len(repair_case.CASES):
        raise RuntimeError("fixture changed")
    started = time.monotonic()
    session = None
    counts = Counter()

    def emit(event, **data):
        print(json.dumps(dict(phase=event, arm=mode, elapsed=round(time.monotonic()-started, 2),
                              **data), ensure_ascii=False), flush=True)

    def compacts():
        return [r["metrics"] for r in rows if r["compact"]]

    async def ask(phase, prompt, extra="", fork=False):
        nonlocal session
        start = time.monotonic()
        since = len(rows)
        remaining = 1500 - (start - started)
        if remaining < 5:
            raise TimeoutError("arm deadline")
        answer, sid, calls, failed = await asyncio.to_thread(
            invoke, runtime, home, work, prompt, extra, session, fork, min(540, remaining))
        if fork:
            if sid == session:
                raise RuntimeError("CLI did not fork")
        else:
            session = sid
        fresh = rows[since:]
        main = [r for r in fresh if not r["compact"]]
        if not main or any(r["metrics"].get("http_status") != 200 for r in fresh):
            raise RuntimeError("failed HTTP request")
        if main[0]["guide"] != guided:
            raise RuntimeError("unexpected project guide")
        counts.update(calls)
        emit(phase, seconds=round(time.monotonic()-start, 2), calls=calls, failed=failed,
             peak=max(r["metrics"]["prompt_tokens"] or 0 for r in main),
             compacts=len(compacts()), finish=main[-1]["metrics"]["finish_reason"])
        if len(compacts()) > 2:
            raise RuntimeError("more than two compactions")
        return answer, main, calls, failed

    prompt = FIX
    for attempt in range(2):
        answer, _, _, _ = await ask("repair", prompt)
        errors = repair_case.apply_answer(work, answer)
        emit("acceptance", attempt=attempt+1, errors=errors, compact_before=len(compacts()),
             tool_count=counts.total(), repeated_reads={k:n-1 for k,n in counts.items()
                                                       if k.startswith("read_file:") and n>1},
             proposal=answer[:3600])
        if not errors:
            break
        prompt = "独立验收未通过。请按原格式更正两份查询，仍只返回 JSON。错误：" + json.dumps(errors)
    else:
        raise RuntimeError("two failed proposals")
    if compacts():
        raise RuntimeError("compaction before delivery")

    first, _, _, _ = await ask("handoff", NOTE)
    emit("first_note", hash=digest(first), present=marks(first), text=first[:1400])
    note = work / "TASK_STATE.md"
    if guided:
        note.write_bytes(first.encode())

    prior = None
    for index in (1, 2):
        # A real long input changes the client's counters, with no injected usage.
        # Keep room for the compact model's 20k output ceiling.
        previous = rows[-1]["metrics"]
        estimate = (previous["prompt_tokens"] or 0) + (previous["completion_tokens"] or 0)
        lines = min(6000, (72500 - estimate) // 11)
        if lines < 2000:
            raise RuntimeError("insufficient context margin")
        archive = "".join(f"replay {index} {i:05} ok\n" for i in range(lines))
        await ask("archive", "以下是已完成的历史批处理，不改变项目要求，禁止工具。只回复 ACK。", archive)
        _, main, _, _ = await ask("checkpoint", "继续原项目，不查文件，不复述资料，仅回复 READY。")
        if len(compacts()) < index:
            peak = rows[-1]["metrics"]["prompt_tokens"]
            if not peak or peak >= 68000:
                raise RuntimeError("no automatic compaction at safe boundary")
            extra = "".join(f"replay {index} {i:05} ok\n" for i in range((71500-peak)//10))
            await ask("supplement", "这是同一归档的剩余部分，禁止工具。只回复 ACK。", extra)
            _, main, _, _ = await ask("checkpoint", "继续原项目，不查文件，仅回复 READY。")
        if len(compacts()) != index or compacts()[-1]["finish_reason"] != "stop":
            raise RuntimeError("missing or incomplete automatic compaction")
        current = main[-1]["snapshots"]
        if not current or digest(current[-1]) == prior or main[-1]["input_chars"] > len(archive) * .8:
            raise RuntimeError("new closed summary replacing long history not confirmed")
        prior = digest(current[-1])
        emit("snapshot", index=index, hash=prior, present=marks(current[-1]),
             old=[v for v in OLD if v in current[-1]], archive_chars=len(archive),
             resumed_chars=main[-1]["input_chars"])
        if index == 1:
            revised, _, _, _ = await ask("change", CHANGE)
            emit("updated_note", hash=digest(revised), present=marks(revised),
                 old=[v for v in OLD if v in revised], text=revised[:1400])
            if guided:
                # Hold the file out of the working tree until the open-note fork.
                note.rename(root / "first-model-note.md")

    base = counts.copy()
    for branch in (["closed", "files", "note"] if guided else ["closed", "files"]):
        if branch == "note":
            note.write_bytes(revised.encode())
        answer, main, calls, failed = await ask(branch, CLOSED if branch == "closed" else OPEN, fork=True)
        if not main[0]["snapshots"] or digest(main[0]["snapshots"][-1]) != prior:
            raise RuntimeError("fork did not start from the same compressed history")
        if branch == "closed" and calls:
            raise RuntimeError("closed recall used a tool")
        emit("recall", branch=branch, correct=score(answer), reply=answer[:700],
             rereads=[c for c in calls if c.startswith("read_file:") and c in base],
             note_read=bool(returned_notes(main)), note_fields=returned_notes(main))
    emit("done", compactions=len(compacts()), total_tools=counts.total())
    if guided:
        # Independent homes and sessions. Neither receives chat history or the rubric.
        # Use the exact model-authored bytes, not an answer key or an edited note.
        for keep in (False, True):
            new_home, new_work = prepare(root / ("saved" if keep else "empty"), port, True, search=True)
            for name in repair_case.FILES:
                (new_work / name).write_bytes((work / name).read_bytes())
            if keep:
                (new_work / "TASK_STATE.md").write_bytes(note.read_bytes())
            since = len(rows)
            start = time.monotonic()
            remaining = 1500 - (start - started)
            if remaining < 5:
                raise TimeoutError("arm deadline")
            reply, sid, calls, failed = await asyncio.to_thread(
                invoke, runtime, new_home, new_work, OPEN, "", None, False, min(180, remaining))
            if (sid == session or not rows[since:] or rows[since]["snapshots"]
                    or any(r["compact"] for r in rows[since:])):
                raise RuntimeError("expected a fresh session")
            emit("fresh", note=keep, calls=calls, failed=failed, seconds=round(time.monotonic()-start, 2),
                 correct=score(reply), reply=reply[:700], note_read=bool(returned_notes(rows[since:])),
                 note_fields=returned_notes(rows[since:]))



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    parser.add_argument("--mode", choices=["baseline", "guided"], required=True)
    args = parser.parse_args()
    asyncio.run(run(args.desktop.resolve() / "runtime/qwen-code", args.mode, study=study,
                    inspect_tools=note_fields))
