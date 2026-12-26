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
        self.config.write_text(json.dumps(self.cfg))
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
        with patch("sys.argv", ["dustflow.py", "--config", str(self.config)]), patch("dustflow.command", return_value=(1260, [])), \
                patch("dustflow.socket.socket") as sock:
            sock.return_value.__enter__.return_value.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
            with self.assertRaisesRegex(OSError, "1260/health"):
                dustflow.main()

    def test_example_profile(self):
        cfg = dustflow.load_config(dustflow.ROOT / "example.json")
        opts = cfg["models"][cfg["default"]]["options"]
        self.assertEqual(cfg["cache_limit_mib"], 8192)
        self.assertEqual(opts, dict(
            context=98304, kv="q8_0", reserve_mib=600, cache_mib=1024,
            ctx_checkpoints=6, checkpoint_min_step=8192, ubatch=1024,
            reasoning="on", effort="high", reasoning_preserve=False, reasoning_budget=2560,
            reasoning_budget_message=(
                "Time to conclude. Use the evidence already gathered. "
                "Choose the next concrete action or give a concise final answer. "
                "Do not repeat previous analysis."
            ),
            threads=8, batch_threads=20, mtp_tokens=2,
        ))
        desktop = json.loads((dustflow.ROOT / "qwen.example.json").read_text(encoding="utf8"))
        self.assertIs(desktop["ui"]["enableFollowupSuggestions"], False)
        provider = desktop["modelProviders"]["openai"][0]
        self.assertEqual(provider["id"], cfg["default"])
        self.assertEqual(provider["baseUrl"], f"http://127.0.0.1:{cfg['port']}/v1")
        self.assertEqual(provider["generationConfig"]["contextWindowSize"], 98304)
        self.assertEqual(provider["generationConfig"]["contextWindowSize"], opts["context"])
        compact = desktop["modelProviders"]["openai"][1]
        self.assertEqual(compact["id"], provider["id"] + "-compact")
        self.assertEqual(desktop["compactionModel"], compact["id"])
        self.assertEqual(compact["baseUrl"], provider["baseUrl"])
        self.assertEqual(compact["generationConfig"]["contextWindowSize"], opts["context"])
        self.assertEqual(compact["generationConfig"]["samplingParams"]["max_tokens"], 20000)
        self.assertEqual(provider["generationConfig"]["samplingParams"]["max_tokens"], 4096)
        self.assertEqual(provider["capabilities"]["reasoning"]["defaultEffort"], "high")

    def test_checkpoint_cli(self):
        self.assertEqual(dustflow.checkpoint_value("auto"), "auto")
        self.assertEqual(dustflow.checkpoint_value("0"), 0)
        with patch("sys.argv", ["dustflow.py", "check", "--config", str(self.config), "--prefix-checkpoint", "4096"]), \
                patch("dustflow.command", return_value=(1260, ["-c", "4096"])), \
                patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                dustflow.main()

    def test_check_backend_aliases(self):
        import gateway
        _, cmd = self.run_command()
        with patch("sys.argv", ["dustflow.py", "check", "--json", "--config", str(self.config)]), \
                patch("dustflow.shutil.which", return_value="llama-server"), patch("builtins.print") as log, \
                patch("gateway.socket.socket") as sock:
            sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 50001)
            dustflow.main()
            info = json.loads(log.call_args.args[0])
            args = gateway.backend_command(cmd, disk=True)
            self.assertEqual(info["command"], dustflow.subprocess.list2cmdline(args))
            self.assertEqual(info["model"], "a")
            self.assertIn("--alias a,a-compact ", info["command"])
            self.assertIn("--slot-save-path", args)
            plain = gateway.backend_command(cmd, disk=False)
            self.assertNotIn("--slot-save-path", plain)
            self.assertEqual(gateway.backend_command(plain, disk=False), plain)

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

    def test_cache_and_loading_options(self):
        for name in ("ctx_checkpoints", "checkpoint_min_step"):
            for value in (0, 8192):
                self.assertEqual(dustflow.options({name: value}), ["--" + name.replace("_", "-"), str(value)])
            for value in (True, -1, 1.5, "8"):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    dustflow.options({name: value})
        for mode in ("auto", "none", "mmap", "mlock", "mmap+mlock", "dio"):
            self.assertEqual(dustflow.options({"load_mode": mode}), ["--load-mode", mode])
        self.assertEqual(dustflow.options({"reasoning_preserve": True}), ["--reasoning-preserve"])
        self.assertEqual(dustflow.options({"reasoning_preserve": False}), ["--no-reasoning-preserve"])
        self.assertEqual(dustflow.options({"reasoning_budget_message": "Stop now."}),
                         ["--reasoning-budget-message", "Stop now."])
        for opt in ({"load_mode": "unknown"}, {"load_mode": True}, {"reasoning_preserve": 0},
                    {"reasoning_preserve": 1}, {"reasoning_preserve": "false"},
                    {"reasoning_budget_message": ""}, {"reasoning_budget_message": "   "},
                    {"reasoning_budget_message": 123}):
            with self.subTest(opt=opt), self.assertRaises(ValueError):
                dustflow.options(opt)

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
            self.assertEqual(cmd[cmd.index("--sleep-idle-seconds") + 1], "1800")

    def test_idle_disabled_and_xhigh(self):
        self.cfg["idle_minutes"] = 0
        self.cfg["models"]["a"]["options"]["effort"] = "xhigh"
        _, cmd = self.run_command()
        self.assertNotIn("--sleep-idle-seconds", cmd)
        self.assertEqual(cmd[cmd.index("--reasoning-effort")+1], "xhigh")

    def test_config_defaults_and_invalid_values(self):
        cfg = dustflow.load_config(self.config)
        self.assertEqual((cfg["idle_minutes"], cfg["disk_cache"], cfg["cache_limit_mib"],
                          cfg["prefix_checkpoint"]), (30, True, 4096, "auto"))
        for field, values in {"idle_minutes": [-1, True, 1.5], "cache_limit_mib": [255, 512.0],
                              "disk_cache": [0, "yes"], "prefix_checkpoint": [-1, False, "512"],
                              "other": [1]}.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.config.write_text(json.dumps({**self.cfg, field: value}))
                    dustflow.load_config(self.config)

    def test_serve_config_and_cli_overrides(self):
        from diskcache import MIB
        for disk, flags, expected, prefix in (
            (False, [], False, 512), (True, [], True, 512),
            (True, ["--no-disk-cache", "--prefix-checkpoint", "0"], False, 0)
        ):
            self.cfg.update(idle_minutes=2, prefix_checkpoint=512, disk_cache=disk, cache_limit_mib=256)
            self.config.write_text(json.dumps(self.cfg))
            with patch("sys.argv", ["dustflow.py", "serve", "--config", str(self.config), *flags]), \
                    patch("dustflow.command", return_value=(1260, ["-c", "4096"])), \
                    patch("dustflow.socket"), patch("gateway.serve", return_value=0) as serve:
                dustflow.main()
            serve.assert_awaited_once_with(1260, ["-c", "4096"], 120, prefix_checkpoint=prefix,
                                           disk=expected, cache_limit=256*MIB, log_dir=dustflow.LOGS_DIR)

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
