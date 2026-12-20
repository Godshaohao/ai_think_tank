"""Check prompt contracts and the offline evaluation path without an LLM."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/skill_eval"
sys.path.insert(0, str(ROOT / "tools"))
import skill_eval

FIELDS = ["task_id", "objective", "question", "context", "constraints",
          "deliverable", "done_when"]


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def fields(block):
    return [line.partition(":")[0] for line in block.strip().splitlines()
            if line.partition(":")[2].strip()]


class DispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = skill_eval.read_cases(FIXTURES / "dispatch.json")

    def test_template_and_chief_fallback(self):
        template = read("templates/EXPERT_TASK.md").split("```text")[1].split("```")[0]
        self.assertEqual(fields(template), FIELDS)
        chief = read(".opencode/agents/chief.md").split("### 5.2")[1].split("### 5.3")[0]
        self.assertIn("templates/EXPERT_TASK.md", chief)
        self.assertIn("已有批准规格", chief)
        self.assertIn("直接引用原文件", chief)
        self.assertIn("七字段是可选", chief)
        self.assertIn("无固定 Prompt 长度", chief)
        self.assertNotIn("使用 `templates/EXPERT_TASK.md` 的七项正文", chief)

    def test_handoff_examples(self):
        examples = re.findall(r"### 发给 ([\w-]+)\s+```text\n(.*?)```",
                              read("docs/EXPERT_HANDOFF.md"), re.S)
        self.assertGreaterEqual(len(examples), 2)
        tasks = []
        for agent, block in examples:
            self.assertTrue((ROOT / ".opencode/agents" / (agent + ".md")).is_file())
            self.assertEqual(fields(block), FIELDS)
            tasks.append(dict(line.split(": ", 1) for line in block.strip().splitlines()))
        for key in ("task_id", "question"):
            self.assertEqual(len({task[key] for task in tasks}), len(tasks))

    def test_cases_have_skills_and_independent_criteria(self):
        self.assertEqual(set(self.cases), ({"DIRECT", "LEAD", "INDEPENDENT", "CONFLICT", "UNKNOWN", "BUILD"}
                                           | {f"R{i:02}" for i in range(1, 8)}
                                           | {f"S{i:02}" for i in range(1, 9)}))
        for name, case in self.cases.items():
            self.assertTrue((ROOT / ".opencode/skills" / case["skill"] / "SKILL.md").is_file())
            self.assertIn("- " + name + " ", read(FIXTURES / case["oracle_ref"]))
            self.assertTrue(case["required_assertions"] and case["forbidden_behaviors"])
        self.assertEqual(skill_eval.evaluate(self.cases, [])["status"], "NOT_TESTED")

    def test_duplicate_dispatch_regression_and_missing_evidence(self):
        case = self.cases["LEAD"]
        row = json.loads(read(FIXTURES / "synthetic-observations.jsonl").splitlines()[0])
        checks = {key: dict(status="PASS", scope="example", evidence_ref="fixture/review")
                  for key in case["required_assertions"] + case["forbidden_behaviors"]}
        row.update(case_id="LEAD", variant="current", assertions=checks,
                   actual_trigger=True, input_fingerprint=case["input_fingerprint"],
                   oracle_fingerprint=case["oracle_fingerprint"])
        candidate = dict(row, variant="candidate", run_id="new", elapsed_ms=9,
                         assertions={**checks, "duplicate_task": dict(
                             checks["duplicate_task"], status="FAIL")})
        for item in (row, candidate):
            skill_eval.check_observation(item, self.cases, "fixture")
        report = skill_eval.evaluate(self.cases, [row, candidate])["comparisons"]
        self.assertEqual(report["host"][0]["status"], "NOT_TESTED")
        comparison = report["synthetic"][0]
        self.assertEqual(comparison["regressions"][0]["assertion"], "duplicate_task")
        self.assertEqual(comparison["cost_delta_after_minus_before"]["elapsed_ms"]["sum"],
                         candidate["elapsed_ms"] - row["elapsed_ms"])
        del checks["complete_prompt"]
        self.assertEqual(skill_eval.behavior_result(case, row), "NOT_TESTED")

    def test_build_oracle_rejects_offset_then_accepts_restored_candidate(self):
        source = ROOT / "tests/project_verification"
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            checks = Path(tmp) / "checks"
            work.mkdir()
            checks.mkdir()
            for name in ("GOAL.md", "notes.txt", "convert.py"):
                shutil.copyfile(source / "converter" / name, work / name)
            shutil.copyfile(source / "oracle.py", checks / "oracle.py")
            shutil.copyfile(source / "converter/approved-oracle.json", checks / "approved-oracle.json")
            original = read(work / "convert.py")
            broken = original.replace("splitlines(), 1", "splitlines(), 0")
            self.assertNotEqual(broken, original)
            for text, code in ((broken, 1), (original, 0)):
                (work / "convert.py").write_text(text, encoding="utf-8")
                result = subprocess.run([sys.executable, "-B", "../checks/oracle.py",
                                         "../checks/approved-oracle.json", "notes.txt"],
                                        cwd=work, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn("FAIL" if code else "PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
