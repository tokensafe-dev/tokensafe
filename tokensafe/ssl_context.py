"""Shared SSL context, created once on the importing (main) thread.

Short-lived hook processes exit while daemon threads (live-relay flush,
team-cache put) are still opening HTTPS. With urllib's default handler
each thread lazily builds its own SSLContext, and on Python 3.13 +
OpenSSL 3.x that lazy set_default_verify_paths can collide with
OPENSSL_cleanup running on the main thread during interpreter shutdown
(observed as SIGSEGV in pthread_rwlock_wrlock from EVP_PKEY_asn1_find_str
while the main thread is already in exit()). Sharing one pre-created
context removes the lazy per-thread store mutation entirely, and importing
this module also warms the OpenSSL store on the main thread before any
daemon thread starts.
"""

import ssl
import threading

_CONTEXT = ssl.create_default_context()
_CONTEXT_LOCK = threading.Lock()
_ORIGINAL_FACTORY = getattr(ssl, "_create_default_https_context", None)


def shared_ssl_context() -> ssl.SSLContext:
    """Returns the process-wide SSLContext (lazily created, thread-safe)."""
    global _CONTEXT
    ctx = _CONTEXT
    if ctx is not None:
        return ctx
    with _CONTEXT_LOCK:
        if _CONTEXT is None:
            _CONTEXT = ssl.create_default_context()
        return _CONTEXT


def _shared_default_https_context(*args, **kwargs):
    """Every plain ``urlopen``/``HTTPSHandler`` reuses the shared context.

    Explicit arguments keep the stock behaviour for callers that need a custom context."""
    if args or kwargs:
        return _ORIGINAL_FACTORY(*args, **kwargs) if _ORIGINAL_FACTORY else ssl.create_default_context(*args, **kwargs)
    return shared_ssl_context()


if _ORIGINAL_FACTORY is not None:
    ssl._create_default_https_context = _shared_default_https_context
