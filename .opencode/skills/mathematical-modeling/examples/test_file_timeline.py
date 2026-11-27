#!/usr/bin/env python3
"""Synthetic event-timeline model and tests; NOT a real RAW/IP Release parser.

Assumptions:
- accepted updates have stable event IDs, logical scopes and an authoritative
  comparable order within a scope;
- duplicate records with the same ID are the *same* event and can be ignored;
- observational copies are not accepted updates;
- invalid/withdrawn updates have been identified by independent domain rules.
If those assumptions fail, return an error rather than inventing order.
Python standard library only; compatible with Python 3.8+.
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple
import random
import unittest

Scope = Tuple[str, str, str]  # IP, View, optional corner (use empty string if N/A)


class AmbiguousOrder(ValueError):
    """Cannot establish a unique latest update from provided evidence."""


class ConflictingEvidence(ValueError):
    """The same event identity is associated with different facts."""


@dataclass(frozen=True)
class Event:
    event_id: str
    scope: Scope
    order: Optional[int]
    artifact: str
    valid: bool = True
    accepted_update: bool = True


def last_two(events: Iterable[Event], scope: Scope) -> Tuple[Optional[str], Optional[str]]:
    """Return latest/next artifact for *trusted valid update events* of a scope.

    This is intentionally only an illustrative algorithm. If reliable order is
    absent or contradictory, it raises instead of making a lexical/mtime guess.
    """
    selected: Dict[str, Event] = {}
    for event in events:
        if event.scope != scope or not event.accepted_update:
            continue
        prior = selected.get(event.event_id)
        if prior is not None and prior != event:
            raise ConflictingEvidence("conflicting event_id: " + event.event_id)
        selected[event.event_id] = event

    candidates = [e for e in selected.values() if e.valid]
    if any(e.order is None for e in candidates):
        raise AmbiguousOrder("event order is unknown")
    orders = [e.order for e in candidates]
    if len(orders) != len(set(orders)):
        raise AmbiguousOrder("multiple distinct updates share the same order")
    candidates.sort(key=lambda e: e.order, reverse=True)
    return (
        candidates[0].artifact if len(candidates) >= 1 else None,
        candidates[1].artifact if len(candidates) >= 2 else None,
    )


def e(event_id: str, view: str, order: Optional[int], artifact: str,
      ip: str = "ipA", corner: str = "", **kwargs) -> Event:
    return Event(event_id, (ip, view, corner), order, artifact, **kwargs)


class FileTimelineTests(unittest.TestCase):
    def setUp(self):
        self.lef = ("ipA", "lef", "")
        self.lib = ("ipA", "liberty", "tt")

    def test_empty_and_single(self):
        self.assertEqual(last_two([], self.lef), (None, None))
        self.assertEqual(last_two([e("a", "lef", 1, "a.lef")], self.lef),
                         ("a.lef", None))

    def test_lef_skips_delivery_with_only_liberty(self):
        events = [e("lef-a", "lef", 1, "a.lef"),
                  e("lib-a", "liberty", 2, "a_tt.lib", corner="tt"),
                  e("lib-b", "liberty", 3, "b_tt.lib", corner="tt"),
                  e("lef-b", "lef", 4, "c.lef")]
        self.assertEqual(last_two(events, self.lef), ("c.lef", "a.lef"))
        self.assertEqual(last_two(events, self.lib), ("b_tt.lib", "a_tt.lib"))

    def test_unrelated_scope_does_not_change_answer(self):
        history = [e("a", "lef", 1, "a.lef"), e("b", "lef", 3, "b.lef")]
        other = e("x", "lef", 20, "x.lef", ip="ipB")
        self.assertEqual(last_two(history, self.lef),
                         last_two(history + [other], self.lef))

    def test_duplicate_event_does_not_create_second_update(self):
        event = e("same-event", "lef", 1, "a.lef")
        self.assertEqual(last_two([event, event], self.lef), ("a.lef", None))

    def test_observation_not_update_and_invalid_update(self):
        history = [e("a", "lef", 1, "a.lef"),
                   e("observation", "lef", 2, "a.lef", accepted_update=False),
                   e("invalid", "lef", 3, "bad.lef", valid=False),
                   e("b", "lef", 4, "b.lef")]
        self.assertEqual(last_two(history, self.lef), ("b.lef", "a.lef"))

    def test_order_must_be_authoritative_not_filename_sort(self):
        history = [e("version10", "lef", 10, "v10.lef"),
                   e("version2", "lef", 2, "v2.lef"),
                   e("version1", "lef", 1, "v1.lef")]
        self.assertEqual(last_two(history, self.lef), ("v10.lef", "v2.lef"))

    def test_missing_or_tied_order_is_not_automatically_resolved(self):
        with self.assertRaises(AmbiguousOrder):
            last_two([e("a", "lef", None, "a.lef")], self.lef)
        with self.assertRaises(AmbiguousOrder):
            last_two([e("a", "lef", 1, "a.lef"),
                      e("b", "lef", 1, "b.lef")], self.lef)

    def test_conflicting_identity_is_rejected(self):
        with self.assertRaises(ConflictingEvidence):
            last_two([e("same", "lef", 1, "a.lef"),
                      e("same", "lef", 2, "b.lef")], self.lef)

    def test_formal_nl_ref_is_separate_from_raw(self):
        raw = [e("a", "lef", 1, "a.lef"), e("b", "lef", 2, "b.lef")]
        formal_link = {self.lef: "a.lef"}
        self.assertEqual(last_two(raw, self.lef)[0], "b.lef")
        self.assertEqual(formal_link[self.lef], "a.lef")

    def test_shuffled_event_input_preserves_result(self):
        raw = [e("a", "lef", 1, "a.lef"), e("b", "lef", 2, "b.lef"),
               e("c", "lef", 3, "c.lef")]
        expected = last_two(raw, self.lef)
        rng = random.Random(2026)
        for _ in range(100):
            shuffled = raw[:]
            rng.shuffle(shuffled)
            self.assertEqual(last_two(shuffled, self.lef), expected)

    def test_randomized_small_cases_against_scan_reference(self):
        rng = random.Random(17)
        for _ in range(100):
            size = rng.randrange(0, 30)
            orders = rng.sample(range(1, 300), size)
            events = [e("e" + str(i), "lef", order, "f" + str(i) + ".lef")
                      for i, order in enumerate(orders)]
            rng.shuffle(events)
            # Independent simple reference: choose maxima by repeated scan.
            remaining: List[Event] = events[:]
            expected = []
            for _ in range(min(2, len(remaining))):
                maximum = max(remaining, key=lambda x: x.order)
                expected.append(maximum.artifact)
                remaining.remove(maximum)
            while len(expected) < 2:
                expected.append(None)
            self.assertEqual(last_two(events, self.lef), tuple(expected))


if __name__ == "__main__":
    unittest.main(verbosity=2)
