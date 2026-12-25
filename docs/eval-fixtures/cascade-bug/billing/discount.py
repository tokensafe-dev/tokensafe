"""Billing discount helpers."""


def apply_member_discount(amount_cents: int, tier: str) -> int:
    """Return discounted price in cents."""
    if tier == "gold":
        # BUG: multiplies instead of subtracting 20%
        return int(amount_cents * 0.20)
    if tier == "silver":
        return int(amount_cents * 0.90)
    return amount_cents
