"""Offline checks for the isolated Qwen task probe. No CLI or model is started."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import task_probe


class TaskProbeTests(unittest.TestCase):
    def test_main_and_compact_use_temporary_home_and_port(self):
        with TemporaryDirectory() as tmp:
            home, work = task_probe.workspace(Path(tmp), 43210, True)
            settings = json.loads((home / ".qwen/settings.json").read_text("utf8"))
            providers = settings["modelProviders"]["openai"]
            self.assertEqual({p["id"] for p in providers}, {"qwen4-35b", "qwen4-35b-compact"})
            for model in [settings["model"], *providers]:
                self.assertEqual(model["baseUrl"], "http://127.0.0.1:43210/v1")
            self.assertEqual(settings["compactionModel"], "qwen4-35b-compact")
            self.assertEqual(settings["tools"]["core"], ["read_file"])
            self.assertTrue((work / "QWEN.md").exists())
            env = task_probe.isolated(home)
            for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
                self.assertEqual(env[key], str(home))

    def test_report_count_and_threshold_are_not_totals(self):
        wrong = "12 个分区\n东区 正式总数 800，失败 13\n西区 正式总数 200，失败 8\n合并失败率 = 2.1%（门槛 2%）"
        self.assertCountEqual(task_probe.missing_totals(wrong), ["东区", "combined_rate"])
        self.assertEqual(task_probe.missing_totals(wrong.replace("13", "12").replace("2.1", "2.0")), [])

    def test_region_names_with_sources_and_explicit_arithmetic(self):
        answer = ("**东区**（part-013/023/033/050/060/070/087/097，共 8 份）：正式总数 8×100 = **800**，"
                  "失败 1+1+1+1+2+2+2+2 = **12**（1.50%）\n"
                  "**西区**（part-006/016/043/080，共 4 份）：正式总数 4×50 = **200**，失败 2×4 = **8**（4.00%）\n"
                  "**合并**：正式总数 800+200 = **1000**，失败 12+8 = **20** → 合并失败率 **20/1000 = 2.00%**")
        self.assertEqual(task_probe.missing_totals(answer), [])
        self.assertEqual(task_probe.missing_totals(answer.replace("**800**", "**750**")), ["东区"])

    def test_reject_bad_measurement_even_if_threshold_is_present(self):
        text = "AX-731，苏禾，合并失败率 3%，门槛严格低于 2%，决定不回滚，禁止自动重试，星期四"
        for recall in (True, False):
            self.assertCountEqual(task_probe.missing_facts(text, recall), ["rate", "decision"])

    def test_recall_checks_all_six_facts(self):
        answer = "AX-731 苏禾 2.00% 回滚 禁止自动重试 星期四"
        self.assertEqual(task_probe.missing_facts(answer, True), [])
        for fact in answer.split():
            with self.subTest(fact=fact):
                self.assertEqual(len(task_probe.missing_facts(answer.replace(fact, ""), True)), 1)
        wrong = answer.replace("2.00%", "12%").replace("731", "7310")
        self.assertCountEqual(task_probe.missing_facts(wrong, True), ["rate", "ticket"])
