import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/skill_eval.py"
FIXTURES = ROOT / "tests/skill_eval"
CASES = FIXTURES / "cases.json"
spec = importlib.util.spec_from_file_location("skill_eval", TOOL)
skill_eval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skill_eval)


class SkillEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = skill_eval.read_cases(CASES)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.path = self.tmp / "observations.jsonl"

    def observation(self, case_id="CTX-LOAD", **changes):
        case = self.cases[case_id]
        keys = case["required_assertions"] + case["forbidden_behaviors"]
        return {
            "schema_version": 1,
            "case_id": case_id,
            "run_id": f"r-{case_id}",
            "trial_id": "trial-1",
            "variant": "current",
            "skill_revision": "v1",
            "model": "fixture-model",
            "provider": "fixture",
            "source": "synthetic",
            "tool_fingerprint": "1" * 64,
            "environment_fingerprint": "2" * 64,
            "budget_fingerprint": "3" * 64,
            "input_fingerprint": case["input_fingerprint"],
            "oracle_fingerprint": case["oracle_fingerprint"],
            "actual_trigger": case["expected_trigger"],
            "trigger_evidence_ref": "fixture/loaded",
            "cache_mode": "inclusive",
            "elapsed_ms": 10,
            "recorded_input": None,
            "tool_calls": 2,
            "cost_evidence_ref": "fixture/operators",
            "assertions": {
                key: {"status": "PASS", "scope": "synthetic", "evidence_ref": "fixture/diff"}
                for key in keys
            },
            **changes,
        }

    def load_rows(self, values):
        self.path.write_text("\n".join(json.dumps(value) for value in values), encoding="utf-8")
        return skill_eval.read_observations(self.path, self.cases)

    def test_fixtures_cover_three_skills_and_both_trigger_polarities(self):
        self.assertEqual(len(self.cases), 6)
        for skill in ("engineering-writing", "context-management", "project-memory-management"):
            self.assertEqual(
                {case["expected_trigger"] for case in self.cases.values() if case["skill"] == skill},
                {True, False},
            )

    def test_trigger_and_unknown(self):
        rows = self.load_rows([
            self.observation(),
            self.observation("CTX-SKIP"),
            self.observation("WRITE-SKIP", actual_trigger=True),
            self.observation("WRITE-LOAD", actual_trigger="unknown", trigger_evidence_ref=None),
        ])
        summary = skill_eval.evaluate(self.cases, rows)["sources"]["synthetic"]["current"]
        self.assertEqual(summary["trigger"]["expected_load"], {
            "correct": 1, "incorrect": 0, "known": 1, "total": 2, "unknown": 1,
        })
        self.assertEqual(summary["trigger"]["expected_skip"]["incorrect"], 1)
        self.assertEqual(summary["trigger"]["expected_skip"]["correct"], 1)
        self.assertEqual(summary["no_observation"], ["MEM-LOAD", "MEM-SKIP"])
        self.assertEqual(summary["cost"]["recorded_input"], {
            "known": 0, "total": 4, "min": None, "max": None, "sum": None,
        })

    def test_all_behavior_statuses_and_missing_assertion(self):
        for status in skill_eval.STATUSES:
            row = self.observation()
            row["assertions"]["old_section_unchanged"]["status"] = status
            with self.subTest(status=status):
                output = skill_eval.evaluate(self.cases, self.load_rows([row]))
                self.assertEqual(output["observations"][0]["behavior"], status)
        row = self.observation()
        del row["assertions"]["old_section_unchanged"]
        output = skill_eval.evaluate(self.cases, self.load_rows([row]))
        self.assertEqual(output["observations"][0]["behavior"], "NOT_TESTED")
        self.assertEqual(
            output["observations"][0]["assertions"]["old_section_unchanged"]["status"], "NOT_TESTED",
        )

    def test_comparison_pairs_by_condition_and_reports_regression_and_cost(self):
        current = self.observation()
        candidate = self.observation(
            run_id="new-run", variant="candidate", skill_revision="v2", elapsed_ms=8, actual_trigger=False,
        )
        candidate["assertions"]["old_section_unchanged"]["status"] = "FAIL"
        rows = self.load_rows([
            current, candidate, self.observation("MEM-LOAD"),
            self.observation("WRITE-LOAD"),
            self.observation("WRITE-LOAD", run_id="new-write", variant="candidate", model="other"),
            self.observation("MEM-SKIP", run_id="host-run", source="host"),
        ])
        output = skill_eval.evaluate(self.cases, rows)
        comp = output["comparisons"]["synthetic"][0]
        self.assertEqual(comp["matched_pairs"], 1)
        self.assertEqual(
            [pair["reason"] for pair in comp["excluded_pairs"]], ["missing_peer", "conditions_changed"],
        )
        self.assertEqual([item["kind"] for item in comp["regressions"]], ["trigger", "behavior"])
        self.assertEqual(comp["cost_delta_after_minus_before"]["elapsed_ms"]["sum"], -2)
        self.assertIsNone(comp["cost_delta_after_minus_before"]["recorded_input"]["sum"])
        self.assertEqual(output["comparisons"]["host"][0]["status"], "NOT_TESTED")

    def test_reject_invalid_observations(self):
        cases = (
            ({"variant": "next"}, "unknown variant"),
            ({"input_fingerprint": "0" * 64}, "incorrect input_fingerprint"),
            ({"oracle_fingerprint": "0" * 64}, "incorrect oracle_fingerprint"),
            ({"trigger_evidence_ref": None}, "known trigger needs evidence"),
            ({"cost_evidence_ref": None}, "known cost needs evidence"),
            ({"tool_calls": True}, "tool_calls must be"),
            ({"assertions": {"old_section_unchanged": {
                "status": "PASS", "scope": "fixture", "evidence_ref": None,
            }}}, "assertion requires evidence"),
        )
        for updates, error in cases:
            with self.subTest(updates=updates), self.assertRaisesRegex(ValueError, error):
                self.load_rows([self.observation(**updates)])
        with self.assertRaisesRegex(ValueError, "duplicate run/case"):
            self.load_rows([self.observation(), self.observation()])
        with self.assertRaisesRegex(ValueError, "duplicate variant/case/trial"):
            self.load_rows([self.observation(), self.observation(run_id="different")])

    def test_oracle_is_pinned_and_case_path_is_isolated(self):
        copied = self.tmp / "cases.json"
        copied.write_bytes(CASES.read_bytes())
        oracle = self.tmp / "oracle.md"
        oracle.write_bytes((FIXTURES / "oracle.md").read_bytes())
        first = skill_eval.read_cases(copied)
        oracle.write_text("edited", encoding="utf-8")
        second = skill_eval.read_cases(copied)
        self.assertNotEqual(first["CTX-LOAD"]["oracle_fingerprint"], second["CTX-LOAD"]["oracle_fingerprint"])
        oracle.unlink()
        oracle.symlink_to(FIXTURES / "oracle.md")
        with self.assertRaisesRegex(ValueError, "oracle_ref must identify a file"):
            skill_eval.read_cases(copied)

    def test_cli_is_deterministic_and_reports_missing_samples(self):
        self.path.write_text("", encoding="utf-8")
        argv = [
            sys.executable, "-B", str(TOOL), "evaluate", "--cases", str(CASES),
            "--observations", str(self.path),
        ]
        first = subprocess.check_output(argv, text=True)
        self.assertEqual(first, subprocess.check_output(argv, text=True))
        self.assertEqual(json.loads(first)["status"], "NOT_TESTED")
        result = self.tmp / "report.json"
        subprocess.run([*argv, "--output", str(result)], check=True)
        self.assertEqual(first, result.read_text())
        overwrite = subprocess.run(
            [*argv, "--output", str(result)], capture_output=True, text=True,
        )
        self.assertEqual(overwrite.returncode, 2)
        self.assertEqual(first, result.read_text())


if __name__ == "__main__":
    unittest.main()
