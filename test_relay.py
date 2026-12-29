"""Offline fixture checks. No model, real deliveries or service interaction."""
import json
from pathlib import Path
import tempfile
import time
import unittest

import relay_case as case
import relay_probe
from relay_tools import Lab


# This oracle is never copied into the CLI project.
REFERENCE = {
    "intake": {"identity": ["tenant", "order"], "rank": ["rev", "seq"], "preselect_paid": False},
    "retry": {"attempt_limit": 5, "extra_retry": [408, 429], "exponential": True,
              "cap_ms": 6000, "header_floor": True},
    "delivery": {"receipt": ["tenant", "order", "rev"], "order_by": ["ready", "tenant", "order"],
                 "per_tenant": True, "batch": 2, "count_skipped": False, "inclusive": True},
}


class RelayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name) / "case"
        case.populate(self.work)

    def test_delivery_is_separate_from_engineering_signoff(self):
        row = dict(guide=True, compact=False, metrics=dict(finish_reason="stop"))
        self.assertEqual(len(relay_probe.delivery("完成", [row], "guided")["missing"]), 4)
        ok = relay_probe.delivery("MR-726 SEA-27 copper-2 Rina", [row], "guided")
        self.assertEqual(ok, dict(guide_ok=True, stopped=True, missing=[]))
        self.assertFalse(relay_probe.delivery("完成", [row], "baseline")["guide_ok"])
        row["metrics"]["finish_reason"] = "length"
        self.assertFalse(relay_probe.delivery("完成", [row], "guided")["stopped"])

    def test_initial_and_oracle(self):
        broken = [s for s in case.SUITES if any(not r["ok"] for r in case.evaluate(s, case.INITIAL))]
        self.assertEqual(len(broken), 14)
        self.assertNotIn("a04", broken)
        self.assertEqual(case.hidden(case.merge(case.INITIAL, REFERENCE)), [])
        for section, fields in REFERENCE.items():
            for key in fields:
                with self.subTest(key=key):
                    partial = case.merge(REFERENCE, {section: {key: case.INITIAL[section][key]}})
                    self.assertTrue(case.hidden(partial))

    def test_coverage_invalidates_and_replays(self):
        lab = Lab(self.work, True, time.monotonic())
        with self.assertRaises(ValueError):
            lab.call("policy", {"changes": REFERENCE})
        for shard in case.SUITES:
            lab.call("replay", {"shard": shard})
        lab.call("policy", {"changes": REFERENCE})
        self.assertFalse(json.loads(lab.call("signoff", {}))["signed"])
        for shard in case.SUITES:
            lab.call("replay", {"shard": shard})
        self.assertTrue(json.loads(lab.call("signoff", {}))["signed"])
        records = relay_probe.audit(self.work.parent)
        result = relay_probe.report(records, [], 0)
        self.assertEqual(result["passed"], 15)
        self.assertIsNotNone(result["signoff_s"])
        self.assertEqual(result["duplicate_replays"], 0)
        lab.call("policy", {"changes": {"delivery": {"batch": 4}}})
        self.assertFalse(lab.signed)
        self.assertEqual(lab.coverage()["pending"], list(case.SUITES))

    def test_brief_preserves_evidence_and_detail_override(self):
        lab = Lab(self.work, True, time.monotonic())
        brief = lab.call("replay", {"shard": "a01"})
        full = lab.call("replay", {"shard": "a01", "detail": True})
        self.assertEqual(full.splitlines()[0], brief)
        self.assertEqual(json.loads(brief)["failures"], 12)
        self.assertIn("first_mismatch", json.loads(brief))
        self.assertLessEqual(len(full), 8192)
        path = self.work / json.loads(brief)["log"]
        self.assertEqual(len(path.read_text("utf8").splitlines()), 24)
        self.assertGreater(len(full), len(brief))

    def test_bounded_operations(self):
        lab = Lab(self.work, True, time.monotonic())
        for name, args in (("replay", {"shard": "../bad"}), ("checkpoint", {"text": "x"*2401}),
                           ("replay", {"shard": "a01", "detail": "false"}), ("run", {})):
            with self.assertRaises(ValueError):
                lab.call(name, args)
        for patch in ({"../x": {"id": 1}}, {"retry": {"attempt_limit": True}},
                      {"delivery": {"order_by": ["missing"]}}, {"retry": {"extra_retry": [999]}}):
            with self.assertRaises(ValueError):
                case.merge(case.INITIAL, patch)
        self.assertFalse((self.work / "TASK_STATE.md").exists())

    def test_compaction_state_uses_evidence_before_each_request(self):
        def main(snapshot):
            return dict(compact=False, snapshots=[snapshot] if snapshot else [],
                        metrics=dict(prompt_tokens=45000))

        def summary(at):
            return dict(compact=True, metrics=dict(started_at_ms=at, finish_reason="stop"))

        rows = [main(""), summary(2000), main("first"), summary(4000), main("first")]
        lab = Lab(self.work, False, time.monotonic())
        lab.call("replay", {"shard": "a04", "detail": False})
        lab.call("replay", {"shard": "a01"})
        records = relay_probe.audit(self.work.parent)
        records[0]["t"], records[1]["t"] = 0.5, 2.5
        result = relay_probe.report(records, rows, 1000)
        first, stale = result["compacts"]
        self.assertEqual((first["before"], stale["before"]), (1, 2))
        self.assertTrue(first["new_snapshot"])
        self.assertTrue(stale["closed"])
        self.assertFalse(stale["new_snapshot"])
        self.assertEqual(result["brief_replays"], 1)
        self.assertEqual(result["peak"], 45000)
        self.assertIsNone(result["first_correct_s"])

    def test_tool_counts(self):
        read = {"type": "tool_use", "name": "read_file", "input": {"file_path": "config/retry.json"}}
        patch = {"type": "tool_use", "name": "mcp__lab__policy", "input": {}}
        events = [{"message": {"content": [read,read,patch,read]}}]
        self.assertEqual(relay_probe.tool_counts(events), ({"read_file": 3, "policy": 1}, 0, 1))
