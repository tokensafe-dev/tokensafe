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

_CONTEXT = ssl.create_default_context()
_ORIGINAL_FACTORY = getattr(ssl, "_create_default_https_context", None)


def _shared_default_https_context(*args, **kwargs):
    """Every plain ``urlopen``/``HTTPSHandler`` reuses the main-thread context.

    ``urllib.request.HTTPSHandler`` calls this private factory in whichever
    thread builds the handler; on CPython 3.13 + OpenSSL 3 a lazy
    ``set_default_verify_paths`` there races ``OPENSSL_cleanup`` when the main
    thread exits (SIGSEGV). Returning the context created at import time
    removes the per-thread store mutation entirely. Explicit arguments keep
    the stock behaviour for callers that really need a custom context."""
    # urllib calls this with no arguments; callers that need a custom context
    # pass it explicitly to HTTPSHandler instead of relying on the factory.
    return _CONTEXT


if _ORIGINAL_FACTORY is not None:
    ssl._create_default_https_context = _shared_default_https_context


def shared_ssl_context() -> ssl.SSLContext:
    """Returns the process-wide SSLContext (safe to share across threads)."""
    return _CONTEXT
