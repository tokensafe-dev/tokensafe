"""Money helpers.

Amounts are floats in the major unit. Rates are percentages: ``10`` means 10 %.
"""

TAX_RATES = {
    "standard": 20.0,
    "reduced": 5.0,
    "zero": 0.0,
}


def percent_of(amount, rate):
    """Share of ``amount`` that equals ``rate`` percent of it."""
    return amount * rate


def tax_for(amount, country_code):
    """Tax on ``amount`` at the rate of ``country_code``'s band."""
    rate = TAX_RATES.get(_band_for(country_code), TAX_RATES["standard"])
    return round_money(percent_of(amount, rate))


def _band_for(country_code):
    code = (country_code or "").upper()
    if code in ("IE", "LU"):
        return "reduced"
    if code in ("US", "CA"):
        return "zero"
    return "standard"


def round_money(amount):
    """Round half up to two decimals, the way a till does."""
    cents = int(amount * 100 + (0.5 if amount >= 0 else -0.5))
    return cents / 100


def split_total(total, parts):
    """Split ``total`` into ``parts`` shares that add up to it exactly."""
    if parts <= 0:
        raise ValueError("parts must be positive")
    share = round_money(total / parts)
    shares = [share] * (parts - 1)
    shares.append(round_money(total - share * (parts - 1)))
    return shares


def format_amount(amount, currency="EUR"):
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get(currency, currency + " ")
    sign = "-" if amount < 0 else ""
    return f"{sign}{symbol}{abs(amount):,.2f}"


def is_positive(amount):
    return amount > 0
