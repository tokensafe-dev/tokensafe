"""
TokenSafe Web Page Reader & HTML-to-Markdown Compactor (v3.3.0).

Fetches web pages (documentation, API references, articles) and strips clutter:
- Strips <script>, <style>, <nav>, <footer>, <header>, <aside>, <svg>, <form>, <noscript>
- Converts content into clean, readable Markdown
- Protects against SSRF / local address probing
- Stashes full raw HTML in TokenSafe reversible stash if content is large.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import math
import socket
import ipaddress
import urllib.request
import urllib.parse
import urllib.error
import http.client
import sqlite3
import time
import hashlib
import threading
from collections import OrderedDict
from html.parser import HTMLParser
from typing import Tuple, Optional, Dict, Any, List

from tokensafe.stash import stash_block
from tokensafe.paths import resolve_data_dir


class _HTMLToMarkdownParser(HTMLParser):
    """Pure-Python zero-dependency HTML to clean Markdown extractor."""

    IGNORE_TAGS = {
        "script", "style", "nav", "footer", "header", "aside",
        "svg", "form", "noscript", "iframe", "object", "embed", "canvas"
    }

    BLOCK_TAGS = {"p", "div", "section", "article", "blockquote", "tr"}
    HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr"
    }

    def __init__(self):
        super().__init__()
        self._ignore_stack: List[str] = []
        self._pieces: List[str] = []
        self._in_pre = False
        self._in_code = False
        self._current_link: Optional[str] = None
        self._link_text: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        tag_lower = tag.lower()
        if self._ignore_stack:
            if tag_lower not in self.VOID_TAGS:
                self._ignore_stack.append(tag_lower)
            return
        if tag_lower in self.IGNORE_TAGS:
            if tag_lower not in self.VOID_TAGS:
                self._ignore_stack.append(tag_lower)
            return

        attr_dict = {k.lower(): (v or "") for k, v in attrs}

        # Filter out common ad/nav/cookie banner classes/ids
        cls_and_id = (attr_dict.get("class", "") + " " + attr_dict.get("id", "")).lower()
        if any(w in cls_and_id for w in ("cookie", "banner", "advertisement", "sidebar", "nav-menu")):
            if tag_lower not in self.VOID_TAGS:
                self._ignore_stack.append(tag_lower)
            return

        if tag_lower in self.HEADING_TAGS:
            level = self.HEADING_TAGS[tag_lower]
            self._pieces.append(f"\n\n{'#' * level} ")
        elif tag_lower in self.BLOCK_TAGS:
            self._pieces.append("\n")
        elif tag_lower == "br":
            self._pieces.append("\n")
        elif tag_lower == "hr":
            self._pieces.append("\n\n---\n\n")
        elif tag_lower in ("pre",):
            self._in_pre = True
            self._pieces.append("\n```\n")
        elif tag_lower in ("code",):
            if not self._in_pre:
                self._in_code = True
                self._pieces.append("`")
        elif tag_lower == "li":
            self._pieces.append("\n- ")
        elif tag_lower == "a":
            href = attr_dict.get("href", "").strip()
            if href and not href.startswith(("javascript:", "mailto:", "#")):
                self._current_link = href
                self._link_text = []

    def handle_endtag(self, tag: str):
        tag_lower = tag.lower()
        if self._ignore_stack:
            if tag_lower in self._ignore_stack:
                while self._ignore_stack:
                    popped = self._ignore_stack.pop()
                    if popped == tag_lower:
                        break
            return

        if tag_lower in self.HEADING_TAGS:
            self._pieces.append("\n\n")
        elif tag_lower in self.BLOCK_TAGS:
            self._pieces.append("\n")
        elif tag_lower == "pre":
            self._in_pre = False
            self._pieces.append("\n```\n")
        elif tag_lower == "code":
            if not self._in_pre and self._in_code:
                self._in_code = False
                self._pieces.append("`")
        elif tag_lower == "a":
            if self._current_link:
                text = "".join(self._link_text).strip()
                if text:
                    self._pieces.append(f"[{text}]({self._current_link})")
                self._current_link = None
                self._link_text = []

    def handle_data(self, data: str):
        if self._ignore_stack:
            return
        if self._current_link is not None:
            self._link_text.append(data)
            return

        if self._in_pre:
            self._pieces.append(data)
        else:
            # Clean up whitespace
            cleaned = re.sub(r"[ \t]+", " ", data)
            self._pieces.append(cleaned)

    def get_markdown(self) -> str:
        raw_text = "".join(self._pieces)
        # Collapse multiple empty lines
        cleaned = re.sub(r"\n{3,}", "\n\n", raw_text).strip()
        return cleaned


_DNS_TIMEOUT_SEC = 3.0


def _getaddrinfo_bounded(host, port, timeout: float = _DNS_TIMEOUT_SEC, **kwargs):
    """socket.getaddrinfo with a deadline (the resolver has none of its own).

    The lookup runs on a daemon thread; past `timeout` the caller gets an
    OSError instead of waiting on a hung resolver.
    """
    box: Dict[str, Any] = {}

    def _run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, port, **kwargs)
        except BaseException as exc:  # handed back to the caller below
            box["error"] = exc

    worker = threading.Thread(target=_run, name="tokensafe-dns", daemon=True)
    worker.start()
    worker.join(max(0.05, float(timeout)))
    if worker.is_alive():
        # gaierror (an OSError): callers that fail closed on an unresolvable
        # host treat a hung resolver the same way.
        raise socket.gaierror(socket.EAI_AGAIN, f"TokenSafe: DNS lookup for {host} exceeded {timeout:.1f}s")
    if "error" in box:
        raise box["error"]
    return box["infos"]


def _read_bounded(resp, max_bytes: int, timeout: float) -> bytes:
    """Reads at most `max_bytes` with an overall deadline.

    urllib's timeout bounds each socket read, not the body: a server that
    trickles a byte at a time kept a read going indefinitely.
    """
    deadline = time.monotonic() + max(0.1, float(timeout))
    chunks: List[bytes] = []
    total = 0
    while total < max_bytes:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"TokenSafe: response body exceeded {timeout:.1f}s")
        chunk = resp.read(min(64 * 1024, max_bytes - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _guarded_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *args, **kwargs):
    """socket.create_connection that refuses non-public addresses at connect time.

    is_safe_url resolves the name once and urllib resolves it again to connect;
    a DNS-rebinding host answers public the first time and 127.0.0.1 / 169.254.x
    the second. Resolving here and connecting to the checked IP closes that gap.
    TLS still verifies the certificate against the hostname (server_hostname is
    the connection's host, not the IP).
    """
    host, port = address[0], address[1]
    infos = _getaddrinfo_bounded(host, port, type=socket.SOCK_STREAM)
    checked = []
    for family, socktype, proto, _canon, sockaddr in infos:
        ip = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        if not WebReader._is_public_ip(ip):
            raise OSError(f"TokenSafe: connection to non-public address {ip} ({host}) blocked")
        checked.append(sockaddr)
    last_err: Optional[BaseException] = None
    for sockaddr in checked:
        try:
            return socket.create_connection((sockaddr[0], port), timeout, source_address)
        except OSError as exc:
            last_err = exc
    raise last_err or OSError(f"TokenSafe: no address for {host}")


def _is_direct_request(req) -> bool:
    """True unless urllib routed the request through a configured proxy."""
    if getattr(req, "_tunnel_host", None):
        return False
    try:
        return (req.host or "").lower() == (urllib.parse.urlsplit(req.full_url).netloc or "").lower()
    except Exception:
        return True


class _GuardedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _guarded_create_connection


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _guarded_create_connection


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        if not _is_direct_request(req):
            return super().http_open(req)
        return self.do_open(_GuardedHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        if not _is_direct_request(req):
            return super().https_open(req)
        return self.do_open(_GuardedHTTPSConnection, req, context=self._context)


def _safe_opener():
    return urllib.request.build_opener(_SafeRedirectHandler, _SafeHTTPHandler, _SafeHTTPSHandler)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Blocks redirect hops that leave the safe-URL zone (public → localhost/DMZ)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not WebReader.is_safe_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "TokenSafe: redirect to a non-public URL blocked", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _parse_line_span(value):
    """Accepts ``"10-40"``, ``"10:40"``, ``"10"`` and returns ``(start, end)``."""
    if value is None:
        return None
    text = str(value).strip().replace(":", "-")
    if not text:
        return None
    parts = [part for part in text.split("-") if part.strip().isdigit()]
    if not parts:
        return None
    try:
        start = int(parts[0])
        end = int(parts[1]) if len(parts) > 1 else start + 120
    except (TypeError, ValueError):
        return None
    return (max(1, start), max(start, end))


def _fit_bytes(text: str, limit: int) -> str:
    """UTF-8 boundary-safe cut so a byte budget never splits a character."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    return raw[: max(0, limit - 40)].decode("utf-8", errors="ignore")


class WebReader:
    """Safely fetches web pages and returns clean Markdown with Local First (L1/L2) + Team Sync (L3) caching."""

    _BLOCKED_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"}
    _SENSITIVE_QUERY_PARAMS = {
        "token", "auth", "key", "signature", "sig", "secret", "credential",
        "session", "access_token", "api_key", "x-amz-signature", "x-amz-credential"
    }

    _TTL_SECONDS = 72 * 3600  # 72 hours
    _MAX_DB_BYTES = 50 * 1024 * 1024  # 50 MB
    _mem_cache: "OrderedDict[str, str]" = OrderedDict()
    _mem_lock = threading.Lock()
    _db_init_done = False
    _db_init_lock = threading.Lock()
    last_tier: str = "live"

    @classmethod
    def sanitize_url(cls, url: str) -> str:
        """Strips userinfo (user:pass@) and sensitive authentication & signature tokens from query strings for clean canonical caching."""
        try:
            parsed = urllib.parse.urlparse(url.strip())
            netloc = parsed.netloc
            if "@" in netloc:
                _, _, netloc = netloc.rpartition("@")
            clean_netloc = netloc.lower()

            qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            cleaned_qs = [
                (k, v) for k, v in qs
                if k.lower() not in cls._SENSITIVE_QUERY_PARAMS and not k.lower().startswith("x-amz-")
            ]
            cleaned_qs.sort(key=lambda x: x[0])
            new_query = urllib.parse.urlencode(cleaned_qs)
            return urllib.parse.urlunparse((
                parsed.scheme.lower(),
                clean_netloc,
                parsed.path,
                parsed.params,
                new_query,
                ""  # drop fragments
            ))
        except Exception:
            return url.strip()

    @classmethod
    def has_auth_or_userinfo(cls, url: str, custom_headers: Optional[Dict[str, str]] = None) -> bool:
        """Checks whether the request carries credentials, auth headers, or userinfo in URL."""
        if custom_headers and any(
            k.lower() in ("authorization", "cookie", "x-api-key")
            for k in custom_headers
        ):
            return True
        try:
            parsed = urllib.parse.urlparse(url.strip())
            if parsed.username or parsed.password or "@" in parsed.netloc:
                return True
            # A credential in the query string (?token=…, presigned S3 URLs) makes
            # the page private. sanitize_url strips it from the cache key, so
            # caching it published the private page under the public URL to the
            # local and team caches, for anyone asking with another or no token.
            for key, _value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
                low = key.lower()
                if low in cls._SENSITIVE_QUERY_PARAMS or low.startswith("x-amz-"):
                    return True
        except Exception:
            return True
        return False

    @classmethod
    def _get_db_path(cls) -> str:
        data_dir = resolve_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        return os.path.join(data_dir, "web_cache.db")

    @classmethod
    def _init_db(cls):
        db_path = cls._get_db_path()
        with cls._db_init_lock:
            if cls._db_init_done == db_path and os.path.exists(db_path):
                return
            try:
                with sqlite3.connect(db_path, timeout=5.0) as conn:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    conn.execute("PRAGMA busy_timeout=5000;")
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS web_cache (
                            url_hash TEXT PRIMARY KEY,
                            canonical_url TEXT NOT NULL,
                            markdown TEXT NOT NULL,
                            fetched_at INTEGER NOT NULL,
                            size_bytes INTEGER NOT NULL,
                            hit_count INTEGER DEFAULT 1
                        );
                    """)
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_cache_fetched ON web_cache(fetched_at);")
                    conn.commit()
                cls._db_init_done = db_path
            except Exception as _ts_exc:
                _ts_record_swallowed('web_reader', _ts_exc)

    @classmethod
    def clear_memory_cache(cls):
        with cls._mem_lock:
            cls._mem_cache.clear()

    @classmethod
    def _maybe_evict_l2(cls, conn: sqlite3.Connection):
        """Maintains 50MB hard storage bound using LRU eviction."""
        try:
            row = conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM web_cache").fetchone()
            total_bytes = int(row[0] or 0) if row else 0
            if total_bytes > cls._MAX_DB_BYTES:
                conn.execute("""
                    DELETE FROM web_cache WHERE url_hash IN (
                        SELECT url_hash FROM web_cache ORDER BY fetched_at ASC LIMIT 100
                    );
                """)
        except Exception as _ts_exc:
            _ts_record_swallowed('web_reader', _ts_exc)

    @classmethod
    def get_cached(
        cls,
        url: str,
        custom_headers: Optional[Dict[str, str]] = None
    ) -> Tuple[Optional[str], str]:
        """
        Queries L1 memory, L2 SQLite, and L3 Team Cache in sequence.
        Returns (content, tier) where tier in ("L1", "L2", "L3") or (None, "miss").
        """
        if cls.has_auth_or_userinfo(url, custom_headers=custom_headers):
            cls.last_tier = "live"
            return None, "miss"
        clean_url = cls.sanitize_url(url)
        url_hash = hashlib.sha256(clean_url.encode("utf-8")).hexdigest()

        # 1. Check L1 Memory
        with cls._mem_lock:
            if url_hash in cls._mem_cache:
                cls._mem_cache.move_to_end(url_hash)
                cls.last_tier = "L1"
                return cls._mem_cache[url_hash], "L1"

        # 2. Check L2 SQLite
        cls._init_db()
        db_path = cls._get_db_path()
        now = int(time.time())
        try:
            with sqlite3.connect(db_path, timeout=5.0) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                row = conn.execute(
                    "SELECT markdown, fetched_at FROM web_cache WHERE url_hash = ?",
                    (url_hash,)
                ).fetchone()
                if row:
                    md, fetched_at = row[0], int(row[1])
                    if now - fetched_at < cls._TTL_SECONDS:
                        conn.execute("UPDATE web_cache SET hit_count = hit_count + 1 WHERE url_hash = ?", (url_hash,))
                        conn.commit()
                        with cls._mem_lock:
                            cls._mem_cache[url_hash] = md
                            if len(cls._mem_cache) > 50:
                                cls._mem_cache.popitem(last=False)
                        cls.last_tier = "L2"
                        return md, "L2"
        except Exception as _ts_exc:
            _ts_record_swallowed('web_reader', _ts_exc)

        # 3. Check L3 Team Sync (Only if request carried no custom auth/cookie headers or userinfo)
        has_auth = cls.has_auth_or_userinfo(url, custom_headers=custom_headers)
        if not has_auth:
            try:
                from tokensafe.team_cache import TeamCache
                team_val = TeamCache.get("WEB_DOCS", clean_url, timeout=0.6)
                if team_val:
                    cls.set_cached(url, team_val, sync_team=False)
                    cls.last_tier = "L3"
                    return team_val, "L3"
            except Exception as _ts_exc:
                _ts_record_swallowed('web_reader', _ts_exc)

        cls.last_tier = "live"
        return None, "miss"

    @classmethod
    def set_cached(cls, url: str, markdown: str, sync_team: bool = True, custom_headers: Optional[Dict[str, str]] = None) -> None:
        """Stores clean Markdown into L1, L2 SQLite, and asynchronously broadcasts to L3 Team Cache."""
        if not url or not markdown:
            return
        if cls.has_auth_or_userinfo(url, custom_headers=custom_headers):
            return
        clean_url = cls.sanitize_url(url)
        url_hash = hashlib.sha256(clean_url.encode("utf-8")).hexdigest()
        now = int(time.time())
        size_bytes = len(markdown.encode("utf-8"))

        # 1. Save L1
        with cls._mem_lock:
            cls._mem_cache[url_hash] = markdown
            cls._mem_cache.move_to_end(url_hash)
            if len(cls._mem_cache) > 50:
                cls._mem_cache.popitem(last=False)

        # 2. Save L2 SQLite
        cls._init_db()
        db_path = cls._get_db_path()
        try:
            with sqlite3.connect(db_path, timeout=5.0) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("""
                    INSERT INTO web_cache (url_hash, canonical_url, markdown, fetched_at, size_bytes, hit_count)
                    VALUES (?, ?, ?, ?, ?, 1)
                    ON CONFLICT(url_hash) DO UPDATE SET
                        markdown = excluded.markdown,
                        fetched_at = excluded.fetched_at,
                        size_bytes = excluded.size_bytes;
                """, (url_hash, clean_url, markdown, now, size_bytes))
                cls._maybe_evict_l2(conn)
                conn.commit()
        except Exception as _ts_exc:
            _ts_record_swallowed('web_reader', _ts_exc)

        # 3. Broadcast to L3 Team Sync
        has_auth = cls.has_auth_or_userinfo(url, custom_headers=custom_headers)
        if sync_team and not has_auth:
            try:
                from tokensafe.team_cache import TeamCache
                est_saved = max(50, len(markdown) // 4)
                TeamCache.put("WEB_DOCS", clean_url, markdown, tokens_saved=est_saved)
            except Exception as _ts_exc:
                _ts_record_swallowed('web_reader', _ts_exc)

    _CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
    _NAT64_NET = ipaddress.ip_network("64:ff9b::/96")

    @classmethod
    def _is_public_ip(cls, ip: ipaddress._BaseAddress) -> bool:
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                return cls._is_public_ip(ip.ipv4_mapped)
            if ip in cls._NAT64_NET:
                embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
                return cls._is_public_ip(embedded)
        if isinstance(ip, ipaddress.IPv4Address) and ip in cls._CGNAT_NET:
            return False
        if not ip.is_global:
            return False
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_unspecified
            or ip.is_multicast
        )

    @classmethod
    def is_safe_url(cls, url: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https"):
                return False
            raw_host = (parsed.hostname or "").lower().rstrip(".")
            if not raw_host or "%" in raw_host:
                return False
            if raw_host in cls._BLOCKED_HOSTS or raw_host.endswith(".local"):
                return False
            # Literal IPs (v4/v6) — exact range checks instead of string prefixes
            try:
                ip = ipaddress.ip_address(raw_host)
                return cls._is_public_ip(ip)
            except ValueError:
                pass  # hostname, not a literal IP
            # DNS SSRF protection: reject hostnames resolving to internal/private IPs
            try:
                infos = _getaddrinfo_bounded(raw_host, None, type=socket.SOCK_STREAM)
                for info in infos:
                    sockaddr = info[4]
                    addr = str(sockaddr[0]).split("%", 1)[0]
                    ip = ipaddress.ip_address(addr)
                    if not cls._is_public_ip(ip):
                        return False
            except socket.gaierror:
                # Fail closed: an unresolvable host is not proven public. The
                # connection itself is re-checked at connect time anyway
                # (_guarded_create_connection), which also defeats DNS rebinding.
                return False
            return True
        except Exception:
            return False

    @classmethod
    def html_to_markdown(cls, html_content: str, url: str = "") -> Tuple[str, bool]:
        """Converts raw HTML string to clean Markdown."""
        parser = _HTMLToMarkdownParser()
        try:
            parser.feed(html_content)
            md = parser.get_markdown()
        except Exception:
            # Basic regex fallback if HTMLParser fails on corrupt tags
            cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html_content, flags=re.DOTALL | re.IGNORECASE)
            cleaned = re.sub(r"<[^>]+>", " ", cleaned)
            md = re.sub(r"\s+", " ", cleaned).strip()

        if len(html_content) > 3000 and len(md) < len(html_content) * 0.7:
            hash8, marker = stash_block(html_content, source=f"web:{url[:60]}")
            header = f"# [TokenSafe Web Extract: {url}]\n\n" if url else ""
            return f"{header}{md}\n\n{marker}", True

        return md, False

    # SSO/login interstitials: a redirected fetch used to cache the login page and
    # share it with the whole team as if it were the requested document.
    _AUTH_URL_RE = re.compile(
        r"(?i)(^|[./_-])(sso|saml|oauth2?|openid|login|signin|sign-in|auth)([./?_-]|$)"
    )
    _PASSWORD_INPUT_RE = re.compile(r"(?i)<input[^>]+type\s*=\s*[\"']?password")

    @classmethod
    def is_auth_wall(cls, requested_url: str, final_url: str, body: str) -> bool:
        """True when the fetched body is an authentication interstitial.

        A password field is decisive. A redirect is suspicious only when the new
        URL is a login endpoint: docs pages legitimately contain "auth" in their
        path, and treating those as walls would break normal reads.
        """
        if cls._PASSWORD_INPUT_RE.search(body or ""):
            return True
        if final_url and final_url != requested_url and cls._AUTH_URL_RE.search(final_url):
            return True
        return False

    @classmethod
    def fetch_url(
        cls,
        url: str,
        timeout: float = 8.0,
        force_refresh: bool = False,
        custom_headers: Optional[Dict[str, str]] = None
    ) -> Tuple[str, bool, Optional[str]]:
        """
        Fetches URL or returns cached Markdown from L1/L2/L3.
        Returns (content_or_error, is_success, opt_error_msg).
        Sets cls.last_tier to "L1", "L2", "L3", or "live".
        """
        if not cls.is_safe_url(url):
            return "", False, f"Refused to fetch potentially unsafe or internal URL: {url}"

        # Check Local First & Team Sync caches unless force_refresh
        if not force_refresh:
            cached_val, tier = cls.get_cached(url, custom_headers=custom_headers)
            if cached_val:
                cls.last_tier = tier
                return cached_val, True, None

        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; TokenSafeBot/3.3; +https://tokensafe.dev)",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        }
        if custom_headers:
            headers.update(custom_headers)

        req = urllib.request.Request(url, headers=headers)

        try:
            _opener = _safe_opener()
            with _opener.open(req, timeout=timeout) as resp:
                status = resp.status
                if status >= 400:
                    return "", False, f"HTTP Error {status}"
                content_type = resp.headers.get("Content-Type", "").lower()
                raw_bytes = _read_bounded(resp, 2 * 1024 * 1024, timeout)  # 2MB max, whole-body deadline
                charset = "utf-8"
                if "charset=" in content_type:
                    charset = content_type.split("charset=")[-1].split(";")[0].strip()

                raw_text = raw_bytes.decode(charset, errors="replace")
                get_final = getattr(resp, "geturl", None)
                # Mocked responses (and some server shims) expose geturl as a
                # non-string; fall back to the requested URL instead of poisoning
                # the cache key with an object's repr.
                candidate = get_final() if callable(get_final) else None
                final_url = candidate.strip() if isinstance(candidate, str) and candidate.strip() else url

            if not cls.is_safe_url(final_url):
                return "", False, f"Refused: redirect left the public URL zone ({final_url})"
            if cls.is_auth_wall(url, final_url, raw_text):
                cls.last_tier = "error"
                return "", False, (
                    "Authentication required: the URL redirected to an SSO/login page. "
                    "Pass credentials/cookies explicitly or read the public mirror; the "
                    "login page was not cached or shared."
                )

            if "text/html" in content_type or "<html" in raw_text.lower():
                md, _ = cls.html_to_markdown(raw_text, url=final_url)
            else:
                md = raw_text

            cls.last_tier = "live"
            # Canonicalize on the final URL: an alias that redirects and the real
            # document then share one cache entry instead of two divergent copies.
            cls.set_cached(final_url, md, sync_team=True, custom_headers=custom_headers)
            return md, True, None
        except Exception as e:
            cls.last_tier = "error"
            return "", False, f"Fetch error: {e}"

    _MAP_MAX_BYTES = 8_800
    _MAP_SKIP_PREFIXES = ("[TokenSafe Web Extract", "[TokenSafe folded:")

    @classmethod
    def _web_sections(cls, markdown: str):
        """Heading/section map of a page body, without TokenSafe's own markers."""
        from tokensafe.ingress_staging import split_sections

        sections = []
        for section in split_sections(markdown):
            title = (section.title or "").strip()
            body = (section.text or "").lstrip()
            if title.startswith(cls._MAP_SKIP_PREFIXES) or body.startswith("[TokenSafe folded:"):
                continue
            sections.append(section)
        return sections

    @classmethod
    def render_map(cls, markdown: str, url: str, budget_bytes: int = _MAP_MAX_BYTES) -> str:
        """Structural map: one line per heading with its line range, plus a jump hint."""
        sections = cls._web_sections(markdown)
        total_lines = markdown.count("\n") + 1
        size = len(markdown.encode("utf-8", errors="replace"))
        header = f"[TokenSafe web map: {url} · {total_lines} lines · {size} B]\n"
        entries = []
        for section in sections:
            if not (section.title or "").strip():
                continue
            label = section.title or " ".join(section.text.split())[:60]
            entries.append(f"L{section.start_line}-{section.end_line} {label}".rstrip())
        if not entries:
            # A page without headings has no map to give: hand back the head of
            # the body plus the way to narrow it, so the caller is not forced
            # into a blind full fetch.
            flat_header = f"[TokenSafe web: {url} · {total_lines} lines · {size} B · no headings]"
            flat_hint = '[jump: same call with lines=A-B or query="<terms>"]'
            room = max(0, budget_bytes - len(flat_header.encode()) - len(flat_hint.encode()) - 60)
            rows = markdown.splitlines()
            kept_rows, used_rows = [], 0
            for row in rows:
                cost = len(row.encode("utf-8", errors="replace")) + 1
                if used_rows + cost > room:
                    break
                kept_rows.append(row)
                used_rows += cost
            tail = f"… +{len(rows) - len(kept_rows)} more lines" if len(kept_rows) < len(rows) else ""
            parts = [flat_header, flat_hint, "\n".join(kept_rows)]
            if tail:
                parts.append(tail)
            return _fit_bytes("\n".join(parts), budget_bytes)
        first = sections[0].title if sections and sections[0].title else ""
        if first:
            hint = (
                f'[jump: same call with section="{first[:40]}" '
                'or lines=A-B or query="<terms>"]'
            )
        else:
            hint = '[jump: same call with lines=A-B or query="<terms>"]'
        body_limit = max(0, budget_bytes - len(header.encode()) - len(hint.encode()) - 60)
        kept, used = [], 0
        for entry in entries:
            cost = len(entry.encode("utf-8", errors="replace")) + 1
            if used + cost > body_limit:
                break
            kept.append(entry)
            used += cost
        omitted = len(entries) - len(kept)
        # The jump hint comes before the body: a truncation may eat entries,
        # never the one line that tells the caller how to narrow the read.
        rows = [header.rstrip("\n"), hint]
        rows.extend(kept)
        if omitted > 0:
            rows.append(f"… +{omitted} more sections (narrow with query= or lines=)")
        if not kept:
            rows.append("[no headings survived the budget: request lines=A-B]")
        return _fit_bytes("\n".join(rows), budget_bytes)

    @classmethod
    def find_section(cls, markdown: str, wanted):
        """Finds a section by index, exact title, title substring, then body substring."""
        sections = cls._web_sections(markdown)
        text = str(wanted or "").strip()
        if not sections or not text:
            return None
        if text.isdigit():
            index = int(text)
            for section in sections:
                if section.index == index:
                    return section
            return None
        lowered = text.lower()
        for section in sections:
            if (section.title or "").strip().lower() == lowered:
                return section
        for section in sections:
            if lowered in (section.title or "").lower():
                return section
        for section in sections:
            if lowered in section.text.lower():
                return section
        return None

    @classmethod
    def rank_sections(cls, markdown: str, query: str, limit: int = 3):
        """BM25-lite ranking over the page's own sections (no index, no extra state)."""
        from tokensafe.transcript_recall import tokenize

        terms = tokenize(query or "")
        sections = cls._web_sections(markdown)
        if not terms or not sections:
            return []
        docs = [tokenize((section.title or "") + "\n" + section.text) for section in sections]
        total = len(docs)
        average = sum(len(doc) for doc in docs) / max(1, total)
        document_freq = {term: sum(1 for doc in docs if term in doc) for term in terms}
        scored = []
        for section, doc in zip(sections, docs):
            norm = 1.2 * (0.25 + 0.75 * (len(doc) / average if average else 1.0))
            score = 0.0
            for term in terms:
                freq = doc.count(term)
                if not freq:
                    continue
                df = document_freq.get(term, 0)
                idf = math.log(1.0 + (total - df + 0.5) / (df + 0.5))
                score += idf * (freq * 2.2) / (freq + norm)
            if score > 0:
                scored.append((score, section))
        scored.sort(key=lambda item: (-item[0], item[1].start_line))
        return [section for _, section in scored[: max(1, limit)]]

    @classmethod
    def read_view(
        cls,
        url: str,
        *,
        force_refresh: bool = False,
        section: Optional[str] = None,
        lines: Optional[str] = None,
        query: Optional[str] = None,
        budget_bytes: int = _MAP_MAX_BYTES,
        timeout: float = 8.0,
    ):
        """Returns ``(text, ok, err)`` for the body, a section, a line range or a query.

        Above the byte budget the answer is a structural map instead of a blind
        head+tail cut: the caller re-calls with ``section``, ``lines`` or ``query``
        and pays for the one section it needs. ``cls.last_view`` records which of
        them answered ("body", "map", "section", "lines", "query").
        """
        content, ok, err = cls.fetch_url(url, timeout=timeout, force_refresh=force_refresh)
        if not ok:
            cls.last_view = "error"
            return content, False, err

        if section:
            found = cls.find_section(content, section)
            cls.last_view = "section"
            if found is None:
                return (
                    f"[TokenSafe: no section matching {section!r}]\n\n"
                    + cls.render_map(content, url, budget_bytes),
                    True,
                    None,
                )
            head = f"[TokenSafe web: {found.title or 'section'} L{found.start_line}-{found.end_line}]\n\n"
            return _fit_bytes(head + found.text, budget_bytes), True, None

        span = _parse_line_span(lines)
        if span is not None:
            cls.last_view = "lines"
            rows = content.splitlines()
            total = len(rows)
            start = max(1, span[0])
            end = min(total, span[1])
            if start > total:
                return f"[TokenSafe: line {start} is past the end ({total} lines)]", True, None
            header = f"[TokenSafe web: {url} L{start}-{end} of {total}]\n\n"
            text = header + "\n".join(rows[start - 1 : end])
            if span[1] > total:
                text += f"\n\n[TokenSafe: requested through L{span[1]}; the page ends at L{total}]"
            return _fit_bytes(text, budget_bytes), True, None

        if query:
            picks = cls.rank_sections(content, query, limit=3)
            cls.last_view = "query"
            if not picks:
                return (
                    f"[TokenSafe: no section matches {query!r}]\n\n"
                    + cls.render_map(content, url, budget_bytes),
                    True,
                    None,
                )
            parts = [f"[TokenSafe web: top {len(picks)} section(s) for {query!r}]"]
            remaining = budget_bytes - len(parts[0].encode("utf-8"))
            for picked in picks:
                block = (
                    f"\n\n## {picked.title or 'section'} (L{picked.start_line}-{picked.end_line})\n"
                    f"{picked.text}"
                )
                cost = len(block.encode("utf-8", errors="replace"))
                if cost > remaining:
                    break
                parts.append(block)
                remaining -= cost
            return _fit_bytes("".join(parts), budget_bytes), True, None

        if len(content.encode("utf-8", errors="replace")) <= budget_bytes:
            cls.last_view = "body"
            return content, True, None
        cls.last_view = "map"
        return cls.render_map(content, url, budget_bytes), True, None

    @classmethod
    def fetch_raw(
        cls,
        url: str,
        timeout: float = 3.0,
        max_bytes: int = 2 * 1024 * 1024,
        accept: str = "*/*",
    ) -> Tuple[Optional[int], bytes, Dict[str, str], Optional[str]]:
        """Fetches exact bytes (no HTML→Markdown, no shared cache).

        Deploy probes need the raw hashed chunk and the HTTP status; `fetch_url`
        exists to hand clean Markdown to a model. The SSRF and redirect guards
        are shared with `fetch_url`.
        Returns (status, body, headers, error).
        """
        if not cls.is_safe_url(url):
            return None, b"", {}, f"Refused to fetch potentially unsafe or internal URL: {url}"
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; TokenSafeProbe/4.13; +https://tokensafe.dev)",
            "Accept": accept,
            "Cache-Control": "no-cache",
        }
        req = urllib.request.Request(url, headers=headers)
        try:
            opener = _safe_opener()
            with opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                raw = _read_bounded(resp, max_bytes + 1, timeout)
                if len(raw) > max_bytes:
                    raw = raw[:max_bytes]
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return status, raw, hdrs, None
        except urllib.error.HTTPError as e:
            body = b""
            try:
                body = e.read(max_bytes)
            except Exception as _ts_exc:
                _ts_record_swallowed('web_reader', _ts_exc)
            return int(getattr(e, "code", 0) or 0), body, {}, f"HTTP Error {getattr(e, 'code', '')}"
        except Exception as e:
            return None, b"", {}, f"Fetch error: {e}"


sanitize_url = WebReader.sanitize_url


def filter_markdown_for_query(markdown: str, query: str, max_tokens: int = 1800) -> str:
    """Rank markdown paragraphs/sections using pure-stdlib BM25 for query-focused reads."""
    import math
    if not markdown or not query or not query.strip():
        return markdown
    from tokensafe.tokenizer import count_tokens
    if count_tokens(markdown) <= max_tokens:
        return markdown
    q_terms = [t for t in re.findall(r"\w{2,}", query.lower(), flags=re.UNICODE)]
    if not q_terms:
        return markdown
    # Split on blank lines OUTSIDE fenced code blocks so code blocks stay intact.
    blocks: List[str] = []
    cur: List[str] = []
    in_fence = False
    for raw_ln in markdown.splitlines():
        if raw_ln.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            cur.append(raw_ln)
        elif not in_fence and not raw_ln.strip():
            if cur:
                blocks.append("\n".join(cur).strip())
                cur = []
        else:
            cur.append(raw_ln)
    if cur:
        blocks.append("\n".join(cur).strip())
    blocks = [b for b in blocks if b]
    docs_tokens = [re.findall(r"\w{2,}", b.lower(), flags=re.UNICODE) for b in blocks]
    n_docs = len(docs_tokens)
    if n_docs <= 2:
        return markdown
    avg_dl = sum(len(d) for d in docs_tokens) / float(max(1, n_docs))
    df: Dict[str, int] = {}
    for toks in docs_tokens:
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    k1, b = 1.5, 0.75
    scored: List[Tuple[float, int, str]] = []
    for idx, (blk, toks) in enumerate(zip(blocks, docs_tokens)):
        dl = len(toks)
        if dl < 2 and not blk.startswith("#"):
            continue
        tf_map: Dict[str, int] = {}
        for t in toks:
            tf_map[t] = tf_map.get(t, 0) + 1
        score = 0.0
        for qt in q_terms:
            tf = tf_map.get(qt, 0)
            if tf == 0:
                continue
            idf = math.log((n_docs - df.get(qt, 0) + 0.5) / (df.get(qt, 0) + 0.5) + 1.0)
            score += idf * ((tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))))
        if blk.startswith("#"):
            score *= 1.2
        if score > 0:
            scored.append((score, idx, blk))
    if not scored:
        return markdown
    scored.sort(key=lambda x: (-x[0], x[1]))
    picked: List[Tuple[int, str]] = []
    used = 0
    for _sc, idx, blk in scored:
        bt = count_tokens(blk)
        if used + bt > max_tokens and picked:
            continue
        picked.append((idx, blk))
        used += bt
        if used >= max_tokens:
            break
    picked.sort(key=lambda x: x[0])
    header = f"[TokenSafe BM25 Query-Focused Web Extract: '{query}' ({len(picked)}/{n_docs} blocks)]"
    return header + "\n\n" + "\n\n".join(p[1] for p in picked)
