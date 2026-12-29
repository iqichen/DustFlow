"""Synthetic metadata only. Never open a real service log in this test."""
import argparse
import json
import unittest

import task_metrics


class MetadataTests(unittest.TestCase):
    def test_window_and_projection(self):
        base = dict(model="qwen4-35b", started_at_ms=101, total_ms=501, request_id="secret",
                    tool_chars=44, first_text_ms=None, finish_reason="stop",
                    prompt_tokens="secret", answer="private", messages=[{"content":"private"}])
        lines = [b"not JSON", b"{", b'{"model":[]}', b"{" + b"x"*9000]
        for patch in ({}, {"started_at_ms": 104, "model": "qwen4-35b-compact",
                            "finish_reason": "private", "tool_chars": False, "cancelled": True, "backend_disconnected": True},
                      {"started_at_ms": 100}, {"started_at_ms": 105}, {"model": "private"}):
            lines.append(json.dumps({**base, **patch}).encode())
        rows = list(task_metrics.select(lines, 101, 105))
        self.assertEqual(rows, [
            dict(at_ms=0, kind="main", total_ms=501, tool_chars=44, finish_reason="stop"),
            dict(at_ms=3, kind="compact", total_ms=501, cancelled=True, backend_disconnected=True),
        ])

    def test_requires_timezone(self):
        self.assertEqual(task_metrics.instant("2026-12-29T06:00:00-06:00"),
                         task_metrics.instant("2026-12-29T12:00:00+00:00"))
        with self.assertRaises(argparse.ArgumentTypeError):
            task_metrics.instant("2026-12-29T06:00:00")
