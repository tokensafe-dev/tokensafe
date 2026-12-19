"""Isolates the test suite from the developer's real home directory.

metrics.db, caches, backups and agent configs (~/.claude, ~/.codex, ...) all
resolve through expanduser("~"). Per-test TOKENSAFE_DATA_DIR overrides are not
enough on their own: many tests pop that variable in tearDown, after which every
later test wrote straight into ~/.tokensafe/data/metrics.db and inflated the
user's savings report.

Imported from two places so it runs before any tokensafe import in both modes:
- tests/__init__.py            (python -m unittest tests.test_x, pytest)
- tests/test_000_isolation.py  (python -m unittest discover tests: the start
  dir is imported as top level, so tests/__init__.py never runs; discovery
  imports modules in sorted order and test_000_* sorts first).

Set TOKENSAFE_TESTS_REAL_HOME=1 to opt out.
"""

import atexit
import os
import shutil
import sys
import tempfile
import time


RUN_PREFIX = "tsr_"
# The creating process writes its pid here, so the next run can tell a dead
# run's leftover from a directory a live process still works in.
PID_FILE = ".tsr.pid"
# A run killed before atexit leaves its dir behind; the next run sweeps it.
STALE_RUN_SECONDS = 6 * 3600


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, but belongs to another user
    return True


def _owned_by_a_live_run(run_dir: str) -> bool:
    try:
        with open(os.path.join(run_dir, PID_FILE), "r", encoding="utf-8") as handle:
            pid = int(handle.read().strip() or 0)
    except (OSError, ValueError):
        return False
    return pid > 0 and _pid_alive(pid)


def _sweep_stale_runs(base: str) -> None:
    now = time.time()
    try:
        entries = list(os.scandir(base))
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith((RUN_PREFIX, "tokensafe_test_home_")):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            stale = now - entry.stat(follow_symlinks=False).st_mtime > STALE_RUN_SECONDS
            # A directory without a pid file comes from an older checkout or
            # was re-created by a leaked child after its cleanup. Age is the
            # only safe test there, so a live older run is never hit.
            has_pid = os.path.exists(os.path.join(entry.path, PID_FILE))
            if stale or (has_pid and not _owned_by_a_live_run(entry.path)):
                _force_rmtree(entry.path)
        except OSError:
            pass


def _force_rmtree(path: str) -> None:
    """rmtree that also removes read-only entries (Go's module cache is 0444/0555)."""
    import stat

    def _retry(func, p, _exc):
        try:
            os.chmod(os.path.dirname(p), stat.S_IRWXU)
            os.chmod(p, stat.S_IRWXU)
            func(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=_retry)  # Python 3.12+
    except TypeError:
        shutil.rmtree(path, onerror=_retry)
    except OSError:
        pass


def _keep_tool_caches(real_home: str) -> None:
    """Tool caches stay at their real, shared locations: with HOME redirected,
    `go` downloaded every module into the per-run home on each run (slow, needs
    the network, and leaves read-only trees behind). Caches hold no user state."""
    os.environ.setdefault("GOPATH", os.path.join(real_home, "go"))
    if sys.platform == "darwin":
        os.environ.setdefault("GOCACHE", os.path.join(real_home, "Library", "Caches", "go-build"))
        os.environ.setdefault("PIP_CACHE_DIR", os.path.join(real_home, "Library", "Caches", "pip"))
    else:
        os.environ.setdefault("GOCACHE", os.path.join(real_home, ".cache", "go-build"))
        os.environ.setdefault("PIP_CACHE_DIR", os.path.join(real_home, ".cache", "pip"))
    os.environ.setdefault("npm_config_cache", os.path.join(real_home, ".npm"))


def _isolate_tempdir() -> str:
    """Every temp file of this run (tests and their subprocesses) lands in one
    per-run directory that is removed at exit: tests that forget their own
    cleanup used to leave ~49k directories in the shared OS temp dir."""
    base = tempfile.gettempdir()
    _sweep_stale_runs(base)
    run_tmp = tempfile.mkdtemp(prefix=RUN_PREFIX, dir=base)
    try:
        with open(os.path.join(run_tmp, PID_FILE), "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    except OSError:
        pass
    atexit.register(_force_rmtree, run_tmp)
    os.environ["TMPDIR"] = run_tmp
    tempfile.tempdir = run_tmp
    return run_tmp


def isolate() -> None:
    if os.environ.get("TOKENSAFE_TESTS_REAL_HOME") or os.environ.get("TOKENSAFE_TEST_HOME"):
        return
    real_home = os.path.expanduser("~")
    _keep_tool_caches(real_home)
    run_tmp = _isolate_tempdir()
    test_home = os.path.join(run_tmp, "home")
    os.makedirs(test_home)
    os.environ["TOKENSAFE_TEST_HOME"] = test_home
    os.environ["TOKENSAFE_REAL_HOME"] = real_home
    os.environ["HOME"] = test_home

    # Ambient overrides from the developer's shell must never decide what the
    # suite reads. An exported TOKENSAFE_DATA_DIR (a hook, an IDE, a previous
    # experiment) pointed every test at that directory, and a real
    # TOKENSAFE_LICENSE_KEY changed the tier the quota code sees — the same
    # suite then passed locally and failed in CI, or wrote into the user's
    # savings ledger. These are cleared, not defaulted, and the data dir is
    # forced into the per-run home (see TOKENSAFE_TESTS_REAL_HOME to opt out).
    for leaked in ("TOKENSAFE_DB_PATH", "TOKENSAFE_LICENSE_KEY", "TOKENSAFE_HOME",
                   "TOKENSAFE_CONFIG", "TOKENSAFE_VERSION_URL"):
        os.environ.pop(leaked, None)
    os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(test_home, ".tokensafe", "data")
    # A suite run must never POST to the production cloud.
    os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
    # Product code can tell it is running under test (used to skip network and
    # wall-clock dependent paths instead of relying on machine state).
    os.environ["TOKENSAFE_TESTS"] = "1"
    # The string-replacement policy is a feature flag the suite honours on
    # purpose: `TOKENSAFE_STRING_REPLACEMENT_POLICY=reject` runs every test
    # against the 5.15 policy, which is how the flip is proven safe before it
    # lands. Default stays 'warn' so an unset shell changes nothing.
    os.environ.setdefault("TOKENSAFE_STRING_REPLACEMENT_POLICY", "warn")

    for key, value in (
        ("GIT_AUTHOR_NAME", "tokensafe-tests"),
        ("GIT_AUTHOR_EMAIL", "tests@tokensafe.invalid"),
        ("GIT_COMMITTER_NAME", "tokensafe-tests"),
        ("GIT_COMMITTER_EMAIL", "tests@tokensafe.invalid"),
    ):
        os.environ.setdefault(key, value)


isolate()
