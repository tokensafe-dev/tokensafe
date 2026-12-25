import unittest
from backend.app import compute_order_total


class OrderPricingTest(unittest.TestCase):
    def test_percentage_discount(self):
        self.assertEqual(compute_order_total(50.0, 2, 20.0), 80.0)

    def test_zero_discount(self):
        self.assertEqual(compute_order_total(120.0, 1, 0.0), 120.0)


if __name__ == "__main__":
    unittest.main()
