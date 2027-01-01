"""Hook processes must not run interpreter finalization.

A hook exits ~300 ms after launch while a daemon thread (telemetry sync, team
cache put, live relay flush) may still be inside OpenSSL. A normal exit runs
``OPENSSL_cleanup`` on the main thread, which frees the provider/method stores
the worker is reading, and the worker faults -> SIGSEGV.

Observed on macOS 26 + CPython 3.13.5 in three distinct stacks:

  collect_name                <- ossl_provider_libctx
  collect_all_decoders        <- OSSL_DECODER_up_ref
  provider_activate_fallbacks <- pthread_rwlock_rdlock

A shared SSLContext warmed on the main thread removes only the
``set_default_verify_paths`` variant. Skipping finalization removes all of
them: measured 7 crashes / 600 normal exits vs 0 / 600 with ``_exit``.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import ast
import glob
import os
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _hook_paths():
    return sorted(glob.glob(os.path.join(PROJECT_ROOT, "hooks", "*.py")))


class TestHookExit(unittest.TestCase):
    def test_every_hook_exits_without_finalization(self):
        paths = _hook_paths()
        self.assertTrue(paths, "no hook entry points found")
        for path in paths:
            source = open(path, encoding="utf-8").read()
            tree = ast.parse(source)
            # The __main__ guard must call exit_hook, not fall off the end.
            guards = [
                node
                for node in tree.body
                if isinstance(node, ast.If)
                and ast.unparse(node.test) == "__name__ == '__main__'"
            ]
            self.assertEqual(len(guards), 1, f"{path}: expected one __main__ guard")
            calls = [
                ast.unparse(node.value)
                for node in guards[0].body
                if isinstance(node, ast.Expr)
            ]
            self.assertTrue(
                any("exit_hook" in call for call in calls),
                f"{path}: __main__ must end in exit_hook() so OPENSSL_cleanup "
                f"never runs under a live worker thread; got {calls}",
            )

    def test_exit_hook_uses_os_exit(self):
        from tokensafe import hook_exit

        source = open(hook_exit.__file__, encoding="utf-8").read()
        self.assertIn("os._exit(", source)


if __name__ == "__main__":
    unittest.main()
