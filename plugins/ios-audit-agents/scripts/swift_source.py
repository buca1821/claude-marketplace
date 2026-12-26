"""Read Swift source without a compiler: blank out text that is not code, find scopes and calls."""

import hashlib
import re

DECLARATION = re.compile(
    r"\b(?:(func)\s+([^\s(<]+)|(init|deinit|subscript)\b|(var)\s+(\w+)|"
    r"(class|struct|enum|actor|extension|protocol)\s+([\w.]+))")


def mask(text, strings=True):
    """Blank out comments, and string contents unless told not to, keeping every offset and line break."""
    out = list(text)

    def blank(start, end):
        for k in range(start, min(end, len(out))):
            if out[k] != "\n":
                out[k] = " "

    def blank_text(start, end):
        if strings:
            blank(start, end)

    def string(i, hashes):
        """Blank a literal whose opening quote is at i; return the offset after it."""
        quote = '"""' if text.startswith('"""', i) else '"'
        closing, escape = quote + "#" * hashes, "\\" + "#" * hashes
        i += len(quote)
        while i < len(text):
            if text.startswith(closing, i):
                return i + len(closing)
            if text.startswith(escape + "(", i):
                blank_text(i, i + len(escape) + 1)
                i = code(i + len(escape) + 1, inside=True)
                blank_text(i - 1, i)
            elif text.startswith(escape, i):
                blank_text(i, i + len(escape) + 1)
                i += len(escape) + 1
            elif quote == '"' and text[i] == "\n":
                return i
            else:
                blank_text(i, i + 1)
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


CONTROL = re.compile(r"(?<![#.\w])(?:if|else|for|while|do|guard|switch|catch|repeat|defer)\b[^{}]*$")


def bodies(masked):
    """Return [(start, end)] of every closure and function body; the braces of an `if` are not one."""
    found, stack, since = [], [], 0
    for match in re.finditer(r"[{};]", masked):
        if match[0] == "{":
            stack.append(None if CONTROL.search(masked[since:match.start()]) else match.start())
        elif match[0] == "}" and stack and (start := stack.pop()) is not None:
            found.append((start, match.end()))
        since = match.end()
    return found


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


def digest(*parts):
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()[:8]


def call_end(masked, at):
    """Offset after a call whose name ends at `at`: its arguments and its trailing closures."""
    gap = re.compile(r"\s*(?:\w+\s*:\s*)?(?=\{)|\s*(?=\()")
    first = True
    while match := gap.match(masked, at):
        if masked[match.end()] == "(" and not first:
            break
        at, first = balanced(masked, match.end()), False
    return at


def previews(masked):
    """Spans of the code that exists only for the canvas of Xcode."""
    starts = re.finditer(r"#Preview\b|\bstruct\s+\w+\s*:\s*PreviewProvider\b", masked)
    return [(match.start(), call_end(masked, match.end())) for match in starts]


def literals(text, masked):
    """Return [(start, end, contents)] of each one-line string literal, without its interpolations."""
    found = []
    for match in re.finditer(r'(?<!")"(?!")', masked):
        start = match.start()
        if found and start < found[-1][1]:
            continue
        end = masked.find('"', start + 1)
        if 0 < end and "\n" not in masked[start:end]:
            found.append((start, end + 1, text[start + 1:end]))
    return found


class Source:
    """One Swift file, ready to be searched."""

    def __init__(self, path, text):
        self.path, self.text, self.masked = path, text, mask(text)
        self.without_comments = mask(text, strings=False)
        self.scopes, self.previews = scopes(self.masked), previews(self.masked)

    def calls(self, kind, pattern, flags=0):
        """One hit per match of `pattern`, up to the end of the call when it opens one."""
        return [(kind, match.start(), call_end(self.masked, match.end()))
                for match in re.finditer(pattern, self.masked, flags)]

    def lines(self, kind, pattern, flags=0):
        """One hit per line where `pattern` matches, from the match to the end of the line."""
        hits = {}
        for match in re.finditer(pattern, self.masked, flags):
            end = self.masked.find("\n", match.start())
            hits.setdefault(end, (kind, match.start(), end if end >= 0 else len(self.masked)))
        return list(hits.values())

    def cases(self, hits, **extra):
        """Turn (kind, start, end) hits into cases. `extra` holds functions of (start, end)."""
        counts, cases = {}, []
        for kind, start, end in sorted(set(hits), key=lambda hit: (hit[1], hit[0])):
            if any(first <= start < last for first, last in self.previews):
                continue
            where, function = enclosing(self.scopes, start)
            ordinal = counts[kind, where] = counts.get((kind, where), 0) + 1
            span = function[:2] if function else (start, end)
            line = lambda at: self.text.count("\n", 0, at) + 1  # noqa: E731
            cases.append({
                "id": digest(kind, self.path, where, ordinal), "kind": kind, "path": self.path, "line": line(start),
                "end": line(max(start, end - 1)), "in": where, **{name: value(start, end) for name, value in extra.items()},
                "text": " ".join(self.text[self.text.rfind("\n", 0, start) + 1:end].split())[:160],
                "code": digest(" ".join(self.without_comments[slice(*span)].split())),
            })
        return cases
