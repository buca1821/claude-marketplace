#!/usr/bin/env python3
"""Tests of validate-audit.py. Run: python3 scripts/test_validate_audit.py"""

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "validate-audit.py"
spec = importlib.util.spec_from_file_location("validate_audit", SCRIPT)
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)

STEM = "20260427T134205Z__9f3c1a72"
AGENT = "code-health-auditor"


def git(root, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    result = subprocess.run(["git", "-C", str(root), *identity, *args],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


class ValidateAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        git(self.root, "init", "-q")
        (self.root / "App").mkdir()
        (self.root / "App/Home.swift").write_text("one\ntwo\nthree\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "--no-verify", "-m", "init")
        self.sha = git(self.root, "rev-parse", "--short", "HEAD")
        self.header = ""

    def finding(self, **changes):
        finding = {
            "id": "code-health-home", "dimension": "3.16", "severity": "P3", "title": "Home is long",
            "evidence": {"files": [{"path": "App/Home.swift", "lines": [2, "1-3"]}], "metrics": [], "logs": []},
            "ai_typical": False, "remediation": "Split it.", "references": ["iso:25010"],
        }
        finding.update(changes)
        return finding

    def run_validator(self, finding, sha=None, root=None):
        ai = 1 if finding.get("ai_typical") else 0
        record = {
            "schema_version": "1.0", "audit_id": "9f3c1a72", "timestamp": "2026-04-27T13:42:05Z",
            "model_version": "0.1", "plugin_version": "1.7.0",
            "project": {"name": "App", "git_sha": sha or self.sha},
            "scope": {"dimensions_audited": ["3.16"], "agents_used": [AGENT]},
            "findings": [finding],
            "metrics": {"total_findings": 1, "by_severity": {"P0": 0, "P1": 0, "P2": 0, "P3": 1},
                        "by_dimension": {"3.16": 1}, "ai_typical_count": ai, "ai_typical_ratio": float(ai),
                        "duration_seconds": 1},
            "notes": {"dimensions_in_scope_with_zero_findings": [],
                      "dimensions_out_of_plugin_scope": ["3.1", "3.10"]},
        }
        directory = (root or self.root) / ".claude-marketplace-audits"
        directory.mkdir(exist_ok=True)
        path = directory / f"{STEM}.json"
        path.write_text(json.dumps(record))
        path.with_suffix(".md").write_text(
            "# Audit report\n9f3c1a72\n" + self.header + "\n## Executive summary\n## Findings by dimension\n"
            "code-health-home\n## Suggested remediation tasks\n## Methodology notes\n")
        return validator.validate(path, validator.load_catalog(), AGENT)

    def test_reliability_needs_its_case_ledger(self):
        self.run_validator(self.finding())
        path = self.root / ".claude-marketplace-audits" / f"{STEM}.json"
        ledger = path.with_suffix(".cases.jsonl")
        path.write_text(path.read_text().replace(AGENT, "reliability-auditor"))

        def ledger_errors():
            return [e for e in validator.validate(path, validator.load_catalog())[0] if "ledger" in e]

        self.assertEqual(len(ledger_errors()), 1)
        ledger.write_text('{"version": 1}\n{"id": "a", "finding": "code-health-home"}\n')
        self.assertEqual(ledger_errors(), [])
        ledger.write_text('{"version": 2, "agent": "testing-auditor"}\n')
        self.assertEqual(len(ledger_errors()), 1)
        ledger.write_text('{"version": 1}\n{"id": "a", "finding": "rel-gone"}\n')
        self.assertIn("rel-gone", ledger_errors()[0])

    def files(self, path, lines=()):
        return self.finding(evidence={"files": [{"path": path, "lines": list(lines)}]})

    def assert_one_error(self, result, text):
        errors, _ = result
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(text, errors[0])

    def test_real_evidence_passes(self):
        self.assertEqual(self.run_validator(self.finding()), ([], []))

    def test_directory_is_valid_evidence(self):
        self.assertEqual(self.run_validator(self.files("App/"))[0], [])

    def test_missing_path_fails(self):
        self.assert_one_error(self.run_validator(self.files("App/Gone.swift")), "does not exist")

    def test_line_out_of_range_fails(self):
        for line in (4, "2-4", 0, "3-1"):
            with self.subTest(line=line):
                self.assert_one_error(self.run_validator(self.files("App/Home.swift", [line])), "is outside")

    def test_path_outside_the_repository_fails(self):
        for path in ("/etc/hosts", "../secret.txt"):
            with self.subTest(path=path):
                self.assert_one_error(self.run_validator(self.files(path)), "not relative")

    def test_unknown_commit_fails(self):
        for sha in ("zzzzzzz", "deadbeefdeadbeef", "HEAD"):
            with self.subTest(sha=sha):
                self.assert_one_error(self.run_validator(self.finding(), sha=sha), "is not a commit")

    def test_finding_without_evidence_fails(self):
        finding = self.finding()
        del finding["evidence"]
        self.assert_one_error(self.run_validator(finding), "evidence is missing")
        empty = self.finding(evidence={"files": [], "metrics": [], "logs": []})
        self.assert_one_error(self.run_validator(empty), "evidence is empty")

    def test_log_alone_is_enough_evidence(self):
        finding = self.finding(evidence={"files": [], "metrics": [], "logs": ["docs/HOTFIX.md does not exist"]})
        self.assertEqual(self.run_validator(finding)[0], [])

    def test_working_tree_counts_only_with_the_uncommitted_note(self):
        (self.root / "App/New.swift").write_text("one\n")
        self.assert_one_error(self.run_validator(self.files("App/New.swift", [1])), "does not exist")
        self.header = f"- Project commit: {self.sha} plus uncommitted changes in 1 files"
        self.assertEqual(self.run_validator(self.files("App/New.swift", [1]))[0], [])

    def test_uncommitted_project_uses_the_working_tree(self):
        (self.root / "App/New.swift").write_text("one\n")
        self.assertEqual(self.run_validator(self.files("App/New.swift", [1]), sha="uncommitted")[0], [])

    def test_outside_git_warns(self):
        with tempfile.TemporaryDirectory() as directory:
            errors, warnings = self.run_validator(self.finding(), root=Path(directory))
        self.assertEqual(errors, [])
        self.assertIn("not inside a git repository", warnings[0])

    def test_ai_typical_without_id_is_a_warning(self):
        errors, warnings = self.run_validator(self.finding(ai_typical=True))
        self.assertEqual(errors, [])
        self.assertIn("without ai_risk_id", warnings[0])


if __name__ == "__main__":
    unittest.main()
