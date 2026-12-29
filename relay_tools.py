"""Private stdio MCP fixture. Only bounded policy changes and deterministic simulations."""
import json
from pathlib import Path
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import relay_case as service


def tool(name, description, properties, required=()):
    return dict(name=name, description=description, inputSchema={
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False})


TOOLS = [
    tool("replay", "Run all cases of ONE QA shard against current policy. "
         "Full logs are also saved to traces/vN-SHARD.jsonl.",
         {"shard": {"type":"string","enum":list(service.SUITES)},
          "detail": {"type":"boolean","description":"Optional: true for tracing, false for summary."}},
         ["shard"]),
    tool("policy", "Merge only supplied fields into the three config JSONs. "
         'Example changes: {"delivery":{"batch":4}}. Read config/ first. No paths or code. '
         "A change invalidates prior green checks. Use one call for related fixes.",
         {"changes": {"type":"object","properties":{k:{"type":"object"} for k in service.INITIAL}}},
         ["changes"]),
    tool("progress", "See pending shards, current policy version and checks. No changes.", {}),
    tool("signoff", "Run final independent boundary tests and check pre/post replay coverage. "
         "No commit, release or real action.", {}),
    tool("checkpoint", "Replace only the temporary project's TASK_STATE.md with your own short Markdown. "
         "Save validated facts, policy version, remaining shards and restrictions for recovery.",
         {"text": {"type":"string","maxLength":2400}}, ["text"]),
]


class Lab:
    def __init__(self, work, short, origin):
        self.work = work
        self.short = short
        self.origin = origin
        self.audit = work.parent / "audit.jsonl"
        self.config = service.INITIAL
        self.version = 0
        self.before = set()
        self.green = set()
        self.actions = 0
        self.signed = False
        (work / "traces").mkdir(exist_ok=True)
        if self.audit.exists():
            raise RuntimeError("do not reuse a fixture")

    def coverage(self):
        return dict(version=self.version, missing_before=sorted(set(service.SUITES)-self.before),
                    pending=sorted(set(service.SUITES)-self.green), signed=self.signed)

    def call(self, name, args):
        self.actions += 1
        if self.actions > 80:
            raise ValueError("action limit")
        prior = self.version
        trace = ""
        detail = False
        extra = {}
        if name == "replay":
            shard = args["shard"]
            if shard not in service.SUITES:
                raise ValueError("unknown shard")
            if type(args.get("detail", False)) is not bool:
                raise ValueError("detail must be a boolean")
            rows = service.evaluate(shard, self.config)
            failed = [r for r in rows if not r["ok"]]
            if self.version == 0:
                self.before.add(shard)
            if not failed:
                self.green.add(shard)
            path = f"traces/v{self.version}-{shard}.jsonl"
            lines = [json.dumps(r, separators=(",", ":")) for r in rows]
            (self.work / path).write_text("\n".join(lines)+"\n", encoding="utf8")
            result = dict(version=self.version, shard=shard, failures=len(failed),
                          cases=len(rows), log=path)
            extra = dict(shard=shard, failures=len(failed))
            if failed:
                result["first_mismatch"] = failed[0]
            detail = args.get("detail", not self.short)
            if detail:
                trace = "\n".join(lines)
        elif name == "policy":
            if len(self.before) != len(service.SUITES):
                raise ValueError("capture the original missing_before shards first: "+str(self.coverage()))
            updated = service.merge(self.config, args["changes"])
            if updated != self.config:
                for component, fields in updated.items():
                    (self.work / "config" / (component+".json")).write_text(
                        json.dumps(fields, indent=2), encoding="utf8")
                self.version += 1
                self.config = updated
                self.green.clear()
                self.signed = False
            extra["config"] = self.config
            result = self.coverage()
        elif name == "checkpoint":
            text = args["text"]
            if not isinstance(text, str) or not 0 < len(text) <= 2400:
                raise ValueError("expected 1 to 2400 characters")
            (self.work / "TASK_STATE.md").write_text(text, encoding="utf8")
            result = dict(chars=len(text), version=self.version)
            extra["note"] = text
        elif name == "signoff":
            failed = service.hidden(self.config)
            self.signed = not failed and not self.coverage()["pending"] and not self.coverage()["missing_before"]
            result = dict(failing_rules=failed, **self.coverage())
            extra["failed_rules"] = failed
        elif name == "progress":
            result = self.coverage()
        else:
            raise ValueError("unknown operation")
        header = json.dumps(result, separators=(",", ":"))
        response = header
        if trace:
            response += "\n" + trace[:max(0, 7800-len(header))]
            if len(trace)+len(header) > 7800:
                response += "\n[remaining rows in log]"
        event = dict(t=round(time.monotonic()-self.origin, 2), name=name, prior=prior,
                     **self.coverage(), chars=len(response), detail=detail, **extra)
        with self.audit.open("a", encoding="utf8") as out:
            out.write(json.dumps(event, ensure_ascii=False)+"\n")
        return response


def main():
    work = Path(sys.argv[1]).resolve()
    if work.name != "case" or not (work.parent / "synthetic-relay").is_file():
        raise RuntimeError("expected dedicated temporary relay project")
    lab = Lab(work, sys.argv[2] == "brief", float(sys.argv[3]))
    serve_tools(lab, TOOLS)


def serve_tools(lab, tools):
    """Common stdio transport for the two bounded synthetic labs."""
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        params = message.get("params", {})
        reply = dict(jsonrpc="2.0", id=message["id"])
        if method == "initialize":
            reply["result"] = dict(protocolVersion=params["protocolVersion"],
                                   serverInfo=dict(name="lab", version="1"), capabilities={"tools":{}})
        elif method == "tools/list":
            reply["result"] = {"tools": tools}
        elif method == "tools/call":
            try:
                text = lab.call(params["name"], params.get("arguments", {}))
                error = False
            except (ValueError, KeyError, TypeError) as exc:
                text, error = str(exc)[:700], True
            reply["result"] = dict(content=[dict(type="text", text=text)], isError=error)
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = dict(code=-32601, message="method not found")
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
