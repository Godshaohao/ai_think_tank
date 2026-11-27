#!/usr/bin/env python3
"""Synthetic examples for test-oracle pitfalls; not production Library logic.
Run: python3 tools/test_oracle_demo.py
"""
import unittest


def choose_bad(files):
    """An intentionally wrong candidate that picks lexicographically first file."""
    return sorted(files)[0] if files else None


def choose_by_confirmed_order(events, logical_role):
    """Toy reference based on explicitly confirmed event order and identity."""
    candidates = [e for e in events if e['role'] == logical_role and e['valid']]
    return max(candidates, key=lambda e: e['order'])['path'] if candidates else None


def judge(observed, expected=None, ran=True, blocked=False):
    if blocked:
        return 'BLOCKED'
    if not ran:
        return 'NOT_TESTED'
    if expected is None:
        return 'INCONCLUSIVE'
    return 'PASS' if observed == expected else 'FAIL'


class OracleDemo(unittest.TestCase):
    def setUp(self):
        self.events = [
            {'role':'lef','path':'a_older.lef','order':1,'valid':True},
            {'role':'lef','path':'z_newer.lef','order':2,'valid':True},
            {'role':'lib','path':'lib_other.lib','order':3,'valid':True},
        ]

    def test_self_reference_is_trivially_green_but_not_proof(self):
        paths = ['a_older.lef', 'z_newer.lef']
        actual = choose_bad(paths)
        expected_from_same_candidate = choose_bad(paths)
        self.assertEqual(actual, expected_from_same_candidate)
        self.assertNotEqual(actual, 'z_newer.lef')  # independently specified gold

    def test_reference_uses_business_order_not_filename(self):
        self.assertEqual(choose_by_confirmed_order(self.events, 'lef'), 'z_newer.lef')
        self.assertNotEqual(choose_bad(['a_older.lef','z_newer.lef']), 'z_newer.lef')

    def test_unrelated_view_does_not_change_lef(self):
        before = choose_by_confirmed_order(self.events,'lef')
        extra = {'role':'verilog','path':'v_new.v','order':99,'valid':True}
        self.assertEqual(choose_by_confirmed_order(self.events + [extra],'lef'), before)

    def test_no_update_does_not_imply_deletion(self):
        self.assertEqual(choose_by_confirmed_order(self.events, 'lef'), 'z_newer.lef')

    def test_formal_used_is_a_separate_relation(self):
        formal_link = 'a_older.lef'
        raw_latest = choose_by_confirmed_order(self.events, 'lef')
        self.assertNotEqual(formal_link, raw_latest)

    def test_missing_oracle_is_inconclusive(self):
        self.assertEqual(judge('candidate', None), 'INCONCLUSIVE')
        self.assertEqual(judge('candidate', 'oracle'), 'FAIL')
        self.assertEqual(judge('oracle','oracle'), 'PASS')

    def test_not_tested_and_blocked_are_separate(self):
        self.assertEqual(judge(None,'expected',ran=False), 'NOT_TESTED')
        self.assertEqual(judge(None,'expected',blocked=True), 'BLOCKED')


if __name__ == '__main__':
    print('Synthetic test-oracle demonstration; no live project tested.')
    unittest.main(verbosity=2)
