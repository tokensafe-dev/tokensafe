"""Delivery charges."""

FREE_THRESHOLD = 150.0
FLAT_RATE = 7.5
EXPRESS_SURCHARGE = 12.0


def cost(subtotal, options=None):
    """Delivery cost for an order of ``subtotal``."""
    options = options or {}
    if options.get("express"):
        return FLAT_RATE + EXPRESS_SURCHARGE
    if subtotal >= FREE_THRESHOLD:
        return 0.0
    return FLAT_RATE


def is_free(subtotal):
    return cost(subtotal) == 0.0
