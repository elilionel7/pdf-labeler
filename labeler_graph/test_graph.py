"""Graph routing, trace redaction and filename parsing. No API calls."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import graph
from ai_reader import snap_to_roster
from evaluate import Gold, parse_gold, spelling_groups, wrong_fields
from graph import CAREFUL, QUICK, build_graph, label_pdf, roster_match
from tracelog import TraceLog

ROSTER = ["Alma Testperson", "Bruno Sample", "Rhoda Brightfield", "Rhoda Brightfeld"]
SETTINGS = {"claude_api_key": "x", "claude_model": "m", "expected_years": "", "expected_months": ""}


def read(name="Alma Testperson", ftype="PCS", dates=("2026-02-23",)):
    return {"file_type": ftype, "full_name": name, "dates": list(dates), "model": "m",
            "input_tokens": 10, "output_tokens": 5}


def second(unsure=0, **kw):
    out = read(**kw)
    out.update(unsure_dates=unsure, written_dates=["2/23/26"] * len(out["dates"]))
    return out


def run(first, verify):
    """Run the graph with fake reads. Either argument may be an exception."""
    def fake(value):
        return {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
    with patch.object(graph, "read_form", **fake(first)), \
            patch.object(graph, "verify_form", **fake(verify)), \
            patch.object(graph, "roster_for_type", return_value=ROSTER), \
            patch.object(graph, "extractor_prompt", return_value="p"):
        return label_pdf(build_graph(), "a.pdf", SETTINGS)


class RoutingTest(unittest.TestCase):
    def test_agreement_is_quick(self):
        state = run(read(), second())
        self.assertEqual((state["route"], state["reasons"]), (QUICK, []))
        self.assertEqual(state["suggested_name"], "Alma Testperson_PCS_2-23-26.pdf")

    def test_verifier_spelling_variant_is_still_agreement(self):
        state = run(read(), second(name="Alma Testpersn"))
        self.assertEqual(state["route"], QUICK)

    def test_each_mismatch_flags(self):
        cases = [
            (second(name="Bruno Sample"), "name_mismatch"),
            (second(ftype="IHR"), "type_mismatch"),
            (second(dates=("2026-02-24",)), "dates_mismatch"),
            (second(unsure=1), "dates_unsure"),
        ]
        for other, reason in cases:
            state = run(read(), other)
            self.assertEqual(state["route"], CAREFUL)
            self.assertIn(reason, state["reasons"])

    def test_off_roster_name_flags(self):
        state = run(read(name="Zed Unknown"), second(name="Zed Unknown"))
        self.assertEqual(state["reasons"], ["not_on_roster"])

    def test_near_duplicate_roster_entries_flag(self):
        state = run(read(name="Rhoda Brightfield"), second(name="Rhoda Brightfield"))
        self.assertIn("ambiguous_roster", state["reasons"])

    def test_extract_failure_flags_and_skips_the_roster(self):
        state = run(RuntimeError("boom"), second())
        self.assertEqual((state["route"], state["reasons"]), (CAREFUL, ["extract_failed"]))
        roster_step = next(s for s in state["steps"] if s["node"] == "roster_checker")
        self.assertTrue(roster_step["summary"]["skipped"])

    def test_verify_failure_flags(self):
        state = run(read(), RuntimeError("boom"))
        self.assertEqual(state["reasons"], ["verify_failed"])

    def test_every_node_leaves_one_step(self):
        state = run(read(), second())
        self.assertEqual(sorted(s["node"] for s in state["steps"]),
                         ["decide", "extractor", "roster_checker", "verifier"])

    def test_verifier_prompt_is_blind(self):
        from readers import VERIFIER_PROMPT
        self.assertNotIn("Alma", VERIFIER_PROMPT)
        self.assertNotIn("prefer the lower", VERIFIER_PROMPT)


class RosterMatchTest(unittest.TestCase):
    def test_agrees_with_the_app(self):
        for name in ("Alma Testperson", "Testperson Alma", "Bruno Sampl", "Zed Unknown", ""):
            final, snapped = snap_to_roster(name, "PCS", ROSTER)
            match = roster_match(name, "PCS", ROSTER)
            self.assertEqual((match["final_name"], match["snapped"]), (final, snapped))


class TraceTest(unittest.TestCase):
    def test_redacted_trace_has_no_names_or_dates(self):
        state = run(read(), second(name="Bruno Sample"))
        state["pdf_path"] = "Alma Testperson_PCS_2-23-26.pdf"
        with tempfile.TemporaryDirectory() as tmp:
            trace = TraceLog(redact=True, directory=Path(tmp))
            trace.write(state, wrong_fields=["name"])
            text = trace.path.read_text()
            self.assertEqual(trace.path.stat().st_mode & 0o777, 0o600)
        for secret in ("Alma", "Testperson", "Bruno", "2026-02-23", "2-23-26"):
            self.assertNotIn(secret, text)
        self.assertEqual(json.loads(text)["wrong_fields"], ["name"])


class ScoringTest(unittest.TestCase):
    def test_another_spelling_in_the_files_counts_as_right(self):
        gold = Gold("Jon Smith", "PCS", [date(2026, 2, 23)])
        groups = spelling_groups([gold, Gold("John Smith", "PCS", [date(2026, 2, 24)]),
                                  Gold("Jon Smith", "TS", [date(2026, 2, 24)])])
        state = {"extraction": read(name="x"), "roster": {"final_name": "John Smith"}}
        state["extraction"]["dates"] = ["2026-02-23"]
        self.assertEqual(wrong_fields(state, gold, groups), ([], True))
        state["roster"]["final_name"] = "Bruno Sample"
        self.assertEqual(wrong_fields(state, gold, groups), (["name"], False))


class ParseGoldTest(unittest.TestCase):
    def check(self, stem, expected):
        gold = parse_gold(stem, today=date(2026, 11, 6))
        self.assertEqual(gold.dates, expected)

    def test_filename_forms(self):
        self.check("A B_PCS_2-23-26", [date(2026, 2, 23)])
        self.check("A B_PCS_2-23,24,26-26",
                   [date(2026, 2, 23), date(2026, 2, 24), date(2026, 2, 26)])
        self.check("A B_PCS_2-23,24_3-1,2-26", [date(2026, 2, 23), date(2026, 2, 24),
                                                date(2026, 3, 1), date(2026, 3, 2)])
        self.check("A B_TS_12-30,31-25_1-1,2-26", [date(2025, 12, 30), date(2025, 12, 31),
                                                   date(2026, 1, 1), date(2026, 1, 2)])
        self.check("A B_IHR_2-23-26 (1)", [date(2026, 2, 23)])

    def test_rejects_unusable_names(self):
        for stem in ("scan0001", "A B_XX_2-23-26", "A B_PCS_2-23", "A B_PCS_13-40-26",
                     "A B_PCS_2-23-36"):
            self.assertIsNone(parse_gold(stem, today=date(2026, 11, 6)), stem)


if __name__ == "__main__":
    unittest.main()
