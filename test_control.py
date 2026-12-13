"""Control contract tests. No weights or running service required."""
import io
import json
from argparse import Namespace
from urllib.error import HTTPError
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import dustflow
import lifecycle


class ControlTests(unittest.TestCase):
    def invoke(self, *args, code=0):
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run([str(dustflow.ROOT / "DustFlow.cmd"), *args, "--json"],
                                    cwd=cwd, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        doc = json.loads(result.stdout)
        self.assertEqual(doc["ok"], code == 0)
        self.assertEqual(doc["version"], dustflow.VERSION)
        return doc

    def test_json_from_another_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "sample.json"
            config.write_text(json.dumps({"default": "a", "models": {"a": {"path": "a.gguf"}}}))
            doc = self.invoke("list", "--config", str(config))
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

    @patch("lifecycle.signal", return_value=True)
    @patch("lifecycle.build_opener")
    def test_native_status_and_legacy_fallback(self, opener, signal):
        client = opener.return_value
        status = dict(version="1.3.0", state="ready", model="a", context=8192,
                      busy=False, idle_remaining_s=250, cache={"enabled": False})
        client.open.return_value = io.BytesIO(json.dumps(status).encode())
        result = lifecycle.inspect_service(1260)
        client.open.assert_called_once_with("http://127.0.0.1:1260/dustflow/status", timeout=2)
        self.assertEqual(result, dict(base_url="http://127.0.0.1:1260/v1", managed=True,
                                      server_version=status.pop("version"), **status))
        props = io.BytesIO(b'{"is_sleeping":true,"default_generation_settings":{"n_ctx":4096}}')
        props.headers = {"X-DustFlow-Version": "1.1.0"}
        client.open.side_effect = [HTTPError("url", 404, "", {}, None), props,
                                   io.BytesIO(b'{"data":[{"id":"old"}]}')]
        result = lifecycle.inspect_service(1260)
        self.assertEqual((result["server_version"], result["state"], result["model"], result["context"]),
                         ("1.1.0", "sleeping", "old", 4096))

    @patch("lifecycle.inspect_service", return_value={"state": "stopped"})
    @patch("lifecycle.subprocess.Popen")
    def test_start_failure_reports_both_logs_without_json_noise(self, popen, inspect):
        args = Namespace(timeout=5, prefix_checkpoint=None, no_disk_cache=False, json=True)
        with tempfile.TemporaryDirectory() as tmp, patch("lifecycle.LOGS_DIR", Path(tmp)), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            log = Path(tmp) / "dustflow.log"
            log.write_bytes(b"old")
            (Path(tmp) / "backend.log").write_bytes(b"backend failed\n\n")

            def launch(command, **kwargs):
                kwargs["stdout"].write(b"gateway failed\n")
                child = Mock(returncode=1)
                child.poll.return_value = 1
                return child

            popen.side_effect = launch
            with self.assertRaises(RuntimeError) as exc:
                lifecycle.start(1260, "test.json", "a", args)
            self.assertIn("gateway failed", str(exc.exception))
            self.assertIn("backend failed", str(exc.exception))
            self.assertEqual((Path(tmp) / "dustflow.prev.log").read_bytes(), b"old")
            self.assertEqual(output.getvalue(), "")

    def test_status_output(self):
        with patch("sys.argv", ["dustflow.py", "status"]), patch("sys.stdout", new_callable=io.StringIO) as out:
            dustflow.output("status", state="ready", model="a", context=8192, cache={"enabled": False})
        self.assertIn("ready", out.getvalue())
        self.assertIn("disk_cache: disabled", out.getvalue())
