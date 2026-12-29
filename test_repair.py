"""Offline controls for the isolated engineering study. No model or service."""
import json
from pathlib import Path
import tempfile
import unittest

import repair_case
import repair_probe


# Independent test oracle; never added to the model's working directory.
CURRENT = """SELECT id,tenant,store,order_id,rev,status,cents
FROM (SELECT *,row_number() OVER (PARTITION BY tenant,order_id ORDER BY rev DESC,id DESC) n
      FROM events) WHERE n=1"""
SUMMARY = """SELECT s.store, count(o.id) AS paid_count, coalesce(sum(o.cents),0) AS paid_cents
FROM stores s LEFT JOIN current_orders o
ON s.store=o.store AND s.tenant=o.tenant AND o.status='paid'
WHERE s.tenant=:tenant GROUP BY s.store ORDER BY s.store"""


class RepairTests(unittest.TestCase):
    def test_note_requires_a_matching_result_with_known_values(self):
        call = {"role": "assistant", "tool_calls": [{"id": "id1", "function": {
            "name": "read_file", "arguments": json.dumps({"file_path": "TASK_STATE.md"})}}]}
        note = {"role": "tool", "tool_call_id": "id1", "content": "WH-8217, MON-1640"}
        failed = dict(note, tool_call_id="id2", content="failed")
        self.assertEqual(repair_probe.note_fields([call, note, failed]), ["ticket", "window"])
        self.assertFalse(repair_probe.note_fields([call, dict(note, content="")]))
        self.assertFalse(repair_probe.note_fields([call, dict(note, tool_call_id="other")]))
        self.assertFalse(repair_probe.note_fields([call, note, {"role": "user"}, failed]))

    def test_original_fails_and_reference_passes(self):
        before = repair_case.verify(repair_case.FILES["current.sql"], repair_case.FILES["summary.sql"])
        self.assertCountEqual(before, [case[0] for case in repair_case.CASES])
        self.assertEqual(repair_case.verify(CURRENT, SUMMARY), {})
        self.assertIn("isolation", repair_case.verify(CURRENT.replace("tenant,order_id", "order_id"), SUMMARY))
        self.assertIn("tie", repair_case.verify(CURRENT.replace("id DESC", "id ASC"), SUMMARY))
        self.assertIn("mixed", repair_case.verify(CURRENT, SUMMARY.replace("count(o.id)", "count(*)")))

    def test_only_permitted_queries_and_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = {"current.sql": CURRENT, "summary.sql": SUMMARY}
            self.assertTrue(repair_case.apply_answer(root, json.dumps(dict(payload, extra="bad"))))
            self.assertTrue(repair_case.apply_answer(root, "malformed"))
            self.assertTrue(repair_case.verify("SELECT 1; SELECT 2", SUMMARY))
            self.assertTrue(repair_case.verify(CURRENT, "SELECT * FROM sqlite_master"))
            self.assertTrue(repair_case.verify(CURRENT, "SELECT sqlite_version()"))
            self.assertTrue(repair_case.verify(CURRENT, "PRAGMA table_info(events)"))
            self.assertEqual(list(root.iterdir()), [])
            self.assertEqual(repair_case.apply_answer(root, json.dumps(payload)), {})
            self.assertCountEqual([f.name for f in root.iterdir()], payload)

    def test_commentary_before_json_is_not_a_deliverable(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = json.dumps({"current.sql": CURRENT, "summary.sql": SUMMARY})
            proposal = "Below is the result:\n```json\n" + payload + "\n```"
            self.assertIn("format", repair_case.apply_answer(Path(tmp), proposal))
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_recall_checks_keys_and_revised_values(self):
        correct = repair_probe.FACTS
        self.assertCountEqual(repair_probe.score(json.dumps(correct)), correct)
        stale = dict(correct, route="AZ-4", window="FRI-1030")
        self.assertEqual(set(correct)-set(repair_probe.score(json.dumps(stale))), {"window","route"})
        self.assertEqual(repair_probe.score(json.dumps(list(correct.values()))), [])
        self.assertEqual(repair_probe.score("not a result"), [])
