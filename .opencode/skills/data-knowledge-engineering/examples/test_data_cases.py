#!/usr/bin/env python3
"""Synthetic reference exercise, NOT production Library identity/ordering logic.

The key goal is demonstrating why missing coverage / ambiguous ordering / formal
link must not be silently converted into a single 'latest' attribute.
"""
from dataclasses import dataclass
from typing import Optional
import unittest


@dataclass(frozen=True)
class Occurrence:
    scope: tuple
    path: str
    order: Optional[int]
    evidence: str
    valid: bool = True


def last_two(occurrences, scope):
    """Only computes if all valid candidate orders are trusted and unambiguous.

    Multiple distinct paths at the same order are ambiguous (not overwritten).
    Deduping identical scan observations does not create a new business event.
    """
    selected = {(o.scope, o.path, o.order): o for o in occurrences
                if o.scope == scope and o.valid}
    records = list(selected.values())
    if not records:
        return "ABSENT", ()
    if any(o.order is None for o in records):
        return "UNKNOWN_ORDER", ()
    grouped = {}
    for o in records:
        grouped.setdefault(o.order, set()).add(o.path)
    if any(len(paths) > 1 for paths in grouped.values()):
        return "AMBIGUOUS_ORDER", ()
    order_keys = sorted(grouped, reverse=True)
    return "OK", tuple(next(iter(grouped[k])) for k in order_keys[:2])


def formal_uses(formal_snapshot):
    """Formal NL is an independent observation, not a property of RAW order."""
    return formal_snapshot.get("target") if formal_snapshot else None


LEF = ("alpha", "lef")
LIB = ("alpha", "lib", "tt")
OBS = [
    Occurrence(LEF, "R1/alpha.lef", 1, "m:R1:12"),
    Occurrence(LIB, "R1/alpha_tt.lib", 1, "m:R1:13"),
    Occurrence(LIB, "R2/alpha_tt.lib", 2, "m:R2:5"),
    Occurrence(LEF, "R4/alpha.lef", 4, "m:R4:8"),
]


class TestSyntheticDataCases(unittest.TestCase):
    def test_latest_previous_are_per_view(self):
        self.assertEqual(last_two(OBS, LEF), ("OK", ("R4/alpha.lef", "R1/alpha.lef")))

    def test_lib_has_independent_history(self):
        self.assertEqual(last_two(OBS, LIB), ("OK", ("R2/alpha_tt.lib", "R1/alpha_tt.lib")))

    def test_unrelated_view_does_not_change_lef(self):
        modified = OBS + [Occurrence(("other", "lib"), "R99/other.lib", 99, "m:99")]
        self.assertEqual(last_two(modified, LEF), last_two(OBS, LEF))

    def test_repeat_observation_does_not_create_new_occurrence(self):
        self.assertEqual(last_two(OBS + [OBS[0]], LEF), last_two(OBS, LEF))

    def test_unknown_order_not_guessed(self):
        records = OBS + [Occurrence(LEF, "R?/alpha.lef", None, "m:unknown")]
        self.assertEqual(last_two(records, LEF)[0], "UNKNOWN_ORDER")

    def test_same_order_distinct_files_ambiguous(self):
        records = OBS + [Occurrence(LEF, "R4/alpha_alt.lef", 4, "m:R4:9")]
        self.assertEqual(last_two(records, LEF)[0], "AMBIGUOUS_ORDER")

    def test_invalid_candidate_is_excluded(self):
        records = OBS + [Occurrence(LEF, "R5/invalid.lef", 5, "m:R5:1", valid=False)]
        self.assertEqual(last_two(records, LEF)[1][0], "R4/alpha.lef")

    def test_formal_reference_is_independent(self):
        form = {"snapshot": "formal_scan_010", "target": "R1/alpha.lef"}
        self.assertEqual(formal_uses(form), "R1/alpha.lef")
        self.assertNotEqual(formal_uses(form), last_two(OBS, LEF)[1][0])

    def test_no_observation_does_not_prove_deletion(self):
        self.assertEqual(last_two(OBS, ("alpha", "verilog"))[0], "ABSENT")
        # A missing observation has no deletion semantics; handled by coverage metadata.

    def test_single_candidate(self):
        self.assertEqual(last_two(OBS[:1], LEF), ("OK", ("R1/alpha.lef",)))


if __name__ == "__main__":
    unittest.main()
