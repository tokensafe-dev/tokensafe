"""
TokenSafe Subagent Firewall: Cross-Agent Deduplication Cache.
Detects redundant file inspection across parent-subagent workflows and swarms.
If an agent or subagent requests a file already ingested within the session,
serves cached AST representation and suppresses quadratic token waste.

Persistent layer: entries are additionally keyed by the FILE'S CONTENT HASH
(sha256), so a cache hit survives (a) session restarts and (b) `git checkout`
mtime resets — content is the only truth. A hash mismatch (real edit) invalidates.
"""

import os
import time
import sqlite3
import hashlib
import threading
from collections import OrderedDict
from typing import Tuple, Optional, Dict, Any
from tokensafe.metrics import MetricsTracker
from tokensafe.tokenizer import count_tokens

_HASH_MEMO_MAX = 512
_HASH_MEMO: "OrderedDict[tuple, str]" = OrderedDict()
_HASH_MEMO_LOCK = threading.Lock()


class AgentFirewall:
    """Manages cross-agent shared file cache within and across sessions."""

    _INITIALIZED_DBS = set()
    _MAX_CONTENT_CHARS = 262_144   # refuse to cache >256k-char artifacts
    _PRUNE_INTERVAL = 3600.0       # amortized hourly prune of the persistent layer
    _PRUNE_KEEP = 500
    _last_prune = 0.0
    # Render revision for cached symbol slices (see _cache_symbol): bump when the
    # shape of a slice changes, so unchanged bytes do not serve the old shape.
    _SLICE_REVISION = "r3"
    # Content this process has actually delivered. The cache is keyed by session_id,
    # and host session ids like "mcp:<client>" outlive one process — so a DB hit alone
    # does not mean the caller already has the bytes in context, and saying "reused
    # session read" when it doesn't is how an agent talks itself out of a needed read.
    _EMITTED_IN_PROCESS = set()

    @classmethod
    def _ensure_table(cls, tracker: MetricsTracker):
        """Initializes the subagent cache table once per database path."""
        if tracker.db_path in cls._INITIALIZED_DBS:
            return
        with tracker._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS subagent_file_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    mtime REAL NOT NULL,
                    symbol TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    tokens INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    content_hash TEXT NOT NULL DEFAULT '',
                    UNIQUE(session_id, file_path, symbol)
                );
            """)
            # Migration for pre-hash databases (public export & upgrades).
            try:
                conn.execute("ALTER TABLE subagent_file_cache ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';")
            except sqlite3.OperationalError:
                pass  # column already present
            conn.execute("CREATE INDEX IF NOT EXISTS idx_subagent_cache ON subagent_file_cache(session_id, file_path);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_subagent_hash ON subagent_file_cache(file_path, symbol, content_hash);")
        cls._INITIALIZED_DBS.add(tracker.db_path)

    @staticmethod
    def _cache_symbol(symbol: str) -> str:
        """Namespace the cached slice by its render revision.

        The cache is content-addressed by file bytes, which says nothing about
        the *shape* of the answer: changing how a symbol slice is rendered (the
        v1.3 headers, inlined cross-file declarations) must not serve the old
        shape for unchanged bytes. Bump the revision instead of truncating the
        table, so whole-file skeleton entries stay valid.
        """
        key = (symbol or "").strip()
        return f"{key}#{AgentFirewall._SLICE_REVISION}" if key else ""

    @staticmethod
    def _key_path(file_path: str) -> str:
        """Cache key for a file: its absolute path, never a relative one.

        Two worktrees hold the same relative path with different bytes, so the
        caller must pass the path of the file it actually read (resolved
        against the call's root). Symlinks are kept as spelled: the read path
        keys on the caller's logical path (see workspace_roots.resolve_input_path).
        """
        return os.path.abspath(str(file_path or ""))

    # First lines of a cache-hit payload: a pointer, or content re-delivered
    # under a `[TokenSafe: …]` header (v5.8.0; it used to say "Subagent
    # Firewall" on main-thread reads too).
    _HIT_HEADER_PREFIXES = (
        "// [TokenSafe Subagent Firewall:",
        "// [TokenSafe: Reused session read",
        "// [TokenSafe: Persistent cache",
        "// [TokenSafe: Cached read",
    )

    @staticmethod
    def is_cache_hit_header(text: str) -> bool:
        """True when `text` opens with a cache-hit header."""
        return str(text or "").startswith(AgentFirewall._HIT_HEADER_PREFIXES)

    @staticmethod
    def _file_content_hash(file_path: str) -> str:
        """sha256 of the file's RAW bytes — streamed in 64KB chunks.

        One smart_read_file call asks for this hash several times (delivered
        check, firewall cache, post-read bookkeeping). The digest is memoized
        per file version: (inode, size, mtime_ns, ctime_ns). Any write moves
        ctime, which utime() cannot set back, so a changed file is re-hashed.
        """
        try:
            with open(file_path, "rb") as f:
                st = os.fstat(f.fileno())
                key = (os.path.abspath(file_path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                with _HASH_MEMO_LOCK:
                    hit = _HASH_MEMO.get(key)
                    if hit is not None:
                        _HASH_MEMO.move_to_end(key)
                        return hit
                h = hashlib.sha256()
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
                digest = h.hexdigest()
                # A write that raced the read leaves a different stat: don't memoize it.
                after = os.fstat(f.fileno())
                if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (st.st_size, st.st_mtime_ns, st.st_ctime_ns):
                    with _HASH_MEMO_LOCK:
                        _HASH_MEMO[key] = digest
                        while len(_HASH_MEMO) > _HASH_MEMO_MAX:
                            _HASH_MEMO.popitem(last=False)
                return digest
        except OSError:
            return ""

    @classmethod
    def _maybe_prune(cls, tracker: MetricsTracker):
        """Amortized retention: keeps the persistent layer bounded without a cron."""
        now = time.time()
        if now - cls._last_prune < cls._PRUNE_INTERVAL:
            return
        cls._last_prune = now
        try:
            with tracker._get_connection() as conn:
                conn.execute("""
                    DELETE FROM subagent_file_cache
                    WHERE id NOT IN (
                        SELECT id FROM subagent_file_cache ORDER BY created_at DESC LIMIT ?
                    );
                """, (cls._PRUNE_KEEP,))
        except Exception:
            pass

    @classmethod
    def check_cache(
        cls,
        session_id: str,
        file_path: str,
        symbol: str = "",
        tracker: Optional[MetricsTracker] = None,
        allow_pointer: bool = False,
    ) -> Tuple[bool, Optional[str], int]:
        """
        Two-stage lookup:
        1. In-session entry with unchanged mtime (fast path, unchanged semantics).
        2. Cross-session entry whose content_hash matches the file's CURRENT
           bytes — survives restarts and git-checkout mtime resets; any real
           edit changes the hash and invalidates the entry.
        When allow_pointer=True and hit_scope == 'session' (caller already
        holds this exact content in its active context), returns a compact
        self-healing pointer instead of re-emitting the skeleton body.
        Returns: (is_hit, cached_content_or_none, tokens_saved)
        """
        if not file_path or not os.path.exists(file_path):
            return False, None, 0

        tracker = tracker or MetricsTracker()
        cls._ensure_table(tracker)

        try:
            st = os.stat(file_path)
        except OSError:
            return False, None, 0
        current_mtime = st.st_mtime

        abs_path = cls._key_path(file_path)
        symbol_key = cls._cache_symbol(symbol)
        current_hash = ""

        hit_data = None
        hit_scope = "session"

        def _query():
            nonlocal hit_data, hit_scope, current_hash
            with tracker._get_connection() as conn:
                # Stage 1: in-session lookup; verify content_hash when present so same-second edits never serve stale content
                row = conn.execute("""
                    SELECT id, content, tokens, mtime, hit_count, content_hash
                    FROM subagent_file_cache
                    WHERE session_id = ? AND file_path = ? AND symbol = ?;
                """, (session_id, abs_path, symbol_key)).fetchone()

                if row and row["mtime"] >= current_mtime:
                    stored_hash = row["content_hash"] or ""
                    if stored_hash:
                        if not current_hash:
                            current_hash = cls._file_content_hash(abs_path)
                        if not current_hash or stored_hash == current_hash:
                            hit_data = (row["id"], row["content"], row["tokens"], row["hit_count"] + 1)
                    else:
                        hit_data = (row["id"], row["content"], row["tokens"], row["hit_count"] + 1)
                if hit_data is None:
                    # Only hash the file when we actually need Stage 2 persistent fallback
                    if not current_hash:
                        current_hash = cls._file_content_hash(abs_path)
                    if current_hash:
                        # Stage 2: cross-session, content-hash-validated
                        row2 = conn.execute("""
                            SELECT id, content, tokens, hit_count
                            FROM subagent_file_cache
                            WHERE file_path = ? AND symbol = ? AND content_hash = ?
                            ORDER BY created_at DESC LIMIT 1;
                        """, (abs_path, symbol_key, current_hash)).fetchone()
                        if row2:
                            hit_data = (row2["id"], row2["content"], row2["tokens"], row2["hit_count"] + 1)
                            hit_scope = "persistent"

        try:
            _query()
        except sqlite3.OperationalError:
            cls._INITIALIZED_DBS.discard(tracker.db_path)
            cls._ensure_table(tracker)
            _query()

        if hit_data:
            cache_id, content, tokens, hit_count = hit_data
            try:
                with tracker._get_connection() as conn:
                    conn.execute("UPDATE subagent_file_cache SET hit_count = hit_count + 1 WHERE id = ?;", (cache_id,))
            except Exception:
                pass

            short_hash = current_hash[:8] if current_hash else "cached"
            use_pointer = bool(allow_pointer and hit_scope == "session" and tokens > 60)

            if use_pointer:
                sym_label = f"::{symbol_key}" if symbol_key else ""
                mtime_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(current_mtime))
                payload = (
                    f"// [TokenSafe Subagent Firewall: Pointer Hit for '{os.path.basename(abs_path)}{sym_label}' "
                    f"(unchanged, sha256:{short_hash}, mtime={mtime_iso}, version={st.st_mtime_ns}:{st.st_size}) "
                    f"— reuse the content returned earlier in this session; "
                    f"if you are a fresh subagent or your context was compacted "
                    f"(next prompt: restore card — goal, decisions, pointers), "
                    f"re-read anything it names with force_full=true]\n"
                )
                opt_tokens = count_tokens(payload)
            else:
                emitted_key = (abs_path, symbol_key)
                if hit_scope == "persistent":
                    scope_label = "Persistent cache"
                elif emitted_key in cls._EMITTED_IN_PROCESS:
                    scope_label = "Reused session read"
                else:
                    scope_label = "Cached read (same file, unchanged on disk)"
                cls._EMITTED_IN_PROCESS.add(emitted_key)
                sym_label = f"::{symbol_key}" if symbol_key else ""
                # Static deterministic header (no changing hit counters that bust
                # LLM prefix KV-cache). Not a "Subagent Firewall" line (v5.8.0):
                # the main thread reads this too, and the full content follows.
                header = (
                    f"// [TokenSafe: {scope_label} for "
                    f"'{os.path.basename(abs_path)}{sym_label}' (sha256:{short_hash})]\n"
                )
                payload = header + content
                # Honest accounting: full-content return saves 0 tokens vs raw cached text
                opt_tokens = count_tokens(payload)

            saved = max(0, tokens - opt_tokens)
            try:
                tracker.record_event(
                    session_id=session_id,
                    event_type="SUBAGENT_DEDUP",
                    original_tokens=tokens,
                    optimized_tokens=opt_tokens,
                    details={
                        "target_file": os.path.basename(abs_path),
                        "symbol": symbol_key,
                        "hit_number": hit_count,
                        "scope": hit_scope,
                        "pointer": use_pointer,
                    }
                )
            except Exception:
                pass

            return True, payload, saved

        return False, None, 0

    @classmethod
    def was_delivered(cls, session_id: str, file_path: str, tracker: MetricsTracker = None) -> bool:
        """Cheap read-history probe (no metrics, no hit increments)."""
        if not session_id or not file_path or not os.path.exists(file_path):
            return False
        try:
            tracker = tracker or MetricsTracker()
            cls._ensure_table(tracker)
            with tracker._get_connection() as conn:
                row = conn.execute(
                    "SELECT 1 FROM subagent_file_cache "
                    "WHERE session_id = ? AND file_path = ? LIMIT 1",
                    (session_id, cls._key_path(file_path)),
                ).fetchone()
            return row is not None
        except Exception:
            return False

    @classmethod
    def record_cache(
        cls,
        session_id: str,
        file_path: str,
        content: str,
        symbol: str = "",
        tracker: Optional[MetricsTracker] = None
    ):
        """Caches file read content for subagent reuse in the active session
        AND persistently, keyed by content hash."""
        if not file_path or not content or not os.path.exists(file_path):
            return
        if len(content) > cls._MAX_CONTENT_CHARS:
            return  # refuse to persist oversized artifacts

        tracker = tracker or MetricsTracker()
        cls._ensure_table(tracker)

        try:
            mtime = os.path.getmtime(file_path)
        except OSError:
            mtime = time.time()

        abs_path = cls._key_path(file_path)
        symbol_key = cls._cache_symbol(symbol)
        tokens = count_tokens(content)
        now = int(time.time())
        content_hash = cls._file_content_hash(abs_path)
        # record_cache runs right after the caller received this content, so from here
        # on a hit in this process really is a repeat of what the agent already has.
        cls._EMITTED_IN_PROCESS.add((abs_path, symbol_key))

        def _insert():
            with tracker._get_connection() as conn:
                conn.execute("""
                    INSERT INTO subagent_file_cache (session_id, file_path, mtime, symbol, content, tokens, created_at, hit_count, content_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(session_id, file_path, symbol) DO UPDATE SET
                        mtime = excluded.mtime,
                        content = excluded.content,
                        tokens = excluded.tokens,
                        created_at = excluded.created_at,
                        content_hash = excluded.content_hash;
                """, (session_id, abs_path, mtime, symbol_key, content, tokens, now, content_hash))

        try:
            _insert()
        except sqlite3.OperationalError:
            cls._INITIALIZED_DBS.discard(tracker.db_path)
            cls._ensure_table(tracker)
            _insert()
        cls._maybe_prune(tracker)
