"""Unit tests for the snap-to-roster fuzzy matcher in ai_reader.py."""
import unittest

from ai_reader import snap_to_roster

CLIENTS = [
    "Marla Prentiss",
    "Ollie Branton",
    "Fabrizo Kendell",
    "Rhoda Eastermoor",
    "Rhoda Brightfield",
    "Garrick Tolliver",
]

EMPLOYEES = [
    "Fenwick Marisol",
    "Dorinda McTavish",
]


class SnapToRosterTests(unittest.TestCase):
    def test_exact_match_passes_through(self):
        self.assertEqual(
            snap_to_roster("Marla Prentiss", "PCS", CLIENTS),
            ("Marla Prentiss", True),
        )

    def test_close_misspelling_snaps_to_roster(self):
        self.assertEqual(
            snap_to_roster("Marla Prentis", "PCS", CLIENTS),
            ("Marla Prentiss", True),
        )
        self.assertEqual(
            snap_to_roster("Olie Branton", "IHR", CLIENTS),
            ("Ollie Branton", True),
        )
        self.assertEqual(
            snap_to_roster("Fabrizio Kendell", "E&D", CLIENTS),
            ("Fabrizo Kendell", True),
        )

    def test_case_is_normalised_to_roster_spelling(self):
        self.assertEqual(
            snap_to_roster("ollie branton", "Trans", CLIENTS),
            ("Ollie Branton", True),
        )

    def test_similar_first_names_pick_right_person(self):
        self.assertEqual(
            snap_to_roster("Rhoda Estermoor", "PCS", CLIENTS),
            ("Rhoda Eastermoor", True),
        )
        self.assertEqual(
            snap_to_roster("Rhoda Brightfeild", "PCS", CLIENTS),
            ("Rhoda Brightfield", True),
        )

    def test_reversed_word_order_still_matches(self):
        self.assertEqual(
            snap_to_roster("Marisol Fenwick", "TS", EMPLOYEES),
            ("Fenwick Marisol", True),
        )

    def test_unrelated_name_is_left_alone(self):
        name, matched = snap_to_roster("Quincy Adams", "PCS", CLIENTS)
        self.assertEqual(name, "Quincy Adams")
        self.assertFalse(matched)

    def test_empty_name_and_empty_roster(self):
        self.assertEqual(snap_to_roster("", "PCS", CLIENTS), ("", False))
        self.assertEqual(
            snap_to_roster("Marla Prentiss", "", CLIENTS),
            ("Marla Prentiss", True),
        )
        self.assertEqual(
            snap_to_roster("Marla Prentis", "???", []),
            ("Marla Prentis", False),
        )


if __name__ == "__main__":
    unittest.main()
