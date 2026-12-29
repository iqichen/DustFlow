"""Exercise Desktop CLI guide loading, simulated compression and task-file recovery.

The backend is scripted. Never interpret the token counts, outputs or timing as
model measurements. Uses no GPU, user history, running service or slot files.
"""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile

from aiohttp import web
from aiohttp.test_utils import TestServer

from gateway import CHAT, Gateway, backend_session
from task_probe import cli, prepare
from repair_probe import note_fields

MARK = "HOLD-63"
SNAPSHOT = "<state_snapshot>Verify the project status in TASK_STATE.md before proceeding.</state_snapshot>"


async def check(desktop):
    runtime = desktop / "runtime/qwen-code"
    events = []

    async def fake(request):
        data = await request.json()
        messages = data["messages"]
        text = json.dumps(messages, ensure_ascii=False)
        compact = data["model"].endswith("-compact")
        restored = SNAPSHOT in text
        note = any(m["role"] == "tool" and MARK in str(m["content"]) for m in messages)
        answer, finish, tokens = {"content":"ACK"}, "stop", 71000
        if compact:
            params = data.get("chat_template_kwargs", {})
            events.append(["summary", params.get("enable_thinking"), params.get("reasoning_effort")])
            answer = {"content": SNAPSHOT}
        elif restored and note:
            tokens = 5200
            events.append(["read_back", note_fields(messages)])
            answer = {"content": MARK}
        elif restored:
            tokens = 5000
            events.append(["resume", MARK not in text])
            finish = "tool_calls"
            answer = {"tool_calls":[{"index":0, "id":"call_note1", "type":"function",
                       "function":{"name":"read_file", "arguments":json.dumps(
                           {"file_path": str(work / "TASK_STATE.md")})}}]}
        else:
            events.append(["initial", "复杂任务先交付" in text, MARK not in text])
        common = dict(id="chatcmpl-probe", created=1700000000, model=data["model"])
        usage = dict(prompt_tokens=tokens, completion_tokens=20, total_tokens=tokens+20)
        if not data.get("stream"):
            return web.json_response(dict(**common, object="chat.completion", usage=usage, choices=[
                dict(index=0, message=dict(role="assistant", **answer), finish_reason=finish)]))
        base = dict(**common, object="chat.completion.chunk")
        first = dict(**base, choices=[dict(index=0, delta=dict(role="assistant", **answer), finish_reason=None)])
        last = dict(**base, choices=[dict(index=0, delta={}, finish_reason=finish)], usage=usage)
        stream = "".join("data: "+json.dumps(event)+"\n\n" for event in (first, last))
        return web.Response(body=(stream+"data: [DONE]\n\n").encode(), content_type="text/event-stream")

    app = web.Application()
    app.router.add_post(CHAT, fake)
    with tempfile.TemporaryDirectory() as tmp:
        async with TestServer(app) as backend, backend_session(backend.port, "local") as client:
            gw = Gateway(client, None, b"test", 0, prefix_checkpoint=0, model="qwen4-35b")
            gateway = web.Application(client_max_size=4*1024*1024)
            gateway.router.add_post(CHAT, gw.handle)
            async with TestServer(gateway) as local:
                home, work = prepare(Path(tmp), local.port, True, search=False)
                template = Path(__file__).with_name("TASK_STATE.example.md").read_text("utf8")
                state = template.replace("<任务名称>", "测试交接").replace("决策及原因", "决策 "+MARK)
                note_file = work / "TASK_STATE.md"
                note_file.write_text(state, encoding="utf8")
                original = note_file.read_bytes()
                try:
                    archive = "".join(f"archived item {i:04} done\n" for i in range(6100))
                    first = await asyncio.to_thread(cli, runtime, home, work,
                        "合成归档，无需操作，只回复 ACK。", False, archive)
                    final = await asyncio.to_thread(cli, runtime, home, work,
                        "只读核对 TASK_STATE.md，返回当前决策标识，不修改文件。", True)
                finally:
                    await gw.close()
                print("simulated handoff", events, flush=True)
                expected = [["initial", True, True], ["summary", False, "off"],
                            ["resume", True], ["read_back", ["gate"]]]
                if (first != "ACK" or final != MARK or events != expected or
                        note_file.read_bytes() != original):
                    raise RuntimeError("Desktop CLI handoff check failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    args = parser.parse_args()
    asyncio.run(check(args.desktop.resolve()))
