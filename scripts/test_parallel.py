#!/usr/bin/env python3
"""Run the engine suite across worker processes.

The suite is 2.6k tests and ~3 minutes serially; almost all of that is wall time
inside individual tests (subprocesses, HTTP fixtures, sleeps), so splitting by
module across cores is close to linear. Modules are self-contained because the
isolation hook gives every process its own temp HOME and data dir.

  python3 scripts/test_parallel.py                 # os.cpu_count() workers
  python3 scripts/test_parallel.py --workers 4
  python3 scripts/test_parallel.py --list          # plan only

Workers pull modules from a shared queue, heaviest first (by test count), so one
slow module cannot leave the other cores idle at the end.
"""

import argparse
import io
import multiprocessing
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _test_discovery import PROJECT_ROOT, grouped_by_module  # noqa: E402

# Modules that must not share the runner with anything: they drive a stateful
# in-process proxy (cold-cache arming is decided on one request and consumed by
# the next) and were measured failing only when several modules share a machine,
# one Python version per CI run. They run after the pool, serially, so the run
# still covers them.
SERIAL_MODULES = {
    "tests.test_proxy_catalog_live",
    # Starts the real CLI panel, polls for its state file and then stops it over
    # HTTP: three timing windows in one test, and under a busy worker pool the
    # startup or the stop probe misses its deadline.
    "tests.test_panel_state",
}


_BASELINE_ENV: dict | None = None
_WORKER_DIR: str | None = None


def _init_worker() -> None:
    """Gives each worker its own HOME/data dir, then snapshots that environment.

    Two reasons. A worker runs many modules back to back, and modules mutate
    os.environ without always restoring it (TOKENSAFE_TESTS_*, DB paths, licence
    keys), so the snapshot lets _run_module start every module clean. And the
    isolation hook runs once in the parent, so without a per-worker directory all
    workers would share one ledger: quota tests read each other's guest_state
    floor and fail in parallel while passing serially.
    """
    global _BASELINE_ENV, _WORKER_DIR
    import tempfile

    base = os.environ.get("TOKENSAFE_DATA_DIR") or tempfile.gettempdir()
    _WORKER_DIR = os.path.join(base, f"worker-{os.getpid()}")
    home = os.path.join(_WORKER_DIR, "home")
    data = os.path.join(home, ".tokensafe", "data")
    os.makedirs(data, exist_ok=True)
    # Keep the isolation contract intact: HOME and TOKENSAFE_TEST_HOME agree, and
    # the data dir lives inside the test home (tests/test_000_isolation.py and
    # test_isolation_invariants assert exactly that).
    os.environ["HOME"] = home
    os.environ["TOKENSAFE_TEST_HOME"] = home
    os.environ["TOKENSAFE_DATA_DIR"] = data
    os.environ.pop("TOKENSAFE_DB_PATH", None)
    _BASELINE_ENV = dict(os.environ)


def _reset_env() -> None:
    if _BASELINE_ENV is not None:
        os.environ.clear()
        os.environ.update(_BASELINE_ENV)
        # The runner is often started by the npm launcher, which exports
        # PYTHONPATH=<engine root>. Children inherit it, so a verify subprocess run
        # inside a temp project imported the ENGINE's `tests` package and failed with
        # `No module named 'tests.test_mod'` (only under `tokensafe tests`).
        # Workers import the engine through the forked sys.path, not the environment.
        for var in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
            os.environ.pop(var, None)


def _isolate_module(module_name: str) -> str:
    """Points this module at its own fresh home. Returns the directory to drop.

    Environment reset is not enough: a module can leave files behind in the
    worker's data dir (config.json, fold markers, proxy state) that change a later
    module's behaviour — the catalog-fold test read a config a sibling had
    written and failed only under the parallel runner.
    """
    base = (_WORKER_DIR or ".")
    home = os.path.join(base, "modules", module_name.replace(".", "_"))
    data = os.path.join(home, ".tokensafe", "data")
    os.makedirs(data, exist_ok=True)
    os.environ["HOME"] = home
    os.environ["TOKENSAFE_TEST_HOME"] = home
    os.environ["TOKENSAFE_DATA_DIR"] = data
    os.environ.pop("TOKENSAFE_DB_PATH", None)
    return home


def _reset_mcp_process_state() -> None:
    """Clears in-process MCP caches and flushes debounced timers between modules."""
    shared = sys.modules.get("tokensafe.mcp._shared")
    if shared is not None:
        try:
            shared._flush_delivered_snapshot()
        except Exception:
            pass
        try:
            shared.gset("_TOOLS_LISTED", False)
            shared.gset("_MCP_CLIENT_NAME", "")
            shared.gset("_DELIVERED_SESSION", "")
            shared.gset("_EPOCH_GEN", 0)
        except Exception:
            pass
        try:
            with shared._DELIVERED_LOCK:
                shared._IN_PROCESS_DELIVERED.clear()
                shared._DELIVERED_SESSION_CACHE.clear()
        except Exception:
            pass
        try:
            with shared._LAST_READ_WINDOWS_LOCK:
                shared._LAST_READ_WINDOWS.clear()
                shared._READ_SNAPSHOTS.clear()
        except Exception:
            pass
    protocol = sys.modules.get("tokensafe.mcp.protocol")
    if protocol is not None:
        try:
            protocol._clear_query_delta_cache()
            protocol._WORKSPACE_WRITE_EPOCH.clear()
        except Exception:
            pass


def _run_module(module_name: str) -> dict:
    """Runs every test in one module. Returns a picklable summary.

    Module granularity, not per test: splitting one class's four Go-fixture cases
    across workers was measured and does not help (they are CPU-bound on the same
    builds) while it lets sibling tests of that class race, which made a quota
    case flake. A module is the unit that measured fastest (190 s -> 44 s on 8
    workers) and stayed green across repeated runs.
    """
    _reset_env()
    _reset_mcp_process_state()
    home = _isolate_module(module_name)
    suite = unittest.TestLoader().loadTestsFromName(module_name)
    stream = io.StringIO()
    started = time.monotonic()
    try:
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(suite)
    finally:
        _reset_mcp_process_state()
        import shutil
        shutil.rmtree(home, ignore_errors=True)
    return {
        "module": module_name,
        "tests": result.testsRun,
        "seconds": round(time.monotonic() - started, 2),
        "skipped": len(result.skipped),
        "failures": [case.id() for case, _tb in result.failures],
        "errors": [case.id() for case, _tb in result.errors],
        "tracebacks": [tb for _case, tb in result.failures + result.errors],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--list", action="store_true", help="print the plan and exit")
    parser.add_argument("--fail-fast", action="store_true")
    args = parser.parse_args()

    groups = grouped_by_module()
    plan = sorted(((len(tests), name) for name, tests in groups), reverse=True)
    total = sum(count for count, _name in plan)
    print(f"modules: {len(plan)} · tests: {total} · workers: {args.workers}")
    if args.list:
        for count, name in plan[:15]:
            print(f"  {count:4}  {name}")
        return 0

    # On Linux, fork keeps already-imported modules warm and avoids re-running
    # discovery imports in every child. On macOS Python 3.13 + cryptography/Rust
    # threads, fork pre-exec can SIGSEGV ("multi-threaded process forked"); use
    # spawn on win32/darwin unless TOKENSAFE_TEST_MP_START overrides it.
    _init_worker()
    _default_start = "spawn" if sys.platform in ("win32", "darwin") else "fork"
    _start_method = os.environ.get("TOKENSAFE_TEST_MP_START", "").strip() or _default_start
    ctx = multiprocessing.get_context(_start_method)
    started = time.monotonic()
    suite_failures, suite_errors, skipped, ran = [], [], 0, 0
    slowest = []

    def record(summary: dict) -> bool:
        nonlocal skipped, ran
        ran += summary["tests"]
        skipped += summary["skipped"]
        slowest.append((summary["seconds"], summary["module"]))
        if summary["failures"] or summary["errors"]:
            suite_failures.extend(summary["failures"])
            suite_errors.extend(summary["errors"])
            for traceback in summary["tracebacks"]:
                print(traceback)
            return True
        return False

    with ctx.Pool(processes=args.workers, initializer=_init_worker) as pool:
        for summary in pool.imap_unordered(
            _run_module, [name for _c, name in plan if name not in SERIAL_MODULES]
        ):
            if record(summary) and args.fail_fast:
                pool.terminate()
                break

    # The stateful modules run alone, in this process, after the pool.
    for count, name in plan:
        if name in SERIAL_MODULES:
            summary = _run_module(name)
            summary["tests"] = count
            record(summary)

    elapsed = time.monotonic() - started
    slowest.sort(reverse=True)
    print(f"\nran {ran} tests in {elapsed:.1f}s ({args.workers} workers, {skipped} skipped)")
    if slowest:
        top = ", ".join(f"{name.split('.')[-1]} {seconds:.1f}s" for seconds, name in slowest[:5])
        print(f"slowest modules: {top}")
    if suite_failures or suite_errors:
        print(f"\n{len(suite_failures)} failure(s), {len(suite_errors)} error(s):")
        for test_id in suite_failures + suite_errors:
            print(f"  - {test_id}")
        return 1
    print("✓ all modules passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
