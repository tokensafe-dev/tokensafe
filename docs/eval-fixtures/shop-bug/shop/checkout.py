"""One call that turns a cart and a customer into a receipt."""

from shop import basket, customers, money, shipping


def checkout(lines, customer, options=None):
    """Total to charge: subtotal, less the loyalty discount, plus delivery."""
    options = options or {}
    goods = basket.subtotal(lines)
    rate = customers.discount_rate(customer)
    discount = money.percent_of(goods, rate)
    after_discount = money.round_money(goods - discount)
    delivery = shipping.cost(after_discount, options)
    total = money.round_money(after_discount + delivery)
    return {
        "items": basket.item_count(lines),
        "subtotal": goods,
        "discount": discount,
        "delivery": delivery,
        "total": total,
        "label": money.format_amount(total, options.get("currency", "EUR")),
    }
