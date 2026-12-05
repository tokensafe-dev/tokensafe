#!/usr/bin/env python3
"""Repeat / shuffle the engine test suite to expose order-dependent state.

Three separate failures in this suite came from tests that only pass alone: a
quota verdict read from the developer's ledger, a probe whose 3 s budget a
loaded machine blew, and a cache marker clobbered between processes. Every one
of them was green in CI and red on a developer machine, or the reverse, so the
run order is the variable nobody inspected.

  python3 scripts/test_hygiene.py                 # one in-order run
  python3 scripts/test_hygiene.py --runs 3        # repeat, same order
  python3 scripts/test_hygiene.py --runs 3 --shuffle --seed 7

Shuffling is per MODULE, not per test: intra-module order is a contract many
tests rely on (a helper test may prime a fixture), while cross-module order is
what leaks process-global state (env vars, module caches, cwd, patched
functions). Prints the seed so any failure is reproducible.
"""

import argparse
import os
import random
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def _grouped_by_module():
    """Ordered [(module_name, [tests])] in discovery order."""
    import tests._isolation  # noqa: F401 - must run before any tokensafe import

    discovered = unittest.TestLoader().discover(os.path.join(PROJECT_ROOT, "tests"),
                                                top_level_dir=PROJECT_ROOT)
    groups = {}
    order = []
    for test in _flatten(discovered):
        module = type(test).__module__
        if module not in groups:
            groups[module] = []
            order.append(module)
        groups[module].append(test)
    return [(name, groups[name]) for name in order]


def _build(groups, rng=None):
    """Pinned modules first (isolation), the rest in discovery or shuffled order."""
    pinned = [(name, tests) for name, tests in groups if "isolation" in name]
    rest = [(name, tests) for name, tests in groups if "isolation" not in name]
    if rng is not None:
        rng.shuffle(rest)
    suite = unittest.TestSuite()
    for _name, tests in pinned + rest:
        suite.addTests(tests)
    return suite


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--shuffle", action="store_true", help="shuffle module order per run")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--exclude", action="append", default=[],
                        help="module to skip from the shuffled run (repeatable)")
    args = parser.parse_args()

    groups = _grouped_by_module()
    if args.exclude:
        excluded = set(args.exclude)
        groups = [(name, tests) for name, tests in groups if name not in excluded]
    total = sum(len(tests) for _m, tests in groups)
    print(f"modules: {len(groups)} · tests: {total} · runs: {args.runs}"
          f"{' · shuffled' if args.shuffle else ''}")

    failures = 0
    for run in range(1, args.runs + 1):
        seed = (args.seed + run - 1) if args.seed is not None else None
        rng = random.Random(seed) if (args.shuffle and seed is not None) else (
            random.Random() if args.shuffle else None
        )
        if args.shuffle and args.seed is None:
            seed = rng.randrange(1 << 30)
            rng = random.Random(seed)
        suite = _build(groups, rng)
        label = f"run {run}/{args.runs}" + (f" seed={seed}" if args.shuffle else "")
        print(f"\n── {label}")
        result = unittest.TextTestRunner(verbosity=1, failfast=args.fail_fast).run(suite)
        if result.wasSuccessful():
            continue
        failures += 1
        print(f"✗ {label}: {len(result.failures)} failure(s), {len(result.errors)} error(s)")
        for test, _tb in result.failures + result.errors:
            print(f"    - {test.id()}")
    print(f"\n{'✓' if failures == 0 else '✗'} {args.runs - failures}/{args.runs} clean run(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
