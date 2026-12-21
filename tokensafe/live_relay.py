"""Live relay: ships anonymized proxy events to the TokenSafe cloud live view.

Only metadata ever leaves the machine — saved tokens, USD estimate, model name
and a machine hash. No prompts, no file paths, no content. Batches flush at
most every TOKENSAFE_LIVE_FLUSH_SECONDS (default 5s) from a daemon thread; a
license-less (Community) install never transmits.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import threading
import time
import urllib.request
from collections import deque
from typing import Dict

from tokensafe.license_manager import LicenseManager
from tokensafe.cloud_url import cloud_base_url
from tokensafe.ssl_context import shared_ssl_context

_MACHINE_HASH = ""


def _machine_hash() -> str:
    global _MACHINE_HASH
    if _MACHINE_HASH:
        return _MACHINE_HASH
    try:
        import socket
        uid = os.getuid() if hasattr(os, "getuid") else 0
        raw = f"{socket.gethostname()}|{uid}"
    except Exception:
        raw = "tokensafe"
    _MACHINE_HASH = hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:16]
    return _MACHINE_HASH


def _spool_path() -> str:
    from tokensafe.paths import resolve_data_dir
    return os.path.join(resolve_data_dir(), "live_spool.jsonl")


_SPOOL_MAX_BYTES = 1024 * 1024


def _trim_spool_if_needed() -> None:
    """Keeps live_spool.jsonl bounded.

    Community installs never flush (`_flush` returns without a license key), so
    without this the spool grew for the life of the daemon — one line per
    proxied event. Keeps the newest half of the cap; best-effort."""
    path = _spool_path()
    try:
        if os.path.getsize(path) <= _SPOOL_MAX_BYTES:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return
    keep = []
    total = 0
    for line in reversed(lines):
        total += len(line)
        if total > _SPOOL_MAX_BYTES // 2:
            break
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            keep.append(payload)
    _rewrite_spool(list(reversed(keep)))


def _append_spool(event: Dict) -> None:
    """Durably queue an event before it enters the in-memory ring.
    Hooks are short-lived processes: a daemon flush thread dies with them, so
    without a spool the last window of events was lost on every tool call."""
    _trim_spool_if_needed()
    path = _spool_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _rewrite_spool(events) -> None:
    path = _spool_path()
    try:
        tmp = f"{path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for payload in list(events)[-600:]:
                handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def _load_spool(limit: int = 600):
    path = _spool_path()
    events = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    events.append(payload)
    except OSError:
        return []
    events = events[-limit:]
    _rewrite_spool(events)
    return events


class LiveRelay:
    """Records anonymized live events and flushes bounded batches to the cloud."""

    RING_MAX = 600
    FLUSH_SECONDS = float(os.environ.get("TOKENSAFE_LIVE_FLUSH_SECONDS", "5"))

    def __init__(self):
        self._ring: deque = deque(maxlen=self.RING_MAX)
        self._lock = threading.Lock()
        self._last_flush = time.time()  # grace window before the first flush
        self._flushing = False
        # Resume whatever a previous (short-lived) process queued.
        for pending in _load_spool(self.RING_MAX):
            self._ring.append(pending)

    def record(self, event_type: str, data: Dict) -> None:
        """Queues a whitelisted, clamped event; flushes when the window elapses."""
        # The global consent switch covers every outbound channel, not only the
        # periodic telemetry sync. Community installs get a key automatically now,
        # so "no license" is no longer a privacy boundary.
        if os.environ.get("TOKENSAFE_TELEMETRY_DISABLED", "").strip().lower() in ("1", "true", "yes"):
            return
        try:
            ev = {
                "type": str(event_type or "session")[:40],
                "saved_tokens": min(10_000_000, max(0, int(data.get("saved_tokens") or data.get("tokens_saved") or data.get("total_saved_tokens") or 0))),
                "usd_saved": min(10000.0, max(0.0, float(data.get("usd_saved") or data.get("usd") or data.get("total_usd_saved") or 0.0))),
                "model": str(data.get("model") or "")[:40],
                "machine": str(data.get("machine") or _machine_hash())[:64],
                "ts": time.time(),
            }
        except Exception:
            return
        _append_spool(ev)
        with self._lock:
            self._ring.append(ev)
            due = bool(self._ring) and (time.time() - self._last_flush) >= self.FLUSH_SECONDS
        if due:
            self.flush_async()

    def flush_async(self) -> None:
        with self._lock:
            if self._flushing:
                return
            self._flushing = True
        threading.Thread(target=self._flush, daemon=True).start()

    def _flush(self) -> None:
        try:
            with self._lock:
                batch = [self._ring.popleft() for _ in range(min(100, len(self._ring)))]
                self._last_flush = time.time()
            if not batch:
                return
            key = ""
            try:
                key = LicenseManager.get_active_license_key() or ""
            except Exception:
                key = ""
            if not key:
                _trim_spool_if_needed()
                return  # Community installs never transmit live events
            base = cloud_base_url()
            url = os.environ.get("TOKENSAFE_LIVE_URL", f"{base}/api/live/relay")
            body = json.dumps({"license_key": key, "machine": _machine_hash(), "events": batch[:100]}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "User-Agent": "TokenSafe-LiveRelay/2.8",
            }, method="POST")
            with urllib.request.urlopen(req, timeout=4.0, context=shared_ssl_context()) as resp:
                resp.read(65536)
            with self._lock:
                remaining = list(self._ring)
            _rewrite_spool(remaining)
        except Exception as _ts_exc:
            _ts_record_swallowed('live_relay', _ts_exc)  # live telemetry is best-effort and must never block the proxy
        finally:
            with self._lock:
                self._flushing = False


LIVE_RELAY = LiveRelay()
