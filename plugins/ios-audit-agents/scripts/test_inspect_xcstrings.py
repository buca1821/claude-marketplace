#!/usr/bin/env python3
"""Tests of inspect-xcstrings.py. Run: python3 scripts/test_inspect_xcstrings.py"""

import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "inspect-xcstrings.py"
spec = importlib.util.spec_from_file_location("inspect_xcstrings", SCRIPT)
inspector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inspector)

DIFFERENT = "Placeholders that differ from the source language"
FORMS = "Plural forms a language needs and lacks"
NO_PLURAL = "Whole numbers without a plural in any language"


def unit(value, state="translated"):
    return {"stringUnit": {"state": state, "value": value}}


def plural(**forms):
    return {"variations": {"plural": {form: unit(value) for form, value in forms.items()}}}


class InspectTests(unittest.TestCase):
    def report(self, key="k", **localizations):
        catalog = {"sourceLanguage": "en", "strings": {key: {"localizations": localizations}}}
        return inspector.inspect(catalog)[3]

    def test_equal_placeholders_give_no_candidates(self):
        self.assertEqual({}, self.report(en=unit("%1$@ of %2$@"), es=unit("%2$@ y %1$@")))

    def test_missing_placeholder(self):
        self.assertIn(DIFFERENT, self.report(en=unit("Hi %@"), es=unit("Hola")))

    def test_swapped_types_without_positions(self):
        self.assertIn(DIFFERENT, self.report(en=unit("%@ %.1f"), es=unit("%.1f %@")))

    def test_percent_sign_is_text(self):
        self.assertEqual({}, self.report(en=unit("50%% of it"), es=unit("50% de eso")))

    def test_plural_may_leave_the_number_out_of_one_form(self):
        self.assertEqual({}, self.report(en=plural(one="A file", other="%lld files"),
                                         es=plural(one="%lld archivo", other="%lld archivos")))

    def test_polish_needs_more_forms(self):
        report = self.report(en=plural(one="%lld a", other="%lld b"), pl=plural(one="%lld a", other="%lld b"))
        self.assertEqual(["'k' [pl]: few, many"], report[FORMS])

    def test_japanese_needs_only_other(self):
        self.assertEqual({}, self.report(en=plural(one="%lld a", other="%lld b"), ja=plural(other="%lld c")))

    def test_substitution_stands_for_its_argument(self):
        def total(one, other):
            return {**unit("%#@total@"), "substitutions": {
                "total": {"argNum": 2, "formatSpecifier": "lld", **plural(one=one, other=other)}}}
        good = total("Export %1$lld of %arg file", "Export %1$lld of %arg files")
        bad = total("Exporta %arg archivo", "Exporta %arg archivos")
        self.assertEqual({}, self.report(en=good, es=good))
        self.assertIn(DIFFERENT, self.report(en=good, es=bad))

    def test_number_without_plural(self):
        self.assertIn(NO_PLURAL, self.report(en=unit("%lld files")))

    def test_key_is_the_source_text_when_there_is_no_source_localization(self):
        self.assertIn(DIFFERENT, self.report(key="Hi %@", es=unit("Hola")))

    def test_missing_language(self):
        catalog = {"sourceLanguage": "en", "strings": {
            "a": {"localizations": {"en": unit("A"), "es": unit("A")}},
            "b": {"localizations": {"en": unit("B")}},
            "c": {"shouldTranslate": False}}}
        self.assertEqual({"Missing languages": ["'b': es"]}, inspector.inspect(catalog)[3])


if __name__ == "__main__":
    unittest.main()
