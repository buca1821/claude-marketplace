#!/usr/bin/env python3
"""List candidates for localization findings in string catalogs (.xcstrings).

Usage: inspect-xcstrings.py CATALOG [CATALOG ...]

Every line is a candidate, not a finding: the auditor confirms it in the code.
The script only reads. It exits 0 when it could read every catalog, 2 otherwise.
"""

import json
import re
import sys
from collections import defaultdict

# No space flag: "50% de" is text, not a placeholder.
PLACEHOLDER = re.compile(
    r"%(?:(?P<percent>%)|(?P<arg>arg)|(?:(?P<pos>\d+)\$)?(?:#@(?P<sub>\w+)@|"
    r"[-+0#]*\d*(?:\.\d+)?(?P<spec>(?:hh|h|ll|l|q|z|t|j|L)?[@diouxXeEfFgGaAcCsSpP])))"
)
KINDS = {**dict.fromkeys("diouxX", "integer"), **dict.fromkeys("eEfFgGaA", "decimal"), "@": "text"}
# CLDR cardinal categories, only for languages that need more than "one" and "other", or fewer.
PLURAL_FORMS = {
    **dict.fromkeys(["ja", "ko", "zh", "th", "vi", "id", "ms"], {"other"}),
    **dict.fromkeys(["pl", "ru", "uk"], {"one", "few", "many", "other"}),
    **dict.fromkeys(["cs", "sk", "ro", "hr", "sr", "bs", "lt"], {"one", "few", "other"}),
    "sl": {"one", "two", "few", "other"},
    "he": {"one", "two", "other"},
    "lv": {"zero", "one", "other"},
    "ar": {"zero", "one", "two", "few", "many", "other"},
}


def kind(spec):
    return KINDS.get(spec[-1], spec[-1])


def leaves(node):
    """Yield (plural category or None, stringUnit) for every text under a localization node."""
    if "stringUnit" in node:
        yield None, node["stringUnit"]
    for variation, cases in node.get("variations", {}).items():
        for case, child in cases.items():
            for category, unit in leaves(child):
                yield (case if variation == "plural" else category), unit


def placeholders(text, argument=None):
    """Return {(position, kind)}. `argument` is what %arg stands for inside a substitution."""
    found, implicit = set(), 0
    for match in PLACEHOLDER.finditer(text):
        if match["percent"] or match["sub"]:
            continue
        if match["arg"]:
            if argument:
                found.add(argument)
            continue
        if match["pos"]:
            position = int(match["pos"])
        else:
            implicit += 1
            position = implicit
        found.add((position, kind(match["spec"])))
    return found


def read_localization(node):
    """Return (placeholders used by any variant, [plural category sets], states)."""
    used, plurals, states = set(), [], set()
    parts = [(node, None)]
    for index, substitution in enumerate(node.get("substitutions", {}).values(), start=1):
        argument = (substitution.get("argNum", index), kind(substitution.get("formatSpecifier", "@")))
        parts.append((substitution, argument))
        used.add(argument)
    for part, argument in parts:
        categories = set()
        for category, unit in leaves(part):
            used |= placeholders(unit.get("value", ""), argument)
            states.add(unit.get("state"))
            if category:
                categories.add(category)
        if categories:
            plurals.append(categories)
    return used, plurals, states


def show(items):
    return ", ".join(f"%{position} {name}" for position, name in sorted(items)) or "none"


def inspect(catalog):
    source = catalog["sourceLanguage"]
    strings = {key: entry for key, entry in catalog["strings"].items() if entry.get("shouldTranslate", True)}
    languages = sorted({language for entry in strings.values() for language in entry.get("localizations", {})} | {source})
    report = defaultdict(list)
    for key, entry in sorted(strings.items()):
        if entry.get("extractionState") == "stale":
            report["No longer found in the code (extractionState stale)"].append(repr(key))
        localizations = entry.get("localizations", {})
        # Without a source localization, Xcode shows the key itself.
        reference, source_plurals, _ = read_localization(
            localizations.get(source, {"stringUnit": {"state": "translated", "value": key}}))
        missing = [language for language in languages if language not in localizations and language != source]
        if missing and key.strip():
            report["Missing languages"].append(f"{key!r}: {', '.join(missing)}")
        has_plural = bool(source_plurals)
        for language, node in sorted(localizations.items()):
            used, plurals, states = read_localization(node)
            has_plural = has_plural or bool(plurals)
            if used != reference:
                report["Placeholders that differ from the source language"].append(
                    f"{key!r} [{language}]: {show(used)}; {source} has {show(reference)}")
            for state in sorted(states - {"translated", None}):
                report["Texts whose state is not 'translated'"].append(f"{key!r} [{language}]: {state}")
            needed = PLURAL_FORMS.get(re.split(r"[-_]", language)[0], {"one", "other"})
            for categories in plurals:
                if needed - categories:
                    report["Plural forms a language needs and lacks"].append(
                        f"{key!r} [{language}]: {', '.join(sorted(needed - categories))}")
            if source_plurals and not plurals:
                report["Languages without the plural the source has"].append(f"{key!r} [{language}]")
        if not has_plural and any(name == "integer" for _, name in reference):
            report["Whole numbers without a plural in any language"].append(repr(key))
    return source, languages, strings, report


def main(paths):
    if not paths:
        print(__doc__, file=sys.stderr)
        return 2
    status = 0
    for path in paths:
        try:
            with open(path, encoding="utf-8") as file:
                source, languages, strings, report = inspect(json.load(file))
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
            print(f"ERROR: cannot read {path}: {type(error).__name__}: {error}", file=sys.stderr)
            status = 2
            continue
        print(f"## {path}\n{len(strings)} translatable keys; source {source}; "
              f"{len(languages)} languages: {', '.join(languages)}")
        for title, lines in report.items():
            print(f"\n### {title}: {len(lines)}")
            print("\n".join(f"- {line}" for line in lines))
        if not report:
            print("\nNo candidates.")
        print()
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
