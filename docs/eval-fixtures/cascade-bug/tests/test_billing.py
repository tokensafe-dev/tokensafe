"""Cascading failure test suite (16 tests hit one root cause in billing/discount.py)."""
import unittest
from billing.discount import apply_member_discount


class TestBillingCascade(unittest.TestCase):
    pass


def _make_case(amount: int, expected: int):
    def _test(self):
        self.assertEqual(apply_member_discount(amount, "gold"), expected)
    return _test


for _idx in range(16):
    _amt = 1000 + _idx * 100
    _exp = int(_amt * 0.80)
    setattr(TestBillingCascade, f"test_gold_case_{_idx:02d}", _make_case(_amt, _exp))


if __name__ == "__main__":
    unittest.main()
