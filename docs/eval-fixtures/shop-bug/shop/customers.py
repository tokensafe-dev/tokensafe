"""Customer records and the loyalty programme."""

LOYALTY_DISCOUNTS = {
    "none": 0.0,
    "silver": 5.0,
    "gold": 10.0,
}

MINIMUM_POINTS = {"silver": 500, "gold": 2000}


def discount_rate(customer):
    """Discount in percent for ``customer``'s loyalty tier."""
    return LOYALTY_DISCOUNTS.get(tier_for(customer), 0.0)


def tier_for(customer):
    return (customer or {}).get("tier", "none")


def points_needed(tier):
    return MINIMUM_POINTS.get(tier, 0)


def upgrade(customer, points):
    """Return a customer with the best tier ``points`` qualify for."""
    best = "none"
    for name in ("silver", "gold"):
        if points >= MINIMUM_POINTS[name]:
            best = name
    return dict(customer, tier=best)


def is_business(customer):
    return bool((customer or {}).get("vat_number"))
