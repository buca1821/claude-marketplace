#!/usr/bin/env python3
"""The case ledger of an auditor: list every place it has to judge, and require a verdict
for each one.

  audit-cases.py list AUDITOR REPO [--fresh]
      Print one JSON object per case. A case whose code did not change since the newest
      ledger of AUDITOR in REPO/.claude-marketplace-audits/ carries its verdict in "carried".
      --fresh ignores that ledger.

  audit-cases.py check PAIR.json VERDICTS.jsonl [--fresh]
      Check that every case of the auditor that wrote the pair has a verdict and that
      verdicts and findings agree, then write the ledger PAIR.cases.jsonl. Exits 1 and
      writes nothing when something is missing.

A verdict is one JSON object per line:
  {"id": "1f2e3d4c", "in": "Store.load", "verdict": "defect", "finding": "conc-…",
   "reason": "one sentence", "read": ["App/Other.swift"]}
reliability-auditor gives "user" and "team" instead of "verdict".

"in" repeats the value of the case: without it, verdicts written in bulk end up on a
neighbouring case and nothing shows it.

The same commit always gives the same list. The verdicts are a judgement and can differ.
What each auditor lists is in case_scanners.py.
"""

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

from case_scanners import LEDGERS
from swift_source import digest

AUDITS = ".claude-marketplace-audits"
VERSION = 2


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


def list_cases(root, auditor):
    paths = [path for path in sorted(git(root, "ls-files", "-z").split("\0")) if path and (root / path).is_file()]
    cases = LEDGERS[auditor].scan(root, paths)
    repeated = [identifier for identifier, count in Counter(case["id"] for case in cases).items() if count > 1]
    if repeated:
        raise ValueError(f"repeated case ids: {', '.join(sorted(repeated))}")
    return cases


def file_hash(root, path):
    target = root / path
    return digest(target.read_text(encoding="utf-8", errors="replace")) if target.is_file() else None


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def is_defect(auditor, verdict):
    return any(verdict.get(field) in defects for field, (_, defects) in LEDGERS[auditor].fields.items())


def is_unsure(auditor, verdict):
    return any(verdict.get(field) == "unsure" for field in LEDGERS[auditor].fields)


def carry(root, auditor, cases, skip=None):
    """Attach the verdict of the newest ledger of this auditor to each case whose code did not change."""
    for path in sorted((root / AUDITS).glob("*.cases.jsonl"), reverse=True):
        header, *old = read_jsonl(path)
        if path != skip and header.get("version") == VERSION and header.get("agent") == auditor:
            break
    else:
        return None
    old = {case["id"]: case for case in old}
    for case in cases:
        before = old.get(case["id"])
        if (before and before["code"] == case["code"] and not is_unsure(auditor, before)
                and (LEDGERS[auditor].carries_defects or not is_defect(auditor, before))
                and all(file_hash(root, other) == value for other, value in before["read"].items())):
            case["carried"] = {key: before[key] for key in
                               ("in", *LEDGERS[auditor].fields, "finding", "reason", "read", "judged")}
    return path.name


def problems(auditor, case, verdict, findings):
    where = f"{case['id']} ({case['path']}:{case['line']}, {case['kind']})"
    if verdict is None:
        return [f"{where}: no verdict"]
    found = []
    if verdict.get("in") != case["in"]:
        found.append(f"{where}: the verdict is about {verdict.get('in')!r}, and the case is in {case['in']!r}")
    for field, (fine, defects) in LEDGERS[auditor].fields.items():
        allowed = (*fine, *defects, "unsure")
        if verdict.get(field) not in allowed:
            found.append(f"{where}: {field} is {verdict.get(field)!r}, not one of {', '.join(allowed)}")
    if not str(verdict.get("reason") or "").strip():
        found.append(f"{where}: no reason")
    defect, finding = is_defect(auditor, verdict), verdict.get("finding")
    if defect and not finding:
        found.append(f"{where}: the verdict names a defect and no finding")
    if finding and not defect:
        found.append(f"{where}: it names finding {finding}, and its verdict describes no defect")
    if finding and finding not in findings:
        found.append(f"{where}: finding {finding} is not in the pair")
    return found


def command_list(auditor, root, fresh):
    cases = list_cases(root, auditor)
    ledger = None if fresh else carry(root, auditor, cases)
    for case in cases:
        print(json.dumps({key: value for key, value in case.items() if key != "code"}, ensure_ascii=False))
    carried = sum("carried" in case for case in cases)
    kinds = ", ".join(f"{count} {kind}" for kind, count in Counter(case["kind"] for case in cases).most_common())
    print(f"{len(cases)} cases, {len(cases) - carried} to judge"
          + (f", {carried} carried from {ledger}" if ledger else "") + f" ({kinds})", file=sys.stderr)
    return 0


def command_check(pair, verdicts, fresh):
    root = Path(git(pair.parent, "rev-parse", "--show-toplevel").strip())
    ledger = pair.with_suffix(".cases.jsonl")
    content = json.loads(pair.read_text(encoding="utf-8"))
    auditor = content["scope"]["agents_used"][0]
    if auditor not in LEDGERS:
        print(f"FAIL: {auditor} has no case ledger")
        return 1
    findings = {finding["id"] for finding in content["findings"]}
    cases = list_cases(root, auditor)
    if not fresh:
        carry(root, auditor, cases, skip=ledger)
    sha = git(root, "rev-parse", "--short=8", "HEAD").strip()
    given, found = {}, []
    for verdict in read_jsonl(verdicts):
        if verdict.get("id") in given:
            found.append(f"{verdict['id']}: two verdicts")
        given[verdict.get("id")] = verdict
    found += [f"{identifier}: not a case of this commit" for identifier in given.keys() - {c["id"] for c in cases}]
    lines = []
    for case in cases:
        carried = case.pop("carried", None)
        verdict = given.get(case["id"]) or carried
        found += problems(auditor, case, verdict, findings)
        if verdict:
            read = {path: file_hash(root, path) for path in verdict.get("read") or [] if path != case["path"]}
            found += [f"{case['id']}: it read {path}, which does not exist" for path, value in read.items() if not value]
            case.pop("text")
            lines.append({**case, **{field: verdict.get(field) for field in LEDGERS[auditor].fields},
                          "finding": verdict.get("finding"), "reason": verdict.get("reason"), "read": read,
                          "judged": sha if case["id"] in given else verdict["judged"]})
    if found:
        print("\n".join(sorted(found)))
        print(f"FAIL: {len(found)} problems in {len(cases)} cases")
        return 1
    header = {"version": VERSION, "agent": auditor, "git_sha": sha, "cases": len(cases)}
    ledger.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in [header, *lines]), encoding="utf-8")
    unsure = sum(is_unsure(auditor, line) for line in lines)
    print(f"OK: {len(cases)} cases, {sum(bool(line['finding']) for line in lines)} in findings, {unsure} unsure: {ledger.name}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    lister = commands.add_parser("list")
    lister.add_argument("auditor", choices=sorted(LEDGERS))
    lister.add_argument("repo", type=Path)
    checker = commands.add_parser("check")
    checker.add_argument("pair", type=Path)
    checker.add_argument("verdicts", type=Path)
    for command in (lister, checker):
        command.add_argument("--fresh", action="store_true")
    arguments = parser.parse_args()
    if arguments.command == "list":
        return command_list(arguments.auditor, arguments.repo.resolve(), arguments.fresh)
    return command_check(arguments.pair.resolve(), arguments.verdicts, arguments.fresh)


if __name__ == "__main__":
    sys.exit(main())
