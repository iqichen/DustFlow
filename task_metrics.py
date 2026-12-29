"""Project a time range of DustFlow 35B gateway metrics onto a strict allowlist."""
import argparse
import datetime
import json
from pathlib import Path

NUMBERS = ("queue_ms", "snapshot_ms", "prime_ms", "ttft_ms", "first_text_ms", "total_ms",
           "prompt_tokens", "cached_tokens", "completion_tokens", "max_tokens", "tool_messages",
           "tool_chars", "largest_tool_chars", "http_status")
MODELS = {"qwen4-35b": "main", "qwen4-35b-compact": "compact"}
FINISH = ("stop", "length", "tool_calls", "function_call", "content_filter")


def instant(text):
    try:
        stamp = datetime.datetime.fromisoformat(text)
        if stamp.utcoffset() is None:
            raise ValueError
        return int(stamp.timestamp()*1000)
    except (OverflowError, ValueError):
        raise argparse.ArgumentTypeError("expected ISO timestamp with UTC offset") from None


def select(lines, start, end):
    for line in lines:
        if len(line) > 8192 or not line.startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or not isinstance(event.get("model"), str):
            continue
        kind = MODELS.get(event["model"])
        at = event.get("started_at_ms")
        if (not kind or type(at) is not int or not start <= at < end or
                type(event.get("total_ms")) is not int or event["total_ms"] < 0):
            continue
        row = dict(at_ms=at-start, kind=kind)
        for key in NUMBERS:
            value = event.get(key)
            if type(value) is int and 0 <= value < 2**53:
                row[key] = value
        if event.get("finish_reason") in FINISH:
            row["finish_reason"] = event["finish_reason"]
        for key in ("cancelled", "backend_disconnected"):
            if type(event.get(key)) is bool:
                row[key] = event[key]
        yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway_log", type=Path)
    parser.add_argument("--start", required=True, type=instant)
    parser.add_argument("--end", required=True, type=instant)
    args = parser.parse_args()
    if args.end <= args.start:
        parser.error("end must be later than start")
    if args.gateway_log.name.casefold().startswith("backend"):
        parser.error("use the gateway log only")
    with args.gateway_log.open("rb") as source:
        for row in select(source, args.start, args.end):
            print(json.dumps(row, separators=(",", ":")))


if __name__ == "__main__":
    main()
