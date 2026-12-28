"""
TokenSafe Shared Team Cache Client.
Provides cross-developer prompt distillation and AST skeleton caching for Team tier.
Zero external runtime dependencies (standard library urllib + hashlib).
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import json
import time
import hashlib
import threading
import urllib.request
import urllib.error
import urllib.parse
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Dict, Any, Tuple, List, Sequence
from tokensafe.license_manager import LicenseManager
from tokensafe.ssl_context import shared_ssl_context
from tokensafe.cloud_url import cloud_base_url

class TeamCache:
    """Distributed cross-developer cache client for TokenSafe Team tier."""

    DEFAULT_TIMEOUT = float(os.environ.get("TOKENSAFE_CACHE_TIMEOUT", "1.2"))  # Fast 1.2s timeout to prevent blocking agent turns
    FAILURE_COOLDOWN_SECONDS = 120.0
    PUT_COOLDOWN_SECONDS = 30.0
    _cooldown_until: float = 0.0
    _cooldowns: Dict[str, float] = {}
    _cooldown_lock = threading.Lock()
    # Negative cache: a repeated miss must not re-pay the 1.2 s network budget on
    # every prompt on the hot path.
    _miss_cache: Dict[Tuple[str, str, str], float] = {}
    _MISS_TTL_SEC: float = 60.0
    # Values pulled by prefetch(): a later get() for the same key answers
    # locally instead of paying another round-trip.
    _prefetch_cache: Dict[Tuple[str, str, str], Tuple[float, str]] = {}
    _PREFETCH_TTL_SEC: float = 60.0
    # Client-side traffic counters for the team dashboard (audit §7.8): only
    # the client knows hit/miss and how long a lookup actually took.
    _metrics: Dict[str, Dict[str, float]] = {}
    _metrics_lock = threading.Lock()
    _metrics_reported_at: float = 0.0
    _METRICS_MIN_INTERVAL_SEC: float = 300.0

    ALLOWED_CACHE_TYPES = frozenset({
        "PROMPT", "PROMPT_TMPL", "SKELETON", "ARCH_INDEX",
        "WEB_DOCS", "LOCKFILE_INDEX", "TEAM_MISTAKE", "3RD_PARTY_DTS", "SCHEMA_CONTRACTS",
        "OUMV_BRIEF"
    })

    @classmethod
    def _cooldown_key(cls, op: str, cloud_url: Optional[str] = None) -> str:
        return f"{op}:{cloud_url or cls._get_cloud_url()}"

    @classmethod
    def _is_in_cooldown(cls, cloud_url: Optional[str] = None, op: str = "get") -> bool:
        now = time.monotonic()
        with cls._cooldown_lock:
            if cls._cooldown_until > now:
                return True
            return cls._cooldowns.get(cls._cooldown_key(op, cloud_url), 0.0) > now

    @classmethod
    def _trip_cooldown(cls, cloud_url: Optional[str] = None, op: str = "get") -> None:
        # One failed background put must not silence reads (and vice versa): the
        # circuit breaker is per operation, not per host.
        seconds = cls.FAILURE_COOLDOWN_SECONDS if op == "get" else cls.PUT_COOLDOWN_SECONDS
        until = time.monotonic() + seconds
        with cls._cooldown_lock:
            cls._cooldowns[cls._cooldown_key(op, cloud_url)] = until

    @classmethod
    def _clear_cooldown(cls, cloud_url: Optional[str] = None, op: str = "get") -> None:
        with cls._cooldown_lock:
            cls._cooldown_until = 0.0
            cls._cooldowns.pop(cls._cooldown_key(op, cloud_url), None)

    @classmethod
    def _get_cloud_url(cls) -> str:
        return cloud_base_url()

    @classmethod
    def _is_team_tier(cls) -> Tuple[bool, str]:
        """Checks if current active license belongs to a Team tier subscription."""
        key = LicenseManager.get_active_license_key()
        if not key:
            return False, ""

        valid, payload, _ = LicenseManager.validate_license(key)
        if valid and payload.get("tier") in ("team", "enterprise"):
            return True, key
        return False, ""

    @classmethod
    def _consent_allowed(cls, cache_type: Optional[str] = None) -> bool:
        """Owner policy + local opt-out; legacy consent for older APIs."""
        try:
            from tokensafe.team_cloud import TeamCloudPolicy
            if cache_type is None:
                return bool(TeamCloudPolicy.effective_any())
            return bool(TeamCloudPolicy.effective_for_type(cache_type))
        except Exception:
            return False

    @classmethod
    def clear_local_state(cls) -> None:
        """Drop prefetched/miss/cooldown state after consent is revoked."""
        cls._miss_cache.clear()
        cls._prefetch_cache.clear()
        cls._cooldowns.clear()
        cls._cooldown_until = 0.0

    # These entries describe a repository's own structure, so a teammate's copy
    # from a different checkout must not answer for this one. PROMPT stays
    # global: a distilled prompt is useful across projects.
    REPO_SCOPED_TYPES = frozenset({"SKELETON", "ARCH_INDEX", "TEAM_MISTAKE"})

    _repo_scope_cache: Dict[str, str] = {}

    @classmethod
    def _git(cls, *args: str, cwd: Optional[str] = None) -> str:
        """Runs git in `cwd` (the active workspace), not in the process cwd.

        A daemon started from the install root has no repository at its cwd, so
        the scope hashed the install path and every team lookup missed."""
        try:
            out = subprocess.run(
                ["git", *args], capture_output=True, text=True, timeout=2.0,
                cwd=cwd or os.getcwd(),
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if out.returncode != 0:
            return ""
        return out.stdout.strip()

    @staticmethod
    def _normalize_remote(url: str) -> str:
        """Normalises a git remote so every clone of a repo shares one namespace."""
        url = (url or "").strip()
        if not url:
            return ""
        # scp-like git@host:org/repo -> ssh://git@host/org/repo
        if "://" not in url and ":" in url and not url.startswith("/"):
            user_host, path = url.split(":", 1)
            if "@" in user_host or "." in user_host.split("@")[-1]:
                url = "ssh://%s/%s" % (user_host, path)
        parsed = urllib.parse.urlsplit(url)
        if not parsed.scheme:
            return url.rstrip("/")
        host = (parsed.hostname or "").lower()
        path = parsed.path.rstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        if parsed.port:
            host = "%s:%d" % (host, parsed.port)
        # Scheme is deliberately dropped: an ssh checkout and an https checkout
        # of the same repository must land in the same namespace.
        return "%s%s" % (host, path)

    @classmethod
    def _repo_identity(cls, cwd: Optional[str] = None) -> str:
        """Remote URL + default branch: the namespace is stable across machines.

        A cwd hash made every clone and every second workstation a separate
        namespace, so a team never shared skeletons for the same repository.
        """
        root = cls._git("rev-parse", "--show-toplevel", cwd=cwd)
        if not root:
            try:
                root = os.path.realpath(cwd or os.getcwd())
            except OSError:
                return ""
        remote = cls._normalize_remote(cls._git("config", "--get", "remote.origin.url", cwd=cwd))
        branch = ""
        try:
            from tokensafe.worktree import is_linked_worktree
            if is_linked_worktree(cwd or os.getcwd()):
                branch = cls._git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd)
        except Exception:
            branch = ""
        if not branch:
            branch = cls._git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", cwd=cwd)
            if branch.startswith("origin/"):
                branch = branch[len("origin/"):]
        if not branch:
            branch = cls._git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd)
        if remote:
            return "%s#%s" % (remote, branch or "HEAD")
        # Local-only repository: the path is the only stable identity.
        return "local:%s" % root

    @classmethod
    def _repo_scope(cls, cwd: Optional[str] = None) -> str:
        """Namespace hash for the repository at `cwd` (default: process cwd)."""
        where = cwd or os.getcwd()
        cached = cls._repo_scope_cache.get(where)
        if cached is not None:
            return cached
        identity = cls._repo_identity(cwd=where)
        scope = hashlib.sha256(identity.encode("utf-8", "ignore")).hexdigest()[:16] if identity else ""
        if len(cls._repo_scope_cache) > 64:
            cls._repo_scope_cache.clear()
        cls._repo_scope_cache[where] = scope
        return scope

    @classmethod
    def scoped_key(cls, cache_type: str, key_text: str, cwd: Optional[str] = None) -> str:
        if (cache_type or "").strip().upper() in cls.REPO_SCOPED_TYPES:
            return f"repo:{cls._repo_scope(cwd=cwd)}|{key_text}"
        return key_text

    @classmethod
    def hash_key(cls, key_text: str) -> str:
        """Returns lowercase SHA-256 hash of normalized text."""
        norm = " ".join((key_text or "").strip().split())
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    @classmethod
    def get(
        cls,
        cache_type: str,
        key_text: str,
        timeout: Optional[float] = None,
        lic_key: Optional[str] = None,
    ) -> Optional[str]:
        """
        Queries Shared Team Cache for compiled S-Expression or AST Skeleton.
        Returns cached value string or None if miss/disabled/timed out/in cooldown.
        """
        if not cls._consent_allowed(cache_type):
            return None
        cloud_url = cls._get_cloud_url()
        if cls._is_in_cooldown(cloud_url):
            return None
        if not lic_key:
            is_team, resolved_key = cls._is_team_tier()
            if not is_team:
                return None
            lic_key = resolved_key
        if not cache_type or not key_text:
            return None

        norm_type = cache_type.strip().upper()
        if norm_type not in cls.ALLOWED_CACHE_TYPES:
            return None

        h = cls.hash_key(cls.scoped_key(norm_type, key_text))
        miss_key = (norm_type, h, lic_key or "")
        now = time.time()
        prefetched = cls._prefetch_cache.get(miss_key)
        if prefetched is not None:
            expires_at, value = prefetched
            if expires_at > now:
                return value
            cls._prefetch_cache.pop(miss_key, None)
        if cls._miss_cache.get(miss_key, 0.0) > now:
            return None
        endpoint = f"{cloud_url}/api/team/cache?type={urllib.parse.quote(norm_type)}&hash={h}"

        req = urllib.request.Request(
            endpoint,
            headers={
                "Authorization": f"Bearer {lic_key}",
                "User-Agent": "TokenSafe-TeamCache/1.0"
            }
        )

        eff_timeout = cls.DEFAULT_TIMEOUT if timeout is None else max(0.05, float(timeout))
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=shared_ssl_context()) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read(1_048_576).decode("utf-8"))
                    val = data.get("value") or data.get("cached_value")
                    cls._clear_cooldown(cloud_url)
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    if data.get("hit") and val:
                        cls._miss_cache.pop(miss_key, None)
                        cls._record_metric(norm_type, True, elapsed_ms, len(str(val).encode("utf-8")))
                        return val
                    cls._record_metric(norm_type, False, elapsed_ms, 0)
                    if len(cls._miss_cache) > 512:
                        cls._miss_cache.clear()
                    cls._miss_cache[miss_key] = now + cls._MISS_TTL_SEC
        except urllib.error.HTTPError as he:
            # Trip circuit breaker on auth rejection or server 5xx outage
            if he.code in (401, 403) or he.code >= 500:
                cls._trip_cooldown(cloud_url)
            return None
        except Exception:
            # Circuit-break offline/unreachable cloud calls so misses don't stall repeated prompts
            cls._trip_cooldown(cloud_url)
            return None

        return None

    @classmethod
    def get_many(
        cls,
        lookups: Sequence[Tuple[str, str]],
        timeout: Optional[float] = None,
        lic_key: Optional[str] = None,
    ) -> Dict[Tuple[str, str], Optional[str]]:
        """Fetches several entries concurrently under ONE shared deadline.

        The prompt hot path used to issue its exact and template lookups one
        after the other, so a slow cloud cost twice the timeout (2.4 s) before
        the prompt could proceed. The batch now shares a single budget: every
        request gets only the time left, so the total wait stays bounded.
        """
        original = list(lookups)
        results: Dict[Tuple[str, str], Optional[str]] = {item: None for item in original}
        if not original:
            return results
        lookups = [item for item in original if cls._consent_allowed(item[0])]
        if not lookups:
            return results
        if not lic_key:
            is_team, resolved_key = cls._is_team_tier()
            if not is_team:
                return results
            lic_key = resolved_key
        eff_timeout = cls.DEFAULT_TIMEOUT if timeout is None else max(0.05, float(timeout))
        deadline = time.monotonic() + eff_timeout

        def _fetch(item: Tuple[str, str]) -> Tuple[Tuple[str, str], Optional[str]]:
            remaining = max(0.05, deadline - time.monotonic())
            return item, cls.get(item[0], item[1], timeout=remaining, lic_key=lic_key)

        if len(lookups) > 1 and not cls._is_in_cooldown(cls._get_cloud_url()):
            batched = cls._prefetch_impl(lookups, timeout=eff_timeout, lic_key=lic_key)
            if batched is not None:
                results.update(batched)
                return results

        with ThreadPoolExecutor(max_workers=min(4, len(lookups))) as pool:
            futures = [pool.submit(_fetch, item) for item in lookups]
            try:
                for future in as_completed(futures, timeout=eff_timeout + 0.05):
                    try:
                        item, value = future.result(timeout=0)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('team_cache', _ts_exc)
                        continue
                    results[item] = value
            except Exception as _ts_exc:
                _ts_record_swallowed('team_cache', _ts_exc)
        return results

    @classmethod
    def _record_metric(cls, cache_type: str, hit: bool, latency_ms: float, byte_count: int) -> None:
        norm_type = (cache_type or "").strip().upper()
        if not norm_type:
            return
        with cls._metrics_lock:
            row = cls._metrics.setdefault(norm_type, {
                "gets": 0, "hits": 0, "misses": 0, "bytes": 0,
                "latency_ms_total": 0.0, "latency_ms_max": 0.0,
            })
            row["gets"] += 1
            if hit:
                row["hits"] += 1
                row["bytes"] += max(0, int(byte_count))
            else:
                row["misses"] += 1
            if latency_ms > 0:
                row["latency_ms_total"] += latency_ms
                row["latency_ms_max"] = max(row["latency_ms_max"], latency_ms)

    @classmethod
    def metrics_snapshot(cls) -> Dict[str, Dict[str, float]]:
        with cls._metrics_lock:
            return {name: dict(row) for name, row in cls._metrics.items()}

    @classmethod
    def report_metrics(cls, force: bool = False, timeout: Optional[float] = None,
                       lic_key: Optional[str] = None) -> bool:
        """Posts accumulated per-type counters to the cloud (dashboard §7.8)."""
        if not cls._consent_allowed():
            return False
        now = time.time()
        if not force and now - cls._metrics_reported_at < cls._METRICS_MIN_INTERVAL_SEC:
            return False
        with cls._metrics_lock:
            snapshot = {name: dict(row) for name, row in cls._metrics.items()}
        if not snapshot:
            cls._metrics_reported_at = now
            return False
        if not lic_key:
            is_team, resolved_key = cls._is_team_tier()
            if not is_team:
                return False
            lic_key = resolved_key
        cloud_url = cls._get_cloud_url()
        if cls._is_in_cooldown(cloud_url):
            return False
        samples = []
        for cache_type, row in snapshot.items():
            samples.append({
                "type": cache_type,
                "gets": int(row.get("gets", 0)),
                "hits": int(row.get("hits", 0)),
                "misses": int(row.get("misses", 0)),
                "bytes": int(row.get("bytes", 0)),
                "latency_ms_total": int(row.get("latency_ms_total", 0)),
                "latency_ms_max": int(row.get("latency_ms_max", 0)),
            })
        req = urllib.request.Request(
            f"{cloud_url}/api/team/cache/metrics",
            data=json.dumps({"samples": samples}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {lic_key}",
                "Content-Type": "application/json",
                "User-Agent": "TokenSafe-TeamCache/1.0",
            },
        )
        eff_timeout = cls.DEFAULT_TIMEOUT if timeout is None else max(0.05, float(timeout))
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=shared_ssl_context()) as resp:
                if resp.status != 200:
                    return False
        except urllib.error.HTTPError as he:
            if he.code in (401, 403) or he.code >= 500:
                cls._trip_cooldown(cloud_url)
            return False
        except Exception:
            return False
        # Subtract exactly what was sent: a concurrent get() may have added to
        # the counters while the request was in flight.
        with cls._metrics_lock:
            for cache_type, row in snapshot.items():
                current = cls._metrics.get(cache_type)
                if current is None:
                    continue
                for key in ("gets", "hits", "misses", "bytes"):
                    current[key] = max(0, current[key] - row[key])
                for key in ("latency_ms_total", "latency_ms_max"):
                    current[key] = max(0.0, current[key] - row[key])
                if not current["gets"] and not current["bytes"]:
                    cls._metrics.pop(cache_type, None)
        cls._metrics_reported_at = now
        return True

    @classmethod
    def team_dashboard(cls, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Returns /api/team/cache/stats for the panel, or an offline marker."""
        if not cls._consent_allowed():
            return {"available": False, "reason": "team cache consent not granted"}
        is_team, lic_key = cls._is_team_tier()
        if not is_team:
            return {"available": False, "reason": "team license required"}
        cloud_url = cls._get_cloud_url()
        if cls._is_in_cooldown(cloud_url):
            return {"available": False, "reason": "cloud unreachable (cooldown)"}
        req = urllib.request.Request(
            f"{cloud_url}/api/team/cache/stats",
            headers={"Authorization": f"Bearer {lic_key}", "User-Agent": "TokenSafe-TeamCache/1.0"},
        )
        eff_timeout = max(1.0, float(timeout if timeout is not None else cls.DEFAULT_TIMEOUT))
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=shared_ssl_context()) as resp:
                if resp.status != 200:
                    return {"available": False, "reason": f"HTTP {resp.status}"}
                data = json.loads(resp.read(1_048_576).decode("utf-8"))
        except Exception as exc:
            return {"available": False, "reason": str(exc)[:160]}
        if not isinstance(data, dict):
            return {"available": False, "reason": "unexpected response"}
        data["available"] = True
        return data

    @classmethod
    def _prefetch_impl(
        cls,
        lookups: Sequence[Tuple[str, str]],
        timeout: Optional[float] = None,
        lic_key: Optional[str] = None,
    ) -> Optional[Dict[Tuple[str, str], Optional[str]]]:
        """One batch lookup for up to 20 keys.

        Returns None when the server cannot answer the batch endpoint (an older
        cloud without /api/team/cache/lookup, or a transport failure): the
        caller falls back to per-key requests under its own budget.
        """
        results: Dict[Tuple[str, str], Optional[str]] = {item: None for item in lookups}
        if not lookups:
            return results
        lookups = [item for item in lookups if cls._consent_allowed(item[0])]
        results = {item: None for item in lookups}
        if not lookups:
            return results
        cloud_url = cls._get_cloud_url()

        wire = []
        wanted: List[Tuple[Tuple[str, str], str, str]] = []
        for cache_type, key_text in lookups[:20]:
            norm_type = (cache_type or "").strip().upper()
            if norm_type not in cls.ALLOWED_CACHE_TYPES or not key_text:
                continue
            h = cls.hash_key(cls.scoped_key(norm_type, key_text))
            wire.append({"type": norm_type, "hash": h})
            wanted.append(((cache_type, key_text), norm_type, h))
        if not wire:
            return results

        req = urllib.request.Request(
            f"{cloud_url}/api/team/cache/lookup",
            data=json.dumps({"lookups": wire}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {lic_key}",
                "Content-Type": "application/json",
                "User-Agent": "TokenSafe-TeamCache/1.0",
            },
        )
        eff_timeout = cls.DEFAULT_TIMEOUT if timeout is None else max(0.05, float(timeout))
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=shared_ssl_context()) as resp:
                if resp.status != 200:
                    return None
                data = json.loads(resp.read(1_048_576).decode("utf-8"))
        except urllib.error.HTTPError as he:
            if he.code in (404, 405):
                # Old cloud without the batch endpoint: per-key requests still work.
                return None
            if he.code in (401, 403) or he.code >= 500:
                cls._trip_cooldown(cloud_url)
            return None
        except Exception:
            cls._trip_cooldown(cloud_url)
            return None

        cls._clear_cooldown(cloud_url)
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return None
        now = time.time()
        expires_at = now + cls._PREFETCH_TTL_SEC
        if len(cls._prefetch_cache) > 256:
            cls._prefetch_cache.clear()
        per_key_ms = (time.monotonic() - started) * 1000.0 / max(1, len(wire))
        for (original, norm_type, h), entry in zip(wanted, entries):
            if not isinstance(entry, dict) or not entry.get("hit"):
                cls._record_metric(norm_type, False, per_key_ms, 0)
                continue
            value = entry.get("value") or entry.get("cached_value")
            if not isinstance(value, str) or not value:
                cls._record_metric(norm_type, False, per_key_ms, 0)
                continue
            cls._record_metric(norm_type, True, per_key_ms, len(value.encode("utf-8")))
            cls._prefetch_cache[(norm_type, h, lic_key or "")] = (expires_at, value)
            results[original] = value
        return results

    @classmethod
    def prefetch(
        cls,
        lookups: Sequence[Tuple[str, str]],
        timeout: Optional[float] = None,
        lic_key: Optional[str] = None,
    ) -> Dict[Tuple[str, str], Optional[str]]:
        """Bulk-prefetches cache entries; hits are also cached locally for get()."""
        original = list(lookups)
        results: Dict[Tuple[str, str], Optional[str]] = {item: None for item in original}
        allowed = [item for item in original if cls._consent_allowed(item[0])]
        if not allowed:
            return results
        if not lic_key:
            is_team, resolved_key = cls._is_team_tier()
            if not is_team:
                return results
            lic_key = resolved_key
        batched = cls._prefetch_impl(allowed, timeout=timeout, lic_key=lic_key)
        if batched is not None:
            results.update(batched)
        return results

    @classmethod
    def put(
        cls,
        cache_type: str,
        key_text: str,
        value: str,
        tokens_saved: int = 0,
        lic_key: Optional[str] = None,
    ) -> None:
        """
        Asynchronously broadcasts a freshly compiled distillation or skeleton to the Team Cache.
        Runs in a detached daemon thread so developer workflows never wait on network I/O.
        """
        if not cls._consent_allowed(cache_type):
            return
        cloud_url = cls._get_cloud_url()
        if cls._is_in_cooldown(cloud_url, "put"):
            return
        if not lic_key:
            is_team, resolved_key = cls._is_team_tier()
            if not is_team:
                return
            lic_key = resolved_key
        if not cache_type or not key_text or not value:
            return

        norm_type = cache_type.strip().upper()
        if norm_type not in cls.ALLOWED_CACHE_TYPES:
            return
        # Team policy (audit §7.7): a repo may restrict which types it shares.
        try:
            from tokensafe.team_policy import TeamPolicy
            if not TeamPolicy.is_sync_allowed(norm_type):
                return
        except Exception as _ts_exc:
            _ts_record_swallowed('team_cache', _ts_exc)

        # Hard bounded payload (256 KiB of UTF-8, not 256k characters: the server
        # counts bytes and a non-ASCII value used to pass here and 413 there).
        if len(value.encode("utf-8", "ignore")) > 262_144:
            return

        # Fail closed: an entry the scrubber could not inspect must never leave
        # the machine. A redactor bug (or a missing import) used to leave the
        # raw value in `safe_value` and upload it unscrubbed.
        try:
            from tokensafe.secret_redactor import SecretRedactor
            safe_value, _, _ = SecretRedactor.redact_text(value)
        except Exception:
            return

        if len(safe_value) > 262_144:
            return

        h = cls.hash_key(cls.scoped_key(norm_type, key_text))

        payload = {
            "type": norm_type,
            "hash": h,
            "value": safe_value,
            "tokens_saved": max(0, int(tokens_saved or 0)),
        }
        # Durable outbox first: one long-lived flusher batches many puts into a
        # single request instead of opening a connection per put.
        try:
            from tokensafe.team_outbox import enqueue, ensure_flusher
            if enqueue(payload):
                ensure_flusher()
                return
        except Exception as _ts_exc:
            _ts_record_swallowed('team_cache', _ts_exc)

        def _worker():
            worker_payload = dict(payload)
            worker_payload["license_key"] = lic_key
            # Ed25519 provenance: the server verifies the signature against the
            # public key this member registered, so a shared entry says who
            # wrote it. Unsigned fallback keeps older clouds working.
            try:
                from tokensafe.team_signing import TeamSigning
                worker_payload.update(TeamSigning.sign_entry(
                    cloud_url, lic_key, norm_type, h, safe_value, worker_payload["tokens_saved"]))
            except Exception as _ts_exc:
                _ts_record_swallowed('team_cache', _ts_exc)
            endpoint = f"{cloud_url}/api/team/cache"
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(worker_payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {lic_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "TokenSafe-TeamCache/1.0"
                }
            )
            try:
                with urllib.request.urlopen(req, timeout=1.5, context=shared_ssl_context()):
                    cls._clear_cooldown(cloud_url, "put")
            except urllib.error.HTTPError as he:
                if he.code in (401, 403) or he.code >= 500:
                    cls._trip_cooldown(cloud_url, "put")
            except Exception:
                cls._trip_cooldown(cloud_url, "put")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

    @classmethod
    def list_entries(
        cls,
        cache_type: str,
        limit: int = 10,
        timeout: Optional[float] = None,
        lic_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Queries Shared Team Cache for recent entries of a specific type (e.g. TEAM_MISTAKE)."""
        if not cls._consent_allowed(cache_type):
            return []
        cloud_url = cls._get_cloud_url()
        if cls._is_in_cooldown(cloud_url):
            return []
        if not lic_key:
            is_team, resolved_key = cls._is_team_tier()
            if not is_team:
                return []
            lic_key = resolved_key
        if not cache_type:
            return []

        norm_type = cache_type.strip().upper()
        if norm_type not in cls.ALLOWED_CACHE_TYPES:
            return []

        endpoint = f"{cloud_url}/api/team/cache/list?type={urllib.parse.quote(norm_type)}&limit={max(1, min(50, limit))}"
        req = urllib.request.Request(
            endpoint,
            headers={
                "Authorization": f"Bearer {lic_key}",
                "User-Agent": "TokenSafe-TeamCache/1.0"
            }
        )
        eff_timeout = cls.DEFAULT_TIMEOUT if timeout is None else max(0.05, float(timeout))
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=shared_ssl_context()) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read(1_048_576).decode("utf-8"))
                    cls._clear_cooldown(cloud_url)
                    return data.get("entries") or []
        except urllib.error.HTTPError as he:
            if he.code in (401, 403) or he.code >= 500:
                cls._trip_cooldown(cloud_url)
            return []
        except Exception:
            cls._trip_cooldown(cloud_url)
            return []
        return []

    @classmethod
    def get_stats(cls) -> Dict[str, Any]:
        """Retrieves team cache hit rates and token savings metrics."""
        if not cls._consent_allowed():
            return {"active": False, "reason": "Team Cloud is not enabled for this device"}
        is_team, lic_key = cls._is_team_tier()
        if not is_team:
            return {"active": False, "reason": "Requires active TokenSafe Team subscription"}

        endpoint = f"{cls._get_cloud_url()}/api/team/cache/stats"
        req = urllib.request.Request(
            endpoint,
            headers={"Authorization": f"Bearer {lic_key}", "User-Agent": "TokenSafe-TeamCache/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=max(2.5, cls.DEFAULT_TIMEOUT), context=shared_ssl_context()) as resp:
                if resp.status == 200:
                    res = json.loads(resp.read().decode("utf-8"))
                    res.setdefault("total_entries", res.get("entries", 0))
                    res.setdefault("total_hits", res.get("hits", 0))
                    res["active"] = True
                    return res
        except Exception as e:
            return {"active": True, "error": str(e)}

        return {"active": True, "total_entries": 0, "total_hits": 0}
