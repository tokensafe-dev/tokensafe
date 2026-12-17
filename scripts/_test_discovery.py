"""Shared discovery for the test-runner scripts.

Both the shuffle runner and the parallel runner need the suite grouped by module
in discovery order, with tests/_isolation imported first so HOME is redirected
before anything imports tokensafe.
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def grouped_by_module():
    """Ordered [(module_name, [tests])] in discovery order."""
    try:
        import tests._isolation  # noqa: F401 - must run before any tokensafe import
    except ImportError:
        # An installed build carries `tests/` without the isolation module;
        # without this guard the runner died before collecting a single test.
        pass

    discovered = unittest.TestLoader().discover(os.path.join(PROJECT_ROOT, "tests"),
                                                top_level_dir=PROJECT_ROOT)
    groups = {}
    order = []
    for test in flatten(discovered):
        module = type(test).__module__
        if module not in groups:
            groups[module] = []
            order.append(module)
        groups[module].append(test)
    return [(name, groups[name]) for name in order]
