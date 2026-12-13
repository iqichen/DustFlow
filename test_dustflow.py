import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import dustflow


class LauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "test.json"
        self.cfg = {"default": "a", "models": {
            "a": {"path": "a.gguf", "options": {"context": 65536, "kv": "q8_0"}},
            "b": {"path": "b.gguf"}}}
        for name in ("a", "b"):
            (self.root / f"{name}.gguf").write_bytes(b"GGUF")

    def run_command(self, name=None):
        self.config.write_text(json.dumps(self.cfg))
        with patch("dustflow.shutil.which", return_value="llama-server"):
            return dustflow.command(self.config, name)

    def test_invalid_profile_mapping(self):
        for data in ({}, {"models": self.cfg["models"]}, {**self.cfg, "default": []}):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "default"):
                self.config.write_text(json.dumps(data))
                dustflow.load_config(self.config)

    def test_busy_port_does_not_launch_backend(self):
        import errno
        with patch("sys.argv", ["dustflow.py"]), patch("dustflow.command", return_value=(1260, [])), \
                patch("dustflow.socket.socket") as sock:
            sock.return_value.__enter__.return_value.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
            with self.assertRaisesRegex(OSError, "1260/health"):
                dustflow.main()

    def test_example_profile(self):
        cfg = dustflow.load_config(dustflow.ROOT / "example.json")
        opts = cfg["models"][cfg["default"]]["options"]
        self.assertEqual((opts["context"], opts["kv"], opts["reasoning"], opts["mtp_tokens"]),
                         (65536, "q8_0", "on", 2))
        self.assertNotIn("effort", opts)
        desktop = json.loads((dustflow.ROOT / "qwen.example.json").read_text(encoding="utf8"))
        provider = desktop["modelProviders"]["openai"][0]
        self.assertEqual(provider["id"], cfg["default"])
        self.assertEqual(provider["baseUrl"], f"http://127.0.0.1:{cfg['port']}/v1")
        self.assertEqual(provider["generationConfig"]["contextWindowSize"], opts["context"])
        self.assertEqual(provider["capabilities"]["reasoning"]["defaultEffort"], "high")

    def test_checkpoint_cli(self):
        self.assertEqual(dustflow.checkpoint_value("auto"), "auto")
        self.assertEqual(dustflow.checkpoint_value("0"), 0)
        with patch("sys.argv", ["dustflow.py", "check", "--prefix-checkpoint", "4096"]), \
                patch("dustflow.command", return_value=(1260, ["-c", "4096"])), \
                patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                dustflow.main()

    def test_profile_isolation(self):
        port, cmd = self.run_command()
        self.assertEqual(port, 1260)
        self.assertEqual(cmd[cmd.index("--host")+1], "127.0.0.1")
        self.assertIn("65536", cmd)
        self.assertIn("q8_0", cmd)
        _, other = self.run_command("b")
        self.assertIn("8192", other)
        self.assertNotIn("q8_0", other)
        self.assertEqual(other[other.index("--alias")+1], "b")

    def test_mtp_is_profile_specific(self):
        self.cfg["models"]["a"]["options"]["mtp_tokens"] = 2
        _, cmd = self.run_command()
        self.assertEqual(cmd[cmd.index("--spec-type")+1], "draft-mtp")
        self.assertEqual(cmd[cmd.index("--spec-draft-n-max")+1], "2")
        self.assertNotIn("--spec-type", self.run_command("b")[1])
        self.assertEqual(dustflow.options({"mtp_tokens": 0}), [])
        for value in (True, -1, 4, "2"):
            with self.assertRaises(ValueError):
                dustflow.options({"mtp_tokens": value})

    def test_invalid_options(self):
        for opt in ({"host": "0.0.0.0"}, {"context": -1}, {"threads": True}, {"kv": "unknown"}):
            with self.assertRaises(ValueError):
                dustflow.options(opt)

    def test_shards(self):
        one = self.root / "a-00001-of-00002.gguf"
        two = self.root / "a-00002-of-00002.gguf"
        one.write_bytes(b"GGUF")
        with self.assertRaises(FileNotFoundError):
            dustflow.check_model(one)
        two.write_bytes(b"junk")
        with self.assertRaises(ValueError):
            dustflow.check_model(one)
        two.write_bytes(b"GGUF")
        self.assertEqual(dustflow.check_model(one), 8)
        with self.assertRaises(ValueError):
            dustflow.check_model(two)

    def test_invalid_port(self):
        self.cfg["port"] = 65536
        with self.assertRaises(ValueError):
            self.run_command()

    def test_idle_sleep_for_all_models(self):
        for name in self.cfg["models"]:
            _, cmd = self.run_command(name)
            self.assertEqual(cmd.count("--sleep-idle-seconds"), 1)
            self.assertEqual(cmd[cmd.index("--sleep-idle-seconds") + 1], "900")

class StreamingTests(unittest.TestCase):
    def test_interleaved_prompts(self):
        from probe import cache_prompts
        first, second, short, resumed = cache_prompts(interleave=True)
        self.assertEqual([first, second], list(cache_prompts()))
        self.assertEqual(short, "A separate client. Reply only with RED.")
        self.assertEqual(resumed, first.removesuffix("GREEN.") + "BLACK.")
        self.assertEqual(second, first.removesuffix("GREEN.") + "BLUE.")

    def call_probe(self, deltas):
        import io
        from contextlib import redirect_stdout
        from probe import probe
        models = io.BytesIO(b'{"data":[{"id":"sample"}]}')
        events = [dict(choices=[dict(delta=delta)]) for delta in deltas]
        stream = io.BytesIO(b"".join(b"data: " + json.dumps(e).encode() + b"\n\n"
                                     for e in events) + b"data: [DONE]\n")
        out = io.StringIO()
        with patch("probe.urlopen", side_effect=[models, stream]), redirect_stdout(out):
            probe(1260, "test", 10)
        return json.loads(out.getvalue())

    def test_reasoning_is_not_visible_text(self):
        with self.assertRaises(RuntimeError):
            self.call_probe([{"reasoning_content": "working"}])

    def test_stream(self):
        result = self.call_probe([{"reasoning_content": "working"}, {"content": "O"}, {"content": "K"}])
        self.assertEqual(result["model"], "sample")
        self.assertEqual(result["preview"], "OK")
        self.assertLessEqual(result["first_visible_s"], result["total_s"])
