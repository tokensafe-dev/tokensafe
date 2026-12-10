"""Back-compat shim for the agent loop.

The price table moved to :mod:`tokensafe.pricing` so metrics, the CLI and the
panel can price usage without importing the agent package. The public names
stay here unchanged.
"""

from tokensafe.pricing import (  # noqa: F401
    PRICE_SNAPSHOT,
    price_for,
    snapshot,
    table,
    usd,
)

__all__ = ["PRICE_SNAPSHOT", "price_for", "snapshot", "table", "usd"]
