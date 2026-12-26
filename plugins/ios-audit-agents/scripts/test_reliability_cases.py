#!/usr/bin/env python3
"""Tests of reliability-cases.py. Run: python3 scripts/test_reliability_cases.py"""

import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "reliability-cases.py"
spec = importlib.util.spec_from_file_location("reliability_cases", SCRIPT)
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)

STORE = """struct Store {
    // try? in a comment, and "catch {" below in a string
    let note = "catch { try? }"

    func load() async -> [Int] {
        do {
            return try await query()
        } catch {
            return []
        }
    }

    func check() async -> Bool {
        let rows = await (try? fetch()) ?? []
        try? await Task.sleep(for: .seconds(1))
        return !rows.isEmpty
    }
}
"""


def kinds(source):
    return [(case["kind"], case["in"]) for case in ledger.file_cases("A.swift", source)]


def git(root, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(root), *identity, *args], capture_output=True, check=True)


class ListTests(unittest.TestCase):
    def test_comments_strings_and_sleeps_are_not_cases(self):
        self.assertEqual([("catch", "Store.load"), ("discarded error", "Store.check")], kinds(STORE))

    def test_code_after_an_interpolation_is_read(self):
        source = 'func a() { log("x \\(f("}")) {"); try? b() }'
        self.assertEqual([("discarded error", "a")], kinds(source))

    def test_multiline_and_raw_strings(self):
        source = 'func a() {\n let s = """\n try? "x" {\n """\n let r = #"catch { "q" "#\n try? b()\n}'
        self.assertEqual([("discarded error", "a")], kinds(source))

    def test_failure_branches_and_flags(self):
        source = ("func a() {\n switch r {\n case .loaded: ok()\n case .empty, .cancelled: break\n"
                  " case let .failure(e): show(e)\n }\n if hasFailures { return }\n}")
        self.assertEqual(["failure branch", "failure branch", "failure flag"], [kind for kind, _ in kinds(source)])

    def test_stored_property_does_not_name_a_closure(self):
        self.assertEqual([("discarded error", "V.go")], kinds("struct V { func go() {\n var x = 3\n Task { try? b() } } }"))

    def test_log_privacy_is_read_per_interpolation(self):
        def log(message):
            return ledger.file_cases("A.swift", f'func a() {{ do {{ }} catch {{ logger.error("{message}") }} }}')[0]["log"]
        self.assertEqual("yes", log("static"))
        self.assertEqual("yes", log("\\(code, privacy: .public)"))
        self.assertEqual("interpolates without privacy", log("\\(id) \\(code, privacy: .public)"))

    def test_moving_code_keeps_identifier_and_hash(self):
        before = ledger.file_cases("A.swift", STORE)
        after = ledger.file_cases("A.swift", "import Foundation\n\n// moved\n" + STORE)
        self.assertEqual([(c["id"], c["code"]) for c in before], [(c["id"], c["code"]) for c in after])
        self.assertNotEqual(before[0]["line"], after[0]["line"])

    def test_changing_the_function_changes_only_its_hash(self):
        before = ledger.file_cases("A.swift", STORE)
        after = ledger.file_cases("A.swift", STORE.replace("return []", "return [0]"))
        self.assertEqual([c["id"] for c in before], [c["id"] for c in after])
        self.assertEqual([False, True], [b["code"] == a["code"] for b, a in zip(before, after)])


class CheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        git(self.root, "init", "-q")
        (self.root / "App").mkdir()
        (self.root / ledger.AUDITS).mkdir()
        (self.root / "App/Store.swift").write_text(STORE)
        (self.root / "App/View.swift").write_text("struct View {}\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "--no-verify", "-m", "init")
        self.load, self.exists = ledger.list_cases(self.root)
        self.good = [
            {"id": self.load["id"], "in": "Store.load", "user": "misled", "team": "recorded", "finding": "rel-load",
             "reason": "The screen says empty.", "read": ["App/View.swift"]},
            {"id": self.exists["id"], "in": "Store.check", "user": "unaffected", "team": "unneeded", "reason": "Best effort."}]

    def check(self, verdicts, stem="20260101T000000Z__00000001", fresh=False):
        pair = self.root / ledger.AUDITS / f"{stem}.json"
        pair.write_text(json.dumps({"findings": [{"id": "rel-load"}]}))
        file = self.root / "verdicts.jsonl"
        file.write_text("\n".join(json.dumps(verdict) for verdict in verdicts))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = ledger.command_check(pair, file, fresh)
        return status, output.getvalue()

    def assert_fails(self, message, **changes):
        status, output = self.check([{**self.good[0], **changes}, self.good[1]])
        self.assertEqual(1, status)
        self.assertIn(message, output)
        self.assertEqual([], list(self.root.glob("**/*.cases.jsonl")))

    def test_complete_verdicts_write_the_ledger(self):
        status, output = self.check(self.good)
        self.assertEqual(0, status, output)
        self.assertEqual(3, len(ledger.read_jsonl(next(self.root.glob("**/*.cases.jsonl")))))

    def test_a_missing_verdict_fails(self):
        status, output = self.check(self.good[:1])
        self.assertEqual(1, status)
        self.assertIn("no verdict", output)

    def test_a_defect_needs_a_finding(self):
        self.assert_fails("names a defect and no finding", finding=None)

    def test_a_finding_must_be_in_the_pair(self):
        self.assert_fails("is not in the pair", finding="rel-other")

    def test_a_finding_needs_a_defect(self):
        self.assert_fails("describes no defect", user="told")

    def test_a_verdict_on_the_neighbouring_case_fails(self):
        self.assert_fails("the verdict is about 'Store.check'", **{"in": "Store.check"})

    def test_a_reason_is_required(self):
        self.assert_fails("no reason", reason=" ")

    def carried(self):
        cases = ledger.list_cases(self.root)
        ledger.carry(self.root, cases)
        return ["carried" in case for case in cases]

    def test_verdicts_are_carried_until_the_code_or_a_file_read_changes(self):
        self.check(self.good)
        self.assertEqual([True, True], self.carried())
        (self.root / "App/View.swift").write_text("struct View { var shown = true }\n")
        self.assertEqual([False, True], self.carried())
        (self.root / "App/Store.swift").write_text(STORE.replace("!rows.isEmpty", "rows.count > 0"))
        self.assertEqual([False, False], self.carried())

    def test_unsure_is_judged_again(self):
        self.check([self.good[0], {**self.good[1], "user": "unsure"}])
        self.assertEqual([True, False], self.carried())

    def test_only_what_is_not_carried_needs_a_verdict(self):
        self.check(self.good)
        git(self.root, "commit", "-q", "--no-verify", "--allow-empty", "-m", "later")
        self.assertEqual(0, self.check([], stem="20260102T000000Z__00000002")[0])
        first, second = (ledger.read_jsonl(path) for path in sorted(self.root.glob("**/*.cases.jsonl")))
        self.assertNotEqual(first[0]["git_sha"], second[0]["git_sha"])
        self.assertEqual({first[0]["git_sha"]}, {line["judged"] for line in second[1:]})
        self.assertEqual(1, self.check([], stem="20260103T000000Z__00000003", fresh=True)[0])


if __name__ == "__main__":
    unittest.main()
