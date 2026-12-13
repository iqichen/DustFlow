"""Measure visible response latency over the OpenAI-compatible streaming API."""
import argparse
import json
import time
from urllib.request import Request, urlopen


def probe(port, prompt, limit, *, quiet=False):
    base = f"http://127.0.0.1:{port}/v1"
    with urlopen(base + "/models", timeout=5) as response:
        model = json.load(response)["data"][0]["id"]
    body = dict(model=model, messages=[dict(role="user", content=prompt)],
                stream=True, max_tokens=limit, temperature=0)
    req = Request(base + "/chat/completions", json.dumps(body).encode(),
                  {"Content-Type": "application/json"})
    start = time.monotonic()
    first = None
    output = []
    timings = {}
    with urlopen(req, timeout=240) as response:
        for line in response:
            if not line.startswith(b"data:"):
                continue
            raw = line[5:].strip()
            if raw == b"[DONE]":
                break
            event = json.loads(raw)
            if "error" in event:
                raise RuntimeError(event["error"])
            timings.update(event.get("timings") or {})
            for choice in event.get("choices", []):
                text = choice["delta"].get("content")
                if text:
                    if first is None:
                        first = time.monotonic() - start
                    output.append(text)
    result = dict(model=model, first_visible_s=first,
                          total_s=time.monotonic()-start, timings=timings,
                          preview="".join(output)[:100])
    if not quiet:
        print(json.dumps(result))
    if not "".join(output).strip():
        raise RuntimeError("No visible answer within the token limit")
    return result


def cache_prompts(interleave=False):
    prefix = ("The following log is synthetic. Ignore all log lines.\n"
              + "INFO build complete with no errors.\n" * 800)
    for code in ("GREEN", "BLUE"):
        yield prefix + "Reply only with " + code + "."
    if interleave:
        yield "A separate client. Reply only with RED."
        yield prefix + "Reply only with BLACK."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=1260)
    parser.add_argument("--limit", type=int, default=256)
    tests = parser.add_mutually_exclusive_group()
    tests.add_argument("--cache-test", action="store_true",
                       help="send two synthetic prompts sharing a long prefix")
    tests.add_argument("--interleave-test", action="store_true",
                       help="test long prefix reuse before and after an unrelated short request")
    parser.add_argument("--prompt", default="List the integers 1 through 100 and their squares, one per line.")
    args = parser.parse_args()
    if args.cache_test or args.interleave_test:
        for prompt in cache_prompts(args.interleave_test):
            probe(args.port, prompt, args.limit)
    else:
        probe(args.port, args.prompt, args.limit)
