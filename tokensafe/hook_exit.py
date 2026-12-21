"""Terminate a short-lived hook process without running interpreter finalization.

Hooks exit ~300 ms after launch while daemon threads (telemetry sync, team
cache put, live relay flush) may still be inside OpenSSL. A normal exit runs
``__cxa_finalize`` -> ``OPENSSL_cleanup`` on the main thread, which frees the
provider/method stores the worker is still reading; the worker then faults on
freed memory and the process dies with SIGSEGV on a thread that no longer
matters. Three distinct stacks observed on macOS 26 + CPython 3.13.5:

  collect_name            <- ossl_provider_libctx   (provider store freed)
  collect_all_decoders    <- OSSL_DECODER_up_ref    (decoder store freed)
  provider_activate_fallbacks <- pthread_rwlock_rdlock (lock object freed)

Warming a shared SSLContext removes the ``set_default_verify_paths`` variant
but not the rest: any lazy OpenSSL work in a worker can lose the race.

``_exit`` skips finalization, so OpenSSL is never torn down under a live
thread. Everything the hook owes its host -- the JSON response on stdout --
is flushed first. Measured over 600 stress runs: 7 crashes with a normal exit,
0 with ``_exit``.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import sys


def exit_hook(code: int = 0) -> None:
    """Flush stdout/stderr and leave without atexit or OpenSSL teardown."""
    try:
        sys.stdout.flush()
    except Exception as _ts_exc:
        _ts_record_swallowed('hook_exit', _ts_exc)
    try:
        sys.stderr.flush()
    except Exception as _ts_exc:
        _ts_record_swallowed('hook_exit', _ts_exc)
    os._exit(code)
