import unittest

from shop import checkout
from shop.basket import Line

GOLD = {"name": "Ada", "tier": "gold"}
STANDARD = {"name": "Grace", "tier": "none"}


def cart():
    return [Line("book-1", "Notebook", 40.0, quantity=5)]


class TestCheckout(unittest.TestCase):

    def test_standard_customer_pays_full_price(self):
        self.assertEqual(checkout.checkout(cart(), STANDARD)["total"], 200.0)

    def test_gold_customer_gets_the_loyalty_discount(self):
        receipt = checkout.checkout(cart(), GOLD)
        self.assertEqual(receipt["discount"], 20.0)
        self.assertEqual(receipt["total"], 180.0)

    def test_small_order_pays_delivery(self):
        lines = [Line("pen-1", "Pen", 3.0, quantity=2)]
        self.assertEqual(checkout.checkout(lines, STANDARD)["total"], 13.5)
