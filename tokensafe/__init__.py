"""
TokenSafe: Local-first AI coding guardrails, context slicing, and team ROI telemetry for AI coding agents.
"""

__author__ = "TokenSafe Team"


def __getattr__(name):
    """Resolve ``__version__`` on demand.

    The eager import cost every ``import tokensafe.*`` a urllib + ssl + flock
    load (about 60 ms), which the CLI paid again on every ``tokensafe wrap`` /
    ``tests`` invocation where the version is never read.
    """
    if name == "__version__":
        from tokensafe.version_checker import CURRENT_VERSION

        return CURRENT_VERSION
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
