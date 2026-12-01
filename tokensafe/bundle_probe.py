"""Deploy-time bundle probe: fetch a live entry, follow its hashed chunks, check strings.

Verifying a Vite/Bunny deploy by hand costs four shell calls plus ad-hoc regex
work (entry -> chunk hash -> chunk -> grep). `probe_bundle` does the same in one
call and answers with a found/missing table, so a stale CDN cache is visible
without a second round trip.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from tokensafe.web_reader import WebReader

_MAX_CHUNKS = 20
_DEFAULT_TIMEOUT_MS = 6000
_MAX_TIMEOUT_MS = 15000
_ASSET_RE = re.compile(
    r"""<\s*(?:script|link)\b[^>]*?(?:src|href)\s*=\s*["']([^"']+)["'][^>]*>""",
    re.IGNORECASE,
)


def _decode(body: bytes, headers: Dict[str, str]) -> str:
    charset = "utf-8"
    content_type = headers.get("content-type", "")
    if "charset=" in content_type:
        charset = content_type.split("charset=")[-1].split(";")[0].strip() or "utf-8"
    return body.decode(charset, errors="replace")


def _find(needle: str, text: str) -> List[Dict[str, Any]]:
    count = 0
    first_line = 0
    for line_no, line in enumerate(text.splitlines(), 1):
        hits = line.count(needle)
        if hits:
            count += hits
            if not first_line:
                first_line = line_no
    if not count:
        return []
    return [{"line": first_line, "count": count}]


def _asset_urls(entry_url: str, entry_text: str, chunks: Optional[List[str]]) -> List[str]:
    urls: List[str] = []
    if chunks:
        candidates = [str(c).strip() for c in chunks if str(c or "").strip()]
    else:
        candidates = [m.group(1).strip() for m in _ASSET_RE.finditer(entry_text)]
    for raw in candidates:
        if raw.startswith(("data:", "#", "mailto:", "javascript:")):
            continue
        url = urljoin(entry_url, raw)
        if urlparse(url).scheme not in ("http", "https"):
            continue
        if url == entry_url or url in urls:
            continue
        urls.append(url)
    return urls[:_MAX_CHUNKS]


def probe_bundle(
    url: str,
    expect: Optional[List[str]] = None,
    reject: Optional[List[str]] = None,
    chunks: Optional[List[str]] = None,
    timeout_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetches `url`, its hashed chunks, and reports expect/reject string checks."""
    start = time.monotonic()
    target = str(url or "").strip()
    expect = [str(s) for s in (expect or []) if str(s or "")]
    reject = [str(s) for s in (reject or []) if str(s or "")]
    try:
        budget_ms = int(timeout_ms if timeout_ms is not None else _DEFAULT_TIMEOUT_MS)
    except (TypeError, ValueError):
        budget_ms = _DEFAULT_TIMEOUT_MS
    budget_ms = max(500, min(_MAX_TIMEOUT_MS, budget_ms))
    deadline = start + budget_ms / 1000.0

    result: Dict[str, Any] = {
        "url": target,
        "ok": False,
        "entry": None,
        "chunks": [],
        "checks": [],
        "missing": [],
        "unexpected": [],
        "coverage": {"fetched": 0, "failed": 0, "requested": 0, "timed_out": False},
        "elapsed_ms": 0,
        "markdown": "",
    }
    if not target:
        result["error"] = "url is required"
        result["markdown"] = "Bundle probe failed: url is required."
        return result

    def _remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    status, body, headers, err = WebReader.fetch_raw(
        target, timeout=max(0.5, min(3.0, _remaining())), accept="text/html,application/xhtml+xml,*/*"
    )
    result["coverage"]["requested"] = 1
    if err or status is None or status >= 400:
        result["coverage"]["failed"] = 1
        result["entry"] = {"url": target, "status": status, "bytes": len(body), "error": err or f"HTTP {status}"}
        result["missing"] = expect
        result["checks"] = [
            {"kind": "expect", "string": s, "found": False, "locations": []} for s in expect
        ] + [
            {"kind": "reject", "string": s, "found": False, "locations": []} for s in reject
        ]
        result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
        result["markdown"] = _render(result)
        return result

    result["coverage"]["fetched"] = 1
    entry_text = _decode(body, headers)
    result["entry"] = {"url": target, "status": status, "bytes": len(body)}

    asset_urls = _asset_urls(target, entry_text, chunks)
    result["coverage"]["requested"] += len(asset_urls)
    for asset_url in asset_urls:
        if _remaining() <= 0:
            result["coverage"]["timed_out"] = True
            result["chunks"].append({"url": asset_url, "status": None, "bytes": 0, "error": "probe budget exhausted"})
            result["coverage"]["failed"] += 1
            continue
        a_status, a_body, a_headers, a_err = WebReader.fetch_raw(
            asset_url, timeout=max(0.5, min(3.0, _remaining())), accept="*/*"
        )
        if a_err or a_status is None or a_status >= 400:
            result["coverage"]["failed"] += 1
            result["chunks"].append({
                "url": asset_url,
                "status": a_status,
                "bytes": len(a_body),
                "error": a_err or f"HTTP {a_status}",
            })
            continue
        result["coverage"]["fetched"] += 1
        result["chunks"].append({"url": asset_url, "status": a_status, "bytes": len(a_body)})
        entry_text += "\n" + _decode(a_body, a_headers)

    checks: List[Dict[str, Any]] = []
    for needle in expect:
        locations = _find(needle, entry_text)
        checks.append({"kind": "expect", "string": needle, "found": bool(locations), "locations": locations})
        if not locations:
            result["missing"].append(needle)
    for needle in reject:
        locations = _find(needle, entry_text)
        checks.append({"kind": "reject", "string": needle, "found": bool(locations), "locations": locations})
        if locations:
            result["unexpected"].append(needle)
    result["checks"] = checks
    result["ok"] = (
        not result["missing"]
        and not result["unexpected"]
        and result["coverage"]["failed"] == 0
        and not result["coverage"]["timed_out"]
    )
    result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
    result["markdown"] = _render(result)
    return result


def _render(result: Dict[str, Any]) -> str:
    state = "OK" if result.get("ok") else "FAIL"
    entry = result.get("entry") or {}
    lines = [
        f"### Bundle probe: {result.get('url')} — {state}",
        (
            f"_entry: HTTP {entry.get('status')} · {entry.get('bytes', 0):,} B · "
            f"{len(result.get('chunks', []))} chunk(s) · {result.get('elapsed_ms', 0)} ms_"
        ),
    ]
    if entry.get("error"):
        lines.append(f"_entry error: {entry['error']}_")
    for chunk in result.get("chunks", []):
        note = chunk.get("error") or f"HTTP {chunk.get('status')}"
        lines.append(f"- chunk `{chunk.get('url')}`: {note}, {chunk.get('bytes', 0):,} B")
    if result.get("checks"):
        lines.append("")
        lines.append("| check | kind | found | location |")
        lines.append("|---|---|---|---|")
        for check in result["checks"]:
            locations = check.get("locations") or []
            where = (
                f"line {locations[0]['line']} ({locations[0]['count']}x)" if locations else "—"
            )
            lines.append(
                f"| `{check['string']}` | {check['kind']} | {'yes' if check['found'] else 'NO'} | {where} |"
            )
    if result.get("missing"):
        lines.append("")
        lines.append(f"_missing: {', '.join(f'`{s}`' for s in result['missing'])}_")
    if result.get("unexpected"):
        lines.append(f"_rejected strings present: {', '.join(f'`{s}`' for s in result['unexpected'])}_")
    return "\n".join(lines)
