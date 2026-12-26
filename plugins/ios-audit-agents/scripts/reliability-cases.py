#!/usr/bin/env python3
"""The case ledger of reliability-auditor: list every place that handles a failure, and
require a verdict for each one.

  reliability-cases.py list REPO [--fresh]
      Print one JSON object per case. A case whose code did not change since the newest
      ledger in REPO/.claude-marketplace-audits/ carries its verdict in "carried".
      --fresh ignores that ledger.

  reliability-cases.py check PAIR.json VERDICTS.jsonl [--fresh]
      Check that every case has a verdict and that verdicts and findings agree, then write
      the ledger PAIR.cases.jsonl. Exits 1 and writes nothing when something is missing.

A verdict is one JSON object per line:
  {"id": "1f2e3d4c", "in": "Store.load", "user": "misled", "team": "recorded", "finding": "rel-…",
   "reason": "one sentence", "read": ["App/Other.swift"]}

"in" repeats the value of the case: without it, verdicts written in bulk end up on a
neighbouring case and nothing shows it.

The same commit always gives the same list. The verdicts are a judgement and can differ.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

AUDITS = ".claude-marketplace-audits"
VERSION = 1
USER = ("told", "unaffected", "misled", "unsure")
TEAM = ("recorded", "unneeded", "redacted", "unrecorded", "unsure")
DEFECTS = {"user": {"misled"}, "team": {"redacted", "unrecorded"}}

# Test targets, dependencies, generated code, and Swift that does not ship with the app.
EXCLUDED = re.compile(r"(^|/)(\w*Tests?|Pods|Carthage|\.build|DerivedData)/|^(docs|scripts|tools|\.\w+)/|"
                      r"\.generated\.swift$|(^|/)Package\.swift$")
FAILURE_WORDS = (r"fail|error|empty|cancel|denied|unavailable|lock|revoke|reject|missing|partial|"
                 r"interrupt|timedOut|timeout|expired|invalid|notFound|offline|incomplete")
TRY = re.compile(r"\btry\?")
SLEEP = re.compile(r"\btry\?\s*await\s+Task\.sleep\b")
CATCH = re.compile(r"\bcatch\b[^{}]*\{")
FAILURE_CASE = re.compile(rf"\bcase\s+(?:let\s+|var\s+)?[^:={{}}\n]*\.\w*(?:{FAILURE_WORDS})\w*", re.IGNORECASE)
FAILURE_FLAG = re.compile(r"\b(?:has|is|did|show)?\w*(?:fail(?:ed|ures?)?|incomplete|partial)\w*\b", re.IGNORECASE)
DECISION = re.compile(r"\b(?:if|guard|while)\b|\?\s")
LOG = re.compile(r"\b\w*[lL]og(?:ger)?\s*\.\s*(?:error|fault|critical|warning)\s*\(|\bos_log\s*\(")
PRINT = re.compile(r"(?<![.\w])(?:print|debugPrint|NSLog)\s*\(")
TRAP = re.compile(r"\b(?:fatalError|preconditionFailure)\s*\(|\btry!|\bas!")
DECLARATION = re.compile(
    r"\b(?:(func)\s+([^\s(<]+)|(init|deinit|subscript)\b|(var)\s+(\w+)|"
    r"(class|struct|enum|actor|extension|protocol)\s+([\w.]+))")


def mask(text):
    """Blank out comments and string contents, keeping every offset and line break."""
    out = list(text)

    def blank(start, end):
        for k in range(start, min(end, len(out))):
            if out[k] != "\n":
                out[k] = " "

    def string(i, hashes):
        """Blank a literal whose opening quote is at i; return the offset after it."""
        quote = '"""' if text.startswith('"""', i) else '"'
        closing, escape = quote + "#" * hashes, "\\" + "#" * hashes
        i += len(quote)
        while i < len(text):
            if text.startswith(closing, i):
                return i + len(closing)
            if text.startswith(escape + "(", i):
                blank(i, i + len(escape) + 1)
                i = code(i + len(escape) + 1, inside=True)
                blank(i - 1, i)
            elif text.startswith(escape, i):
                blank(i, i + len(escape) + 1)
                i += len(escape) + 1
            elif quote == '"' and text[i] == "\n":
                return i
            else:
                blank(i, i + 1)
                i += 1
        return i

    def code(i, inside=False):
        depth = 0
        while i < len(text):
            if text.startswith("//", i):
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                blank(i, end)
                i = end
            elif text.startswith("/*", i):
                level, end = 1, i + 2
                while level and end < len(text):
                    if text.startswith("/*", end):
                        level, end = level + 1, end + 2
                    elif text.startswith("*/", end):
                        level, end = level - 1, end + 2
                    else:
                        end += 1
                blank(i, end)
                i = end
            elif match := re.compile(r'(#*)"').match(text, i):
                i = string(i + len(match[1]), len(match[1]))
            else:
                if inside and text[i] == "(":
                    depth += 1
                elif inside and text[i] == ")":
                    if depth == 0:
                        return i + 1
                    depth -= 1
                i += 1
        return i

    code(0)
    return "".join(out)


def scopes(masked):
    """Return [(start, end, name, is_function)] for every type and function body."""
    found, stack, since = [], [], 0
    for match in re.finditer(r"[{};]", masked):
        char, at = match[0], match.start()
        if char == "{":
            name, function, start = None, False, at
            for declaration in DECLARATION.finditer(masked, since, at):
                rest = masked[declaration.end():at]
                if declaration[4] and re.search(r"(?<![=!<>])=(?!=)", rest):
                    continue  # a stored property followed by a statement with a closure
                name = next(g for g in (declaration[2], declaration[3], declaration[5], declaration[7]) if g)
                function, start = not declaration[6], declaration.start()
            stack.append((name, function, start))
        elif char == "}" and stack:
            name, function, start = stack.pop()
            if name:
                found.append((start, match.end(), name, function))
        since = match.end()
    return found


def enclosing(found, at):
    around = sorted(scope for scope in found if scope[0] <= at < scope[1])
    path = ".".join(scope[2] for scope in around) or "(top level)"
    functions = [scope for scope in around if scope[3]]
    return path, (functions[0] if functions else None)


def balanced(masked, opening):
    """Offset after the bracket that closes the one at `opening`."""
    pairs = {"{": "}", "(": ")"}
    depth, close = 0, pairs[masked[opening]]
    for at in range(opening, len(masked)):
        if masked[at] == masked[opening]:
            depth += 1
        elif masked[at] == close:
            depth -= 1
            if depth == 0:
                return at + 1
    return len(masked)


def branch_end(masked, start):
    """Offset where the branch of a switch ends: the next case, default or closing brace."""
    depth = 0
    for match in re.compile(r"[{}]|\bcase\b|\bdefault\s*:").finditer(masked, start):
        if match[0] == "{":
            depth += 1
        elif match[0] == "}":
            if depth == 0:
                return match.start()
            depth -= 1
        elif depth == 0:
            return match.start()
    return len(masked)


def interpolations(text, start, end):
    """The source of each string interpolation between two offsets."""
    values = []
    for match in re.compile(r"\\#*\(").finditer(text, start, end):
        depth, at = 1, match.end()
        while depth and at < end:
            depth += {"(": 1, ")": -1}.get(text[at], 0)
            at += 1
        values.append(text[match.end():at - 1])
    return values


def logging(text, masked, start, end):
    """What the failure-level logs in a block record, as far as the text can tell."""
    calls = list(LOG.finditer(masked, start, end))
    if not calls:
        return "none"
    for call in calls:
        # A static message records the event; an interpolation without privacy hides strings.
        closing = balanced(masked, masked.index("(", call.start()))
        if any("privacy:" not in value for value in interpolations(text, call.start(), closing)):
            return "interpolates without privacy"
    return "yes"


def file_cases(path, text):
    masked = mask(text)
    found = scopes(masked)
    line_of = lambda at: masked.count("\n", 0, at) + 1  # noqa: E731
    raw = []
    for match in TRY.finditer(masked):
        if not SLEEP.match(masked, match.start()):
            raw.append(("discarded error", match.start(), masked.find("\n", match.start())))
    for match in CATCH.finditer(masked):
        raw.append(("catch", match.start(), balanced(masked, match.end() - 1)))
    for match in FAILURE_CASE.finditer(masked):
        before = masked[masked.rfind("\n", 0, match.start()) + 1:match.start()]
        if re.search(r"\b(?:if|guard|while|for|,)\s*$|\b(?:if|guard)\b", before):
            end = masked.find("{", match.end())
            raw.append(("failure branch", match.start(), balanced(masked, end) if end > 0 else match.end()))
        else:
            raw.append(("failure branch", match.start(), branch_end(masked, match.end())))
    blocks = [(start, end) for kind, start, end in raw if kind != "discarded error"]
    at = 0
    for line in masked.split("\n"):
        flag = next((m for m in FAILURE_FLAG.finditer(line)), None)
        if flag and DECISION.search(line) and not re.search(r"\b(?:case|func|catch)\b", line):
            raw.append(("failure flag", at + flag.start(), at + len(line)))
        at += len(line) + 1
    for match in LOG.finditer(masked):
        if not any(start <= match.start() < end for start, end in blocks):
            raw.append(("failure log", match.start(), balanced(masked, match.end() - 1)))
    raw += [("print", m.start(), m.end()) for m in PRINT.finditer(masked)]
    raw += [("trap", m.start(), m.end()) for m in TRAP.finditer(masked)]
    counts, cases = {}, []
    for kind, start, end in sorted(set(raw), key=lambda item: (item[1], item[0])):
        end = len(text) if end < 0 else end
        where, function = enclosing(found, start)
        ordinal = counts[kind, where] = counts.get((kind, where), 0) + 1
        code = masked[function[0]:function[1]] if function else masked[start:end]
        span = function[:2] if function else (start, end)
        cases.append({
            "id": digest(kind, path, where, ordinal), "kind": kind, "path": path, "line": line_of(start),
            "end": line_of(max(start, end - 1)), "in": where, "log": logging(text, masked, start, end),
            "text": " ".join(text[text.rfind("\n", 0, start) + 1:end].split())[:160],
            "code": digest(" ".join(code.split()), *interpolations(text, *span)),
        })
    return cases


def digest(*parts):
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()[:8]


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


def list_cases(root):
    cases = []
    for path in sorted(git(root, "ls-files", "-z", "--", "*.swift").split("\0")):
        if path and not EXCLUDED.search(path) and (root / path).is_file():
            cases += file_cases(path, (root / path).read_text(encoding="utf-8"))
    repeated = {case["id"] for case in cases if sum(other["id"] == case["id"] for other in cases) > 1}
    if repeated:
        raise ValueError(f"repeated case ids: {', '.join(sorted(repeated))}")
    return cases


def file_hash(root, path):
    target = root / path
    return digest(target.read_text(encoding="utf-8", errors="replace")) if target.is_file() else None


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def carry(root, cases, skip=None):
    """Attach the verdict of the newest ledger to each case whose code did not change."""
    ledgers = sorted(p for p in (root / AUDITS).glob("*.cases.jsonl") if p != skip)
    if not ledgers:
        return None
    header, *old = read_jsonl(ledgers[-1])
    if header.get("version") != VERSION:
        return None
    old = {case["id"]: case for case in old}
    for case in cases:
        before = old.get(case["id"])
        if (before and before["code"] == case["code"] and "unsure" not in (before["user"], before["team"])
                and all(file_hash(root, path) == value for path, value in before["read"].items())):
            case["carried"] = {key: before[key] for key in ("in", "user", "team", "finding", "reason", "read", "judged")}
    return ledgers[-1].name


def problems(case, verdict, findings):
    where = f"{case['id']} ({case['path']}:{case['line']}, {case['kind']})"
    if verdict is None:
        return [f"{where}: no verdict"]
    found = []
    if verdict.get("in") != case["in"]:
        found.append(f"{where}: the verdict is about {verdict.get('in')!r}, and the case is in {case['in']!r}")
    for field, allowed in (("user", USER), ("team", TEAM)):
        if verdict.get(field) not in allowed:
            found.append(f"{where}: {field} is {verdict.get(field)!r}, not one of {', '.join(allowed)}")
    if not str(verdict.get("reason") or "").strip():
        found.append(f"{where}: no reason")
    defect = any(verdict.get(field) in values for field, values in DEFECTS.items())
    finding = verdict.get("finding")
    if defect and not finding:
        found.append(f"{where}: the verdict names a defect and no finding")
    if finding and not defect:
        found.append(f"{where}: it names finding {finding}, and its verdict describes no defect")
    if finding and finding not in findings:
        found.append(f"{where}: finding {finding} is not in the pair")
    return found


def command_list(root, fresh):
    cases = list_cases(root)
    ledger = None if fresh else carry(root, cases)
    for case in cases:
        print(json.dumps({key: value for key, value in case.items() if key != "code"}, ensure_ascii=False))
    carried = sum("carried" in case for case in cases)
    print(f"{len(cases)} cases, {len(cases) - carried} to judge"
          + (f", {carried} carried from {ledger}" if ledger else ""), file=sys.stderr)
    return 0


def command_check(pair, verdicts, fresh):
    root = Path(git(pair.parent, "rev-parse", "--show-toplevel").strip())
    ledger = pair.with_suffix(".cases.jsonl")
    findings = {finding["id"] for finding in json.loads(pair.read_text(encoding="utf-8"))["findings"]}
    cases = list_cases(root)
    if not fresh:
        carry(root, cases, skip=ledger)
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
        found += problems(case, verdict, findings)
        if verdict:
            read = {path: file_hash(root, path) for path in verdict.get("read") or [] if path != case["path"]}
            found += [f"{case['id']}: it read {path}, which does not exist" for path, value in read.items() if not value]
            case.pop("text")
            lines.append({**case, "user": verdict.get("user"), "team": verdict.get("team"),
                          "finding": verdict.get("finding"), "reason": verdict.get("reason"), "read": read,
                          "judged": sha if case["id"] in given else verdict["judged"]})
    if found:
        print("\n".join(sorted(found)))
        print(f"FAIL: {len(found)} problems in {len(cases)} cases")
        return 1
    header = {"version": VERSION, "git_sha": sha, "cases": len(cases)}
    ledger.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in [header, *lines]), encoding="utf-8")
    unsure = sum("unsure" in (line["user"], line["team"]) for line in lines)
    print(f"OK: {len(cases)} cases, {sum(bool(line['finding']) for line in lines)} in findings, {unsure} unsure: {ledger.name}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    lister = commands.add_parser("list")
    lister.add_argument("repo", type=Path)
    checker = commands.add_parser("check")
    checker.add_argument("pair", type=Path)
    checker.add_argument("verdicts", type=Path)
    for command in (lister, checker):
        command.add_argument("--fresh", action="store_true")
    arguments = parser.parse_args()
    if arguments.command == "list":
        return command_list(arguments.repo.resolve(), arguments.fresh)
    return command_check(arguments.pair.resolve(), arguments.verdicts, arguments.fresh)


if __name__ == "__main__":
    sys.exit(main())
