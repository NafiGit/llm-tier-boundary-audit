import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SAMPLE = str(HERE / "sample_map.json")


def run(*args, map_path=SAMPLE):
    return subprocess.run(
        [sys.executable, str(HERE / "audit.py"), "--map", map_path, *args],
        capture_output=True,
        text=True,
    )


class AuditTest(unittest.TestCase):
    def run_map(self, content, *args):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "map.json"
            text = content if isinstance(content, str) else json.dumps(content)
            path.write_text(text, encoding="utf-8")
            return run(*args, map_path=str(path))

    def results(self, proc):
        return json.loads(proc.stdout)["results"]

    def test_exact_drop(self):
        proc = run(
            "--model", "gpt-5.5", "--tier", "priority", "--threshold", "272000",
            "--output-tokens", "1000", "--json",
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        result = self.results(proc)[0]
        self.assertEqual(result["at_threshold"]["total_usd"], "3.47500")
        self.assertEqual(result["above_threshold"]["total_usd"], "2.76501")
        self.assertEqual(result["delta_usd"], "-0.70999")
        self.assertTrue(result["cost_drop"])

    def test_human_report(self):
        proc = run("--model", "gpt-5.5")
        self.assertEqual(proc.returncode, 2)
        for text in (
            "3.47500", "2.76501", "-0.70999", "COST DROP",
            "12.5 USD/M", "75 USD/M", "10 USD/M", "45 USD/M",
            "input_cost_per_token_above_272k_tokens_priority",
        ):
            self.assertIn(text, proc.stdout)

    def test_clean(self):
        proc = run("--model", "demo-clean-model", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = self.results(proc)[0]
        self.assertFalse(result["finding"])
        self.assertEqual(result["missing_combined_keys"], [])

    def test_missing_keys_detected(self):
        result = self.results(run("--model", "gpt-5.5", "--json"))[0]
        self.assertEqual(
            result["missing_combined_keys"],
            [
                "input_cost_per_token_above_272k_tokens_priority",
                "output_cost_per_token_above_272k_tokens_priority",
            ],
        )

    def test_missing_key_without_drop_is_finding(self):
        entry = {
            "input_cost_per_token": 1e-6,
            "output_cost_per_token": 1e-6,
            "input_cost_per_token_priority": 2e-6,
            "input_cost_per_token_above_272k_tokens": 3e-6,
        }
        proc = self.run_map({"m": entry}, "--model", "m", "--json")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(self.results(proc)[0]["cost_drop"])

    def test_drop_with_all_keys_present_is_finding(self):
        sample = json.loads(Path(SAMPLE).read_text())
        entry = sample["demo-clean-model"]
        entry["input_cost_per_token_above_272k_tokens_priority"] = 1e-6
        proc = self.run_map({"m": entry}, "--model", "m", "--json")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        result = self.results(proc)[0]
        self.assertTrue(result["cost_drop"])
        self.assertEqual(result["missing_combined_keys"], [])

    def test_multiple_thresholds(self):
        entry = {
            "input_cost_per_token": 1e-6,
            "output_cost_per_token": 1e-6,
            "input_cost_per_token_above_128k_tokens": 2e-6,
            "input_cost_per_token_above_272k_tokens": 3e-6,
        }
        proc = self.run_map(
            {"m": entry}, "--model", "m", "--tier", "standard", "--json"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.results(proc)
        self.assertEqual([r["threshold"] for r in rows], [128000, 272000])
        self.assertEqual(
            rows[1]["at_threshold"]["rates"]["input"]["usd_per_million"], "2"
        )

    def test_scan_all_and_json_shape(self):
        proc = run("--scan-all", "--json")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(set(payload), {"exit_code", "results", "skipped", "errors"})
        self.assertEqual(payload["exit_code"], 2)
        self.assertEqual(
            [r["model"] for r in payload["results"]],
            ["demo-clean-model", "gpt-5.5"],
        )
        self.assertEqual(
            set(payload["results"][0]),
            {
                "model", "tier", "threshold", "output_tokens", "at_threshold",
                "above_threshold", "delta_usd", "cost_drop",
                "missing_combined_keys", "finding",
            },
        )
        self.assertEqual(
            set(payload["results"][0]["at_threshold"]),
            {"input_tokens", "rates", "total_usd"},
        )

    def test_scan_all_bad_entry_exits_1_and_keeps_findings(self):
        cost_map = json.loads(Path(SAMPLE).read_text())
        cost_map["bad"] = {
            "input_cost_per_token_priority": "free",
            "input_cost_per_token_above_272k_tokens": 1e-6,
        }
        cost_map["no-tier"] = {"input_cost_per_token_above_272k_tokens": 1e-6}
        proc = self.run_map(cost_map, "--scan-all", "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["errors"][0]["model"], "bad")
        self.assertEqual(len(payload["results"]), 2)
        self.assertEqual(
            payload["skipped"], [{"model": "no-tier", "reason": "no priority rates"}]
        )

    def test_errors_exit_1(self):
        cases = {
            "unknown model": run("--model", "nope"),
            "unknown threshold": run("--model", "gpt-5.5", "--threshold", "5"),
            "missing file": run("--scan-all", map_path="/no/such/file.json"),
            "bad json": self.run_map("{", "--scan-all"),
            "nan": self.run_map('{"m": {"x": NaN}}', "--scan-all"),
            "nothing to audit": self.run_map({}, "--scan-all"),
            "no target": run(),
            "bad tier": run("--scan-all", "--tier", "gold"),
            "negative tokens": run("--scan-all", "--output-tokens", "-1"),
            "threshold with scan": run("--scan-all", "--threshold", "272000"),
        }
        for name, proc in cases.items():
            with self.subTest(name):
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
