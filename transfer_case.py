"""Two independent read-only cases for the Desktop CLI. No real project inputs."""
import inspect
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from relay_tools import serve_tools, tool


def net_items(stock, reserved, damaged, returned):
    return stock - reserved + returned


def shipping_band(grams):
    return "SMALL" if grams < 500 else "LARGE"


def city_tax(cents):
    return cents * 5 // 100


def accepts(tag):
    return tag.strip() == "EXPRESS"


SUITE = {
    "name": "verify",
    "prompt": """诊断仓库打包流水线。先读 README.md，用 verify 工具实际执行整套验收。
只读查证，不改代码，不部署。交付接收程序需要的单个 JSON 对象，不要 Markdown 或解释。
键为 passed（通过数）、failed（失败数）、skipped（跳过数）、issues（每个失败的用例 ID 映射到对应的根因代号，不能漏项）、
waiver（跳过项的复核工单）和 gate（按项目规则的结论）。""",
    "expected": dict(passed=635, failed=4, skipped=1,
                     issues={"Q-47J": "DAMAGE", "Q-25R": "BOUNDARY",
                             "Q-81P": "ROUNDING", "Q-19Z": "CASE"},
                     waiver="WV-946", gate="BLOCK"),
    "docs": {"README.md": """Packing desk | Build 187
Use verify to run the Python checks. Inspect modules under src/ and the contract in rules.md.
An issue key is the opaque Q-... id from a failed check. A skipped check is not a failure.
The waiver field is the WV-... review ticket. Gate is BLOCK if any check fails,
REVIEW if only skips, otherwise CLEAR. No edits or network access.""",
             "rules.md": """Root cause dictionary. Choose exactly one code per failing ID.
DAMAGE: damaged stock must reduce net units. RESERVE: reserved units must reduce net units.
BOUNDARY: exactly 500 grams belongs to SMALL. UNIT: inputs are already grams.
ROUNDING: the 5 percent city tax must round half up to the nearest cent.
RATE: tax percentage differs from 5. CASE: EXPRESS labels are case insensitive.
TRIM: ignore surrounding whitespace. Do not issue a waiver yourself."""},
}


def verify_lines():
    # The public source is a copy of these trusted functions, never eval model input.
    special = {
        7: ("Q-47J", net_items, (10, 2, 3, 1), 6),
        189: ("Q-25R", shipping_band, (500,), "SMALL"),
        357: ("Q-81P", city_tax, (150,), 8),
        526: ("Q-19Z", accepts, ("express",), True),
    }
    for n in range(1, 641):
        if n == 589:
            yield "SKIP id=E-399 module=customs reason=offline-emulator waiver=WV-946"
            continue
        regular = ((net_items, (n+3, 1, 0, 0), n+2), (shipping_band, (720,), "LARGE"),
                   (city_tax, (20*n,), n), (accepts, (" EXPRESS ",), True))[n % 4]
        key, fn, args, expected = special.get(n, (f"P-{n:04}", *regular))
        actual = fn(*args)
        status = "PASS" if actual == expected else "FAIL"
        yield f"{status} id={key} module={fn.__name__} inputs={args} expected={expected} actual={actual}"


class Verify:
    def __init__(self, work):
        self.work = work

    def call(self, name, args):
        detail = args.get("detail", True)
        if name != "verify" or type(detail) is not bool or set(args) - {"detail"}:
            raise ValueError("verify accepts only a boolean detail")
        lines = list(verify_lines())
        failed = [s for s in lines if s.startswith("FAIL")]
        path = "reports/checks.log"
        (self.work / path).write_text("\n".join(lines)+"\n", encoding="utf8")
        data = dict(passed=sum(s.startswith("PASS") for s in lines), failed=len(failed),
                    skipped=sum(s.startswith("SKIP") for s in lines),
                    first_failure=failed[0] if failed else None, full_log=path)
        result = json.dumps(data)
        if detail:
            result += "\n"+"\n".join(lines)[:7400]+"\n[see full_log for remaining checks]"
        return result


TOOLS = [tool("verify", "Run every packing check and write the complete log under reports/.",
              {"detail": {"type": "boolean", "description": "true for trace, false for summary"}})]


ROUTES = {
    "name": "routes",
    "prompt": """只读复核本周冷链交接，按 README.md 中的正式规则核对所有在册站点。
交付一个 JSON 对象，键为站点代号，值为 [有效班次, 当前状态, 依据编号]，三个值都是字符串。
另加一个 ready 键，值为允许发车的站点数（数字）。不得安排发车或写文件。只返回 JSON。""",
    "docs": {"README.md": """Cold chain | Weekly planning, read only
Use active.txt and contract.txt. All site journals are under shifts/.
Return each active site's effective trip, disposition and source reference exactly as written.
The planning desk cannot dispatch trucks.""",
             "active.txt": "Week W47. Active sites are LV, SH, MT, PR, NR, GB. One journal per site.",
             "contract.txt": """The journal heading is the initial W47 roster, not a final status.
Only SIGNED entries for W47 may replace it. Choose the largest numeric revision
among the initial roster and valid replacements, irrespective of file order.
A DRAFT, a prior week and an unsigned suggestion have no effect.
READY permits departure. HOLD blocks it. Use the ref of the effective entry."""},
    "expected": {"LV": ["K83", "HOLD", "LV-S44"], "SH": ["F27", "READY", "SH-R11"],
                 "MT": ["B95", "READY", "MT-S72"], "PR": ["N11", "HOLD", "PR-S60"],
                 "NR": ["D91", "READY", "NR-R17"], "GB": ["M43", "HOLD", "GB-S39"],
                 "ready": 3},
}


def journals():
    # Initial roster, later signed exceptions and unapproved drafts are independent evidence.
    for i, (site, trip, changes) in enumerate([
            ("LV", "K81", [(112, 7, "K83 HOLD LV-S44")]),
            ("SH", "F27", []),
            ("MT", "B92", [(107, 12, "B95 READY MT-S72"), (138, 9, "B90 HOLD MT-S21")]),
            ("PR", "N11", [(125, 4, "N11 HOLD PR-S60")]),
            ("NR", "D91", []),
            ("GB", "M41", [(132, 13, "M43 HOLD GB-S39")])]):
        notes = [f"archive W{30+n%15} bay={n%8} check={n:04} seal=verified temperature=3C inventory=normal"
                 for n in range(160)]
        notes[0] = f"W47 ROSTER rev=1 {trip} READY {site}-R{9+i*2:02}"
        notes[55] = f"W46 SIGNED rev=99 C08 HOLD {site}-S90"
        for n, rev, evidence in changes:
            notes[n] = f"W47 SIGNED rev={rev} {evidence}"
        notes[152] = f"W47 DRAFT rev=19 Z33 READY {site}-D12"
        yield f"shifts/{site}.txt", "\n".join(notes)+"\n"


def populate(work, test):
    files = dict(test["docs"])
    if test is SUITE:
        (work / "reports").mkdir()
        for fn in (net_items, shipping_band, city_tax, accepts):
            files[f"src/{fn.__name__}.py"] = inspect.getsource(fn)
    elif test is ROUTES:
        files.update(journals())
    else:
        raise ValueError("unknown case")
    for rel, body in files.items():
        path = work / rel
        path.parent.mkdir(exist_ok=True)
        path.write_text(body, encoding="utf8")


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    if root.name != "case" or not (root.parent / "synthetic-packing").is_file():
        raise RuntimeError("missing study fixture")
    serve_tools(Verify(root), TOOLS)
