"""Control contract tests. No weights or running service required."""
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dustflow
import lifecycle


class ControlTests(unittest.TestCase):
    def invoke(self, *args, code=0):
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run([str(dustflow.ROOT / "DustFlow.cmd"), *args, "--json"],
                                    cwd=cwd, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        doc = json.loads(result.stdout)
        self.assertEqual(doc["ok"], code == 0)
        self.assertEqual(doc["version"], dustflow.VERSION)
        return doc

    def test_json_from_another_directory(self):
        doc = self.invoke("list", "--config", str(dustflow.ROOT / "example.json"))
        self.assertIn(doc["default"], doc["models"])
        self.invoke("--version")

    def test_errors_are_machine_readable(self):
        self.invoke("start", "--config", "missing.json", code=1)
        self.invoke("invalid", code=2)

    def test_idle_stop_is_safe(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.assertEqual(lifecycle.inspect_service(port)["state"], "stopped")
        lifecycle.stop(port, 1)

    @patch("lifecycle.inspect_service", return_value=dict(state="ready", managed=False))
    @patch("lifecycle.signal", return_value=False)
    def test_unmanaged_service_is_left_alone(self, signal, inspect):
        with self.assertRaises(RuntimeError):
            lifecycle.stop(1260, 1)

    def test_restart_validates_before_stop(self):
        with patch("sys.argv", ["dustflow.py","restart","--config","missing.json"]), \
                patch("lifecycle.stop") as stop, self.assertRaises(FileNotFoundError):
            dustflow.main()
        stop.assert_not_called()
