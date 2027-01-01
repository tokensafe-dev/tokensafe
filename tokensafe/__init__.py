"""
TokenSafe: Local-first AI coding guardrails, context slicing, and team ROI telemetry for AI coding agents.
"""

import os as _os
import sys as _sys

__author__ = "TokenSafe Team"


def _isolate_bare_test_run() -> None:
    """A test started outside the ``tests`` package must not touch the real home.

    ``unittest discover -s tests``, ``python tests/test_x.py`` and friends never
    import ``tests/__init__.py``, and such a run once re-pointed the developer's
    live ``~/.tokensafe/current``. Only a source checkout ships ``tests/``."""
    if "unittest" not in _sys.modules or _os.environ.get("TOKENSAFE_TEST_HOME"):
        return
    root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    isolation = _os.path.join(root, "tests", "_isolation.py")
    main = getattr(_sys.modules.get("__main__"), "__file__", "") or ""
    runner = _os.path.basename(_os.path.dirname(main))
    if not _os.path.isfile(isolation) or not (
            runner in ("unittest", "pytest") or _os.path.basename(main) in ("pytest", "py.test")
            or _os.path.dirname(_os.path.abspath(main)) == _os.path.dirname(isolation)):
        return
    import runpy

    runpy.run_path(isolation)


_isolate_bare_test_run()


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
