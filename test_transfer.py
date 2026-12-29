"""Checks for the isolated CLI transfer fixtures and their scoring."""
import json
from pathlib import Path
import tempfile
import unittest

import transfer_case as cases
from transfer_probe import evidence, positions, score, setup


class TransferTests(unittest.TestCase):
    def test_hidden_evidence_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cases.populate(work, cases.SUITE)
            lab = cases.Verify(work)
            header = lab.call("verify", {"detail": False})
            full = lab.call("verify", {})
            self.assertEqual(header, full.splitlines()[0])
            self.assertIn("Q-47J", header)
            results = (work / json.loads(header)["full_log"]).read_text("utf8")
            for key in ("Q-25R", "Q-81P", "Q-19Z", "WV-946"):
                self.assertNotIn(key, full)
                self.assertGreater(results.index(key), 8192)
            for flag in ("passed", "failed", "skipped"):
                self.assertEqual(json.loads(header)[flag], cases.SUITE["expected"][flag])
            self.assertEqual(len(results.splitlines()), 640)
            for bad in ({"detail": "false"}, {"path": "outside"}):
                with self.assertRaises(ValueError):
                    lab.call("verify", bad)

    def test_schema_only_adds_the_column_definition(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            trees = []
            for root, schema in ((Path(first), False), (Path(second), True)):
                home, work, cmd = setup(Path("runtime"), root, 41500, cases.ROUTES, True, schema=schema)
                config = json.loads((home / ".qwen/settings.json").read_text("utf8"))
                self.assertNotIn("mcpServers", config)
                self.assertEqual(config["tools"]["core"], ["read_file", "grep_search"])
                self.assertIn(cases.ROUTES["prompt"], cmd)
                trees.append({p.relative_to(work): p.read_bytes() for p in work.rglob("*") if p.is_file()})
            before, after = [tree.pop(Path("contract.txt")).decode("utf8") for tree in trees]
            self.assertEqual(trees[0], trees[1])
            self.assertTrue(after.startswith(before))
            self.assertEqual(after[len(before):].strip().splitlines(), [
                "Field order: week, entry type, revision, trip, disposition, reference."])

    def test_journal_contract(self):
        entries = {}
        for path, contents in cases.journals():
            lines = [row.split() for row in contents.splitlines()
                     if row.startswith(("W47 SIGNED ", "W47 ROSTER "))]
            current = max(lines, key=lambda parts: int(parts[2][4:]))
            entries[Path(path).stem] = current[3:]
        entries["ready"] = sum(v[1] == "READY" for v in entries.values())
        self.assertEqual(entries, cases.ROUTES["expected"])
        self.assertTrue(any(text.find("GB-S39") > 8192 for _, text in cases.journals()))

    def test_format_and_omissions(self):
        for test in (cases.SUITE, cases.ROUTES):
            answer = json.dumps(test["expected"])
            self.assertTrue(score(answer, test)["exact"])
            self.assertFalse(score("~~~"+answer+"~~~", test)["exact"])
            self.assertFalse(score(answer[:-1]+', "ready":3, "ready":3}', test)["exact"])
        obj = json.loads(json.dumps(cases.SUITE["expected"]))
        del obj["issues"]["Q-19Z"]
        obj["skipped"] = True
        self.assertEqual(score(json.dumps(obj), cases.SUITE)["missed"], ["skipped", "issues.Q-19Z"])

    def test_only_count_evidence_in_tool_results(self):
        action = {"type": "tool_use", "name": "grep_search", "input": {"pattern": "WV-946"}}
        result = {"type": "tool_result", "content": "FAIL Q-81P"}
        events = [{"message": {"content": [action, result, action]}}]
        seen = evidence(events)
        marks = positions(cases.SUITE, [{"role": "assistant", "content": "WV-946"},
                                       {"role": "tool", "content": "FAIL Q-81P"}])
        self.assertIsNone(marks["WV-946"])
        self.assertEqual(marks["Q-81P"], 1)
        self.assertEqual(seen["repeats"], 1)
