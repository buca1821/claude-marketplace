"""What each auditor has to answer for: one scanner per case ledger.

A scanner returns the cases of one audited repository, in an order that depends only on the
files. A pattern belongs here when a hit is a place somebody has to judge, not a defect.
"""

import importlib.util
import json
import plistlib
import re
from collections import namedtuple
from pathlib import Path

from swift_source import Source, balanced, bodies, branch_end, digest, interpolations, literals

# Dependencies, generated code, and Swift that does not ship with the app.
OUTSIDE = re.compile(r"(^|/)(Pods|Carthage|\.build|DerivedData)/|^(docs|scripts|tools|\.\w+)/|"
                     r"\.generated\.swift$|(^|/)Package\.swift$")
TESTS = re.compile(r"(^|/)\w*Tests?/")

Ledger = namedtuple("Ledger", "fields scan carries_defects")


def swift(root, paths, tests=False):
    for path in paths:
        if path.endswith(".swift") and not OUTSIDE.search(path) and bool(TESTS.search(path)) == tests:
            yield Source(path, (root / path).read_text(encoding="utf-8"))


def scan_swift(hits, tests=False, **extra):
    """A scanner over Swift sources from a function that finds the hits of one of them."""
    def scan(root, paths):
        cases = []
        for source in swift(root, paths, tests):
            bound = {name: lambda start, end, value=value, source=source: value(source, start, end)
                     for name, value in extra.items()}
            cases += source.cases(hits(source), **bound)
        return cases
    return scan


def entry(kind, path, name, value, text, line=1):
    """A case that is an entry of a file and not a place in the code."""
    return {"id": digest(kind, path, name), "kind": kind, "path": path, "line": line, "end": line,
            "in": name, "text": " ".join(str(text).split())[:160], "code": digest(repr(value))}


def line_with(text, needle):
    at = text.find(needle)
    return text.count("\n", 0, at) + 1 if at >= 0 else 1


# --- Failures: reliability-auditor, and the paths testing-auditor asks a test for -------------------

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


def failure_blocks(source):
    masked, hits = source.masked, []
    for match in TRY.finditer(masked):
        if not SLEEP.match(masked, match.start()):
            end = masked.find("\n", match.start())
            hits.append(("discarded error", match.start(), end if end >= 0 else len(masked)))
    for match in CATCH.finditer(masked):
        hits.append(("catch", match.start(), balanced(masked, match.end() - 1)))
    for match in FAILURE_CASE.finditer(masked):
        before = masked[masked.rfind("\n", 0, match.start()) + 1:match.start()]
        if re.search(r"\b(?:if|guard|while|for|,)\s*$|\b(?:if|guard)\b", before):
            end = masked.find("{", match.end())
            hits.append(("failure branch", match.start(), balanced(masked, end) if end > 0 else match.end()))
        else:
            hits.append(("failure branch", match.start(), branch_end(masked, match.end())))
    return hits


def reliability(source):
    masked, hits = source.masked, failure_blocks(source)
    blocks = [(start, end) for kind, start, end in hits if kind != "discarded error"]
    at = 0
    for line in masked.split("\n"):
        flag = next((m for m in FAILURE_FLAG.finditer(line)), None)
        if flag and DECISION.search(line) and not re.search(r"\b(?:case|func|catch)\b", line):
            hits.append(("failure flag", at + flag.start(), at + len(line)))
        at += len(line) + 1
    for match in LOG.finditer(masked):
        if not any(start <= match.start() < end for start, end in blocks):
            hits.append(("failure log", match.start(), balanced(masked, match.end() - 1)))
    hits += [("print", m.start(), m.end()) for m in PRINT.finditer(masked)]
    hits += [("trap", m.start(), m.end()) for m in TRAP.finditer(masked)]
    return hits


def logging(source, start, end):
    """What the failure-level logs in a block record, as far as the text can tell."""
    calls = list(LOG.finditer(source.masked, start, end))
    if not calls:
        return "none"
    for call in calls:
        # A static message records the event; an interpolation without privacy hides strings.
        closing = balanced(source.masked, source.masked.index("(", call.start()))
        if any("privacy:" not in value for value in interpolations(source.text, call.start(), closing)):
            return "interpolates without privacy"
    return "yes"


# --- concurrency-auditor ----------------------------------------------------------------------------

WRITE = re.compile(r"(?m)(?:^|[;{])\s*(self\??\.)?(\w+)(?:\.\w+|\[[^\]\n]*\])*\s*[-+*/]?=(?!=)")
LOCAL = r"\b(?:let|var|for|case\s+let|case\s+var|if\s+let|guard\s+let)\s+(?:\(\s*)?{}\b|[({{,]\s*{}\s*(?:,|\bin\b)"


def concurrency(source):
    masked = source.masked
    hits = source.calls("task", r"\bTask(?:\.detached)?(?=\s*(?:\(|\{|<))")
    hits += source.calls("view task", r"\.(?:task|refreshable)(?=\s*[({])")
    hits += source.calls("group", r"\bwith(?:Throwing|Discarding|ThrowingDiscarding)?TaskGroup\b")
    hits += source.lines("group", r"\basync\s+let\b")
    hits += source.lines("escape", r"@unchecked\s+Sendable|\bnonisolated\s*\(\s*unsafe\s*\)|@preconcurrency\b|"
                                   r"\bassumeIsolated\b|\bunsafeBitCast\b|@_\w+")
    hits += source.calls("bridge", r"\bwith(?:Checked|Unsafe)(?:Throwing)?Continuation\b|"
                                   r"\bAsync(?:Throwing)?Stream(?=\s*[({<])|\bAsync(?:Throwing)?Stream(?:<[^>]*>)?\.makeStream\b")
    hits += source.lines("blocking", r"\bDispatchSemaphore\b|\bDispatchGroup\b|\bThread\.sleep\b|\busleep\s*\(|"
                                     r"\.(?:lock|wait|withLock)\s*(?=[({])")
    hits += source.lines("hop", r"\bDispatchQueue\b|\bMainActor\.run\b|\bRunLoop\b|\bOperationQueue\b")
    waits = [match.start() for match in re.finditer(r"\bawait\b", masked)]
    regions = sorted(bodies(masked), key=lambda body: body[1] - body[0])
    seen = set()
    for at in waits:
        region = next(((start, end) for start, end in regions if start < at < end), None)
        if region is None or region in seen:
            continue
        seen.add(region)
        for write in WRITE.finditer(masked, at, region[1]):
            if write[1] or not re.search(LOCAL.format(write[2], write[2]), masked[slice(*region)]):
                hits.append(("write after await", at, region[1]))
                break
    for match in re.finditer(r"\bdo\s*\{", masked):
        body = balanced(masked, match.end() - 1)
        handler = re.compile(r"\s*catch\b[^{}]*\{").match(masked, body)
        if handler and re.search(r"\bawait\b", masked[match.end():body]):
            hits.append(("catch of async work", handler.start() + len(handler[0]) - len(handler[0].lstrip()),
                         balanced(masked, handler.end() - 1)))
    return hits


# --- localization-auditor ---------------------------------------------------------------------------

LOCALIZED = re.compile(r"(?:\bString\s*\(\s*localized\s*:|\bLocalizedStringKey\s*\(|\bLocalizedStringResource\s*\(|"
                       r"\bNSLocalizedString\s*\()\s*$")
SWIFTUI_KEY = re.compile(r"\b(?:Text|Button|Label|Toggle|Section|Link|Menu|Picker|TextField|SecureField|Stepper|DatePicker|"
                         r"LabeledContent|DisclosureGroup|GroupBox|NavigationLink|ContentUnavailableView|ProgressView|"
                         r"navigationTitle|navigationSubtitle|alert|confirmationDialog|accessibilityLabel|accessibilityHint|"
                         r"accessibilityValue)\s*\(\s*$")
NOT_SHOWN = re.compile(r"\b(?:\w*[lL]og(?:ger)?\.\w+|print|debugPrint|NSLog|os_log|fatalError|precondition\w*|assert\w*|"
                       r"systemName|systemImage|comment|table|tableName|bundle|format|dateFormat|identifier|named|forKey|"
                       r"accessibilityIdentifier|#Predicate|NSPredicate|URL|Logger|available|message|defaultValue|rawValue|subsystem|category|forHTTPHeaderField)\s*[:(=]\s*(?:string\s*:\s*)?$")
WORDS = re.compile(r"[^\W\d_]{2,}[,.!?:;]* +[^\W\d_]{2,}|^[A-Z][a-z]{2,}[.!?…]?$")
MARKUP = re.compile(r"[<>]|://|=\\?\"|^[\w.-]+/[\w.+-]+$")


def localization_code(source):
    text, masked = source.text, source.masked
    hits = source.calls("runtime text", r"\b(?:Text|Label|Button)(?=\s*\(\s*(?:verbatim\s*:|[a-z_]\w*(?:\.\w+)*\s*[,)]))|"
                                        r"\.(?:navigationTitle|accessibility(?:Label|Hint|Value))(?=\s*\(\s*[a-z_]\w*(?:\.\w+)*\s*\))")
    hits += source.lines("format", r"\bString\s*\(\s*format\s*:|\.dateFormat\b|\b(?:Number|Date|Measurement|DateComponents|"
                                   r"ISO8601Date|RelativeDateTime|List|DateInterval|ByteCount|Length|Mass)Formatter\s*\(|"
                                   r"\.formatted\s*\(|\bLocale\s*\(|\bLocale\.\w+|\.FormatStyle\b")
    hits += source.lines("plural in code", r"\b(?:\w*[cC]ount|total|number)\s*(?:==|>|!=)\s*1\s*\?")
    hits += source.lines("side", r"(?<=[(,\s])\.(?:left|right)\b(?!\s*\()")
    for start, end, contents in literals(text, masked):
        before = masked[max(0, start - 160):start]
        if LOCALIZED.search(before):
            if "\\(" in contents:
                hits.append(("key with a value", start, end))
        elif WORDS.search(re.sub(r"\\\(.*?\)+", "", contents)) and not MARKUP.search(contents) and not SWIFTUI_KEY.search(before) and not NOT_SHOWN.search(before):
            hits.append(("literal text", start, end))
    return hits


def inspector():
    spec = importlib.util.spec_from_file_location("inspect_xcstrings", Path(__file__).with_name("inspect-xcstrings.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def key_pattern(literal):
    """The keys that `String(localized: "literal \\(value)")` can look up, whatever the type of the value."""
    parts, at = [], 0
    while (start := literal.find("\\(", at)) >= 0:
        depth, end = 1, start + 2
        while depth and end < len(literal):
            depth += {"(": 1, ")": -1}.get(literal[end], 0)
            end += 1
        parts.append(re.escape(literal[at:start]))
        at = end
    return "%(?:@|l?l?[du]|l?f)".join([*parts, re.escape(literal[at:])])


def localization(root, paths):
    tool, catalogs = inspector(), {}
    for path in paths:
        if path.endswith(".xcstrings") and not TESTS.search(path):
            catalogs[path] = (root / path).read_text(encoding="utf-8")
    known = [key for text in catalogs.values() for key in json.loads(text)["strings"]]

    def missing_key(source, hit):
        contents = source.text[hit[1] + 1:hit[2] - 1]
        return hit[0] != "key with a value" or not any(re.fullmatch(key_pattern(contents), key) for key in known)

    cases = []
    for source in swift(root, paths):
        cases += source.cases([hit for hit in localization_code(source) if missing_key(source, hit)])
    for path, text in catalogs.items():
        catalog = json.loads(text)
        _, _, strings, report = tool.inspect(catalog)
        flagged = {}
        for title, lines in report.items():
            for line in lines:
                key = next(k for k in strings if line.startswith(repr(k)) and line[len(repr(k)):][:2] in ("", ": ", " ["))
                flagged.setdefault(key, []).append(title + line[len(repr(key)):])
        for key, value in sorted(strings.items()):
            source = value.get("localizations", {}).get(catalog["sourceLanguage"], {"stringUnit": {"value": key}})
            if key in flagged or tool.read_localization(source)[0]:
                cases.append(entry("catalog text", path, key, value, "; ".join(flagged.get(key, ["has a value inside"])),
                                   line_with(text, json.dumps(key, ensure_ascii=False) + " :")))
    keys = {}
    for path in paths:
        if re.search(r"\.lproj/InfoPlist\.strings$", path):
            for key, value in re.findall(r'^\s*"?(\w+)"?\s*=\s*"((?:[^"\\]|\\.)*)"', (root / path).read_text(encoding="utf-8"), re.M):
                keys.setdefault(key, {})[path] = value
    for key, values in sorted(keys.items()):
        cases.append(entry("system text", min(values), key, values, f"{len(values)} languages"))
    return cases


# --- security-privacy-auditor -----------------------------------------------------------------------

REQUIRED_REASON = {
    "UserDefaults": r"\bUserDefaults\b|@AppStorage\b",
    "file timestamps": r"\b(?:creationDate|modificationDate|contentModificationDate|fileModificationDate|getattrlist|fstat|lstat)\b",
    "boot time": r"\bsystemUptime\b|\bmach_absolute_time\b",
    "disk space": r"\bvolume(?:Available|Total)Capacity\w*|\bsystemFreeSize\b|\bsystemSize\b|\bstatv?fs\b",
    "active keyboards": r"\bactiveInputModes\b",
}
SECRET_NAME = re.compile(r"(?:api_?key|secret|token|password|passwd|client_?id|credential|private_?key)\w*\s*(?::\s*\w+\??\s*)?[=:]\s*$", re.I)
SECRET_VALUE = re.compile(r"^(?:sk_live|pk_live|AIza|gh[pousr]_|xox[baprs]-|AKIA|eyJ|-----BEGIN)|"
                          r"^(?=\S*\d)(?=\S*[A-Za-z])[A-Za-z0-9+/_=-]{24,}$")
PLAIN_NAME = re.compile(r"^[A-Za-z]*(?:[._-][A-Za-z]+)*$")


def security_code(source):
    hits = source.lines("storage", r"@AppStorage\b|\.(?:set|setValue)\s*(?=\([^)\n]*,\s*forKey\s*:)|\bSecItem(?:Add|Update)\b|"
                                   r"\bkSecAttrAccessible\w*|\.write\s*(?=\(\s*to\s*:)|\bcreateFile\s*\(|\bisExcludedFromBackup\b|"
                                   r"\bNSKeyedArchiver\b|\.(?:complete)?[fF]ileProtection\w*|\bUserDefaults\s*\(\s*suiteName\b")
    hits += source.lines("network", r"\bURLRequest\s*\(|\bURLSession\s*\(|\bURLSessionConfiguration\b|"
                                    r"\.(?:data|upload|download|bytes)\s*\(\s*(?:for|from)\s*:|\bdidReceive\s+challenge\b|\bWKWebView\b")
    hits += source.calls("log", r"\b\w*[lL]og(?:ger)?\s*\.\s*(?:trace|debug|info|notice|log|warning|error|critical|fault)(?=\s*\()|"
                                r"\bos_log(?=\s*\()|(?<![.\w])(?:print|debugPrint|NSLog)(?=\s*\()")
    hits = [hit for hit in hits if hit[0] != "log" or interpolations(source.text, hit[1], hit[2])
            or re.search(r"\(\s*[a-z]", source.masked[hit[1]:hit[2]])]
    hits += source.calls("telemetry", r"\b\w*(?:[aA]nalytics|[tT]elemetry|[tT]racker)\w*\??\s*\.\s*(?:send|track|signal|record|"
                                      r"log\w*|capture|initialize|identify|set\w*)(?=\s*\()")
    hits += source.lines("crypto", r"\bInsecure\.\w+|\bCC_\w+|\bCCCrypt\b|\b(?:AES|ChaChaPoly|HMAC|HKDF|P256|Curve25519|SHA\d+)\b|"
                                   r"\bSecRandomCopyBytes\b")
    hits += source.lines("entrance", r"\.onOpenURL\b|\bopen\s+url\s*:\s*URL\b|\bASWebAuthenticationSession\s*\(|\.onContinueUserActivity\b|"
                                     r"\bUIPasteboard\b|\bLAContext\b")
    for start, end, contents in literals(source.text, source.masked):
        before = source.masked[max(0, start - 80):start].rsplit("\n", 1)[-1]
        if contents.startswith("http"):
            hits.append(("address", start, end))
        elif (SECRET_NAME.search(before) and "\\(" not in contents and not PLAIN_NAME.match(contents)) or SECRET_VALUE.search(contents):
            hits.append(("possible secret", start, end))
    return hits


def flat(value, prefix=""):
    if isinstance(value, dict) and value:
        for key, child in value.items():
            yield from flat(child, f"{prefix}.{key}" if prefix else key)
    else:
        yield prefix, value


def security(root, paths):
    cases = scan_swift(security_code)(root, paths)
    for case in cases:
        if case["kind"] == "possible secret":
            case["text"] = "(value withheld)"
    for family, pattern in REQUIRED_REASON.items():
        files = [source.path for source in swift(root, paths) if re.search(pattern, source.masked)]
        if files:
            cases.append(entry("required reason", files[0], family, files, f"used in {len(files)} files, first in {files[0]}"))
    for path in paths:
        if OUTSIDE.search(path) or TESTS.search(path) or ".xcodeproj/" in path:
            continue
        if path.endswith((".xcprivacy", ".entitlements")) or re.search(r"(^|/)[\w-]*Info\.plist$", path):
            content = (root / path).read_bytes()
            for key, value in flat(plistlib.loads(content)):
                if not path.endswith(".plist") or re.search(r"^NS|^UIBackgroundModes|^CFBundleURLTypes|^LSApplicationQueries", key):
                    where = line_with(content.decode("utf-8", "replace"), f"<key>{key.split('.')[-1]}</key>")
                    cases.append(entry("configuration", path, key, value, f"{key} = {value}", where))
    return cases


# --- ux-accessibility-auditor: dimension 3.13, and the presentations of 3.12 ------------------------

def accessibility(source):
    if not re.search(r"\bimport\s+(?:SwiftUI|UIKit)\b", source.masked):
        return []
    hits = source.calls("control", r"\b(?:\w*Button|Toggle|Picker|Slider|Stepper|Menu|NavigationLink|Link|ShareLink|TextField|"
                                   r"SecureField|DatePicker|Map)(?=\s*[({])")
    hits = [hit for hit in hits if not re.search(r"\b(?:struct|class|enum|func|extension)\s+$", source.masked[:hit[1]][-20:])]
    hits += source.calls("gesture", r"\.(?:onTapGesture|onLongPressGesture|gesture|simultaneousGesture|highPriorityGesture|"
                                    r"swipeActions|contextMenu|onDrag|draggable)(?=\s*[({])")
    hits += source.calls("image", r"\bImage(?=\s*\()")
    hits += source.lines("fixed size", r"\.system\s*\(\s*size\s*:|\.lineLimit\s*\(\s*\d|\.minimumScaleFactor\b|\.dynamicTypeSize\s*\(|"
                                       r"\.frame\s*\([^)\n]*\b(?:width|height)\s*:\s*\d")
    hits += source.lines("motion", r"\bwithAnimation\b|\.animation\s*\(|\.transition\s*\(|\brepeatForever\b|\bTimelineView\b|"
                                   r"\.symbolEffect\s*\(")
    hits += source.calls("presentation", r"\.(?:sheet|fullScreenCover|popover|alert|confirmationDialog|inspector)(?=\s*\()")
    return hits


# --- testing-auditor --------------------------------------------------------------------------------

ASSERTS = re.compile(r"#expect|#require|\bXCT(?:Assert|Fail|Unwrap|Expect|Skip)\w*|\bconfirmation\b|\bIssue\.record\b|"
                     r"\b\w*(?:[aA]ssert|[vV]erify|[eE]xpect|[cC]heck|[wW]aitFor|[mM]easure)\w*\s*[({]")


def testing_code(source):
    """The functions of the app that handle a failure. Views are left to UI tests and to reading."""
    if re.search(r":\s*(?:some\s+)?(?:View|ViewModifier|Scene|App)\b", source.masked):
        return []
    blocks, hits = failure_blocks(source) + [("trap", m.start(), m.end()) for m in re.finditer(r"\bthrow\b", source.masked)], []
    for start, end, _, function in source.scopes:
        outer = any(a < start and end <= b for a, b, _, other in source.scopes if other)
        if function and not outer and any(start <= at < end for _, at, _ in blocks):
            hits.append(("failure path", start, end))
    return hits


def testing_suite(source):
    masked, hits = source.masked, []
    for start, end, name, function in source.scopes:
        header = masked[max(masked.rfind(char, 0, start) for char in "{};") + 1:masked.find("{", start)]
        if function and re.search(r"@Test\b|^(?!.*\bprivate\b).*\bfunc\s+test\w*\s*\(\s*\)(?!.*->)", header, re.S) and not ASSERTS.search(masked[start:end]):
            hits.append(("test without assertion", start, end))
    hits += source.lines("wait", r"(?<![.\w])(?:sleep|usleep)\s*\(|\bThread\.sleep\b|\bTask\.sleep\b|\bTask\.yield\b")
    hits += source.lines("disabled test", r"\.disabled\s*\(|\bXCTSkip\w*|\bwithKnownIssue\b|\bXCTExpectFailure\b|\.enabled\s*\(\s*if\b")
    hits += source.lines("shared state", r"\bUserDefaults\.standard\b|\bURLSession\.shared\b|\bNotificationCenter\.default\b|"
                                         r"\b(?:TimeZone|Locale|Calendar)\.(?:current|autoupdatingCurrent)\b")
    return hits


def testing(root, paths):
    return scan_swift(testing_code)(root, paths) + scan_swift(testing_suite, tests=True)(root, paths)


# Each field: the values without a defect, the values that are one. "unsure" is always allowed.
VERDICT = {"verdict": (("sound", "harmless"), ("defect",))}
LEDGERS = {
    "reliability-auditor": Ledger({"user": (("told", "unaffected"), ("misled",)),
                                   "team": (("recorded", "unneeded"), ("redacted", "unrecorded"))},
                                  scan_swift(reliability, log=logging), True),
    "concurrency-auditor": Ledger(VERDICT, scan_swift(concurrency), True),
    "localization-auditor": Ledger(VERDICT, localization, True),
    "security-privacy-auditor": Ledger(VERDICT, security, True),
    "ux-accessibility-auditor": Ledger(VERDICT, scan_swift(accessibility), True),
    # A test that is written later changes no line of the function that lacked it.
    "testing-auditor": Ledger(VERDICT, testing, False),
}
