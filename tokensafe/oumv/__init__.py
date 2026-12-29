"""Modular Universal OUMV (Observe, Understand, Mutate, Verify) Runtime Gateway."""

from __future__ import annotations

import inspect
import threading
from typing import Any, Dict, Tuple

from tokensafe.oumv._shared import (  # noqa: F401
    _CALL_CTX,
    _CLIENT_PROTOCOL_VERSION,
    _DEFAULT_RPC_OPENER,
    _INFLIGHT,
    _INFLIGHT_LOCK,
    _KEEP_ALIVE_POOL,
    _NO_REQUEST_ID_METHODS,
    _RPC_IDS,
    _RPC_OPENER,
    _RPC_TIMEOUTS,
    OUMVRpcError,
    OUMVUnsupportedMethodError,
    _inflight_add,
    _inflight_remove,
    _is_loopback_url,
    _new_request_id,
    _remote_runtimes_allowed,
    _tracks_request,
)
from tokensafe.oumv.descriptors import _OUMVDescriptorsMixin
from tokensafe.oumv.discovery import _OUMVDiscoveryMixin
from tokensafe.oumv.mutate import _OUMVMutateMixin
from tokensafe.oumv.observe import _OUMVObserveMixin
from tokensafe.oumv.rpc import _OUMVRpcMixin
from tokensafe.oumv.verify import _OUMVVerifyMixin


class OUMVGateway(
    _OUMVDiscoveryMixin,
    _OUMVDescriptorsMixin,
    _OUMVRpcMixin,
    _OUMVObserveMixin,
    _OUMVMutateMixin,
    _OUMVVerifyMixin,
):
    """Dispatches OUMV protocol calls to live DevServers with zero-config discovery."""

    # Per-workspace endpoint cache: one process serves several workspace roots
    # (multi-root sessions), so root A's live runtime must never leak into
    # root B's status/observe answer.
    _workspace_states: Dict[str, Dict[str, Any]] = {}
    # The MCP server runs tool calls concurrently: one thread adding a root's
    # state while another iterates every root raised "dictionary changed size
    # during iteration". Inserts and whole-dict walks go through this lock.
    _states_lock = threading.Lock()
    _SCAN_INTERVAL_SEC: float = 5.0
    # Liveness cache for descriptor-derived ports: the bash guard runs per command,
    # so a TCP probe must be memoized instead of blocking every invocation.
    _port_liveness: Dict[Tuple[str, int], Tuple[float, bool]] = {}
    _PORT_TTL_SEC: float = 8.0
    # Handshake memo: the 5 s scan used to open a new runtime session on every
    # pass and never close any. The handshake result carries the sessionId the
    # runtime issued, and later calls reuse it.
    _handshake_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
    _handshake_cache_lock = threading.Lock()
    _HANDSHAKE_TTL_SEC: float = 300.0
    _PORT_PROBE_TIMEOUT: float = 0.05
    # Descriptors left behind by a crashed dev server must not stay authoritative forever.
    _DESCRIPTOR_MAX_AGE_SEC: float = 12 * 3600.0
    _INDEX_MATCH_CAP: int = 50


_DEFAULT_HANDSHAKE_OBJ = inspect.getattr_static(_OUMVRpcMixin, "_handshake")
_DEFAULT_RPC_CALL_OBJ = inspect.getattr_static(_OUMVRpcMixin, "_rpc_call")
_DEFAULT_RPC_SEND_OBJ = inspect.getattr_static(_OUMVRpcMixin, "_rpc_send")

__all__ = [
    "OUMVGateway",
    "OUMVRpcError",
    "OUMVUnsupportedMethodError",
    "_KEEP_ALIVE_POOL",
    "_is_loopback_url",
    "_remote_runtimes_allowed",
]
