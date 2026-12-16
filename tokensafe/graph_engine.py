"""TokenSafe Graph Engine facade over ``tokensafe.graph``.

Preserves all public and internal exports for backward compatibility with
existing callers and test suites while keeping the implementation modular.
"""

from tokensafe.graph import *  # noqa: F401, F403
from tokensafe.graph import __all__  # noqa: F401
from tokensafe.graph.indexer import main

if __name__ == "__main__":
    main()
