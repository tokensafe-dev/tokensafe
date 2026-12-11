"""Cart lines and subtotals."""


class Line:
    def __init__(self, sku, title, unit_price, quantity=1):
        self.sku = sku
        self.title = title
        self.unit_price = unit_price
        self.quantity = quantity

    @property
    def total(self):
        return self.unit_price * self.quantity


def subtotal(lines):
    """Sum of line totals, before any discount or delivery."""
    return round(sum(line.total for line in lines), 2)


def item_count(lines):
    return sum(line.quantity for line in lines)


def heaviest(lines):
    """The line with the largest total, or None for an empty cart."""
    if not lines:
        return None
    return max(lines, key=lambda line: line.total)


def find(lines, sku):
    for line in lines:
        if line.sku == sku:
            return line
    raise KeyError(sku)
