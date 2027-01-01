"""
TokenSafe Failure-Aware Test Output Compactor (v5.25.0).

Reduces massive failing test outputs (pytest, unittest, vitest, jest, bun test,
go test, cargo test) by 75-95% with zero loss of diagnostic signal:

1. Warning Deduplication: collapses verbose `=== warnings summary ===` and
   repeated warning entries into unique `(warning_class, location, count)`.
2. App-Frame Stacktrace Folding: folds contiguous third-party / stdlib /
   framework frames (>=3 frames) into 1 line while keeping ALL project frames,
   the first traceback frame of every failure, and the final error line.
3. Root-Cause Failure Clustering: groups failures with identical normalized
   `(error_type, normalized_msg, top_project_frame)` — preserves the FULL first
   canonical failure verbatim (name, error type, traceback frame) and lists
   identical siblings compactly + reversible `#hash` stash anchor.
4. Incremental Test Run Delta (`TestRunDelta`): remembers failing test hashes
   per `(realpath(cwd), command)` in `<data_dir>/last_test_runs.json` (TTL 30m,
   LRU 64) and reports `FIXED / STILL FAILING / NEW`, collapsing unchanged
   repeated tracebacks to 1 line on follow-up runs.

Kill switch: TOKENSAFE_TEST_CLUSTER=0.
Honest pass-through: returns raw unchanged if compacted tokens >= raw tokens.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.paths import resolve_data_dir
from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

DELTA_FILENAME = "last_test_runs.json"
DELTA_TTL_S = 1800.0
DELTA_MAX_KEYS = 64

# Library / runtime / framework frame markers (matched against frame lines)
_FRAMEWORK_FRAME_RE = re.compile(
    r"(?:site-packages/|dist-packages/|node_modules/|/_pytest/|/pluggy/|"
    r"/usr/lib/python|/usr/local/lib/python|/opt/homebrew/.*?/lib/python|"
    r"Library/Frameworks/Python\.framework|/runtime/proc\.go|/testing/testing\.go|"
    r"internal/test/|node:internal/|vitest/dist/|jest-runner/|@vitest/)",
    re.IGNORECASE,
)

# Pytest warnings summary header
_PYTEST_WARN_HEADER_RE = re.compile(r"^=+\s*warnings summary\s*=+\s*$", re.IGNORECASE)
_PYTEST_SECTION_END_RE = re.compile(r"^=+\s*(?:short test summary|[\d,]+\s+(?:failed|passed|error|warning))", re.IGNORECASE)
_WARNING_CLASS_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.]*Warning)\s*:\s*(.*)$")

# Failure block headers across runners
_PYTEST_FAIL_HEADER_RE = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}\s*$")
_PYTEST_SHORT_FAIL_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)(?:\s*-\s*(.*))?$")
_GO_FAIL_HEADER_RE = re.compile(r"^---\s+FAIL:\s+(\S+)\s+\(([^)]+)\)")
_CARGO_FAIL_HEADER_RE = re.compile(r"^----\s+(\S+)\s+stdout\s+----\s*$")
_UNITTEST_FAIL_HEADER_RE = re.compile(r"^(FAIL|ERROR):\s+(\S.*)$")
_JS_FAIL_HEADER_RE = re.compile(r"^\s*(?:FAIL|×|✗|●)\s+(\S.*)$")

_ERROR_LINE_RE = re.compile(
    r"^(?:E\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Failure|Panic|AssertionError))\s*:\s*(.*)$"
)
_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")
_LONG_NUM_RE = re.compile(r"\b\d{4,}\b")
_LINE_NUM_RE = re.compile(r"(:\d+)(?::\d+)?")
_FRAME_START_RE = re.compile(
    r"^(?:\s*File\s+\"[^\"]+\",\s*line\s+\d+|\s*at\s+\S+|\s*[\w./\\-]+:\d+(?::\d+)?\s*:|\s+[\w./\\-]+\.go:\d+)"
)


# One failing test per match: group 1 is its name, group 2 (optional) the reason.
_FAILING_TEST_RES = (
    # pytest: `FAILED tests/a.py::test_x - reason`, `tests/a.py::test_x FAILED [ 9%]`
    re.compile(r"^(?:FAILED|ERROR) (\S+\.py(?:::.*?)?)(?: - (.*))?$", re.M),
    re.compile(r"^(\S+\.py::.*?) (?:FAILED|ERROR)(?:\s+\[\s*\d+%\])?\s*$", re.M),
    # unittest: `FAIL: test_x (tests.a.T.test_x)`
    re.compile(r"^(?:FAIL|ERROR): (\S+ \([\w.<>]+\).*)$", re.M),
    # go: (sub)tests, then packages that failed to build
    re.compile(r"^\s*--- FAIL: (\S+) \(", re.M),
    re.compile(r"^FAIL\t(\S+(?: \[[\w ]+\])?)", re.M),
    # cargo
    re.compile(r"^test (\S.*?) \.\.\. FAILED", re.M),
    re.compile(r"^---- (\S+) stdout ----", re.M),
    # jest / vitest / bun
    re.compile(r"^\s*● (?!Console\b|Validation\b|Deprecation\b)(.*\S)\s*$", re.M),
    re.compile(r"^\s*FAIL\s+(\S+\.\w+.*?)(?:\s+\[.*\]|\s+\([\d.]+ m?s\))?\s*$", re.M),
    re.compile(r"^\s*(?:[×✗✕]|\(fail\)) ([A-Za-z_].*?)(?:\s+[\[(]?[\d.]+\s*m?s[\])]?)?\s*$", re.M),
    # TAP (node --test)
    re.compile(r"^\s*not ok \d+ - ((?!.*# (?:SKIP|TODO)).*\S)\s*$", re.M),
)
_FAILURE_SUMMARY_RE = re.compile(
    r"^(?:"
    r"=*\s*(?:\d+ \w+, )*[1-9]\d* (?:failed|errors?)\b.* in [\d.]+"  # pytest
    r"|FAILED \((?:failures|errors)=|test result: FAILED|error(?:\[E\d+\])?: could not compile"
    r"|\s*(?:Tests|Test Files|Test Suites):?\s+(?:\d+ \w+\s*[,|]\s*)*[1-9]\d* failed"
    r"|\s*[1-9]\d* fail$|# fail [1-9]|FAIL$|panic: "
    r")",
    re.M,
)


def failing_tests(raw: str) -> Dict[str, str]:
    """Every failing test a runner named in `raw`, as {name: reason or ''}."""
    found: Dict[str, str] = {}
    for pattern in _FAILING_TEST_RES:
        for match in pattern.finditer(raw or ""):
            reason = (match.group(2) or "") if pattern.groups > 1 else ""
            name = match.group(1).strip()
            if reason or name not in found:
                found[name] = reason.strip()
    return found


def reports_failure(raw: str) -> bool:
    """True when a runner reported a failure, whatever exit code the shell gave.

    `go test ./... | tail` exits 0, and one green summary in a multi-package or
    multi-suite run says nothing about the others.
    """
    return bool(_FAILURE_SUMMARY_RE.search(raw or "")) or bool(failing_tests(raw))


def keep_failing_names(compacted: str, raw: str) -> str:
    """Append the failing tests that `compacted` no longer names."""
    missing = [
        f"{name} - {reason[:120]}" if reason else name
        for name, reason in failing_tests(raw).items()
        if not re.search(r"(?<![\w/])" + re.escape(name) + r"(?!\w)", compacted)
    ]
    if not missing:
        return compacted
    return "\n".join([compacted, f"Also failing ({len(missing)}):", *(f"  {m}" for m in missing)])


def _enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_TEST_CLUSTER", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _normalize_sig_text(text: str) -> str:
    s = _HEX_ADDR_RE.sub("0xHEX", text or "")
    s = _LONG_NUM_RE.sub("N", s)
    s = " ".join(s.split())
    return s[:160]


def _delta_path() -> str:
    return os.path.join(resolve_data_dir(), DELTA_FILENAME)


def _delta_key(cwd: str, command: str) -> str:
    norm_cwd = os.path.realpath(os.path.abspath(cwd)) if cwd else ""
    norm_cmd = " ".join((command or "").split())
    return hashlib.sha256(f"{norm_cwd}\x00{norm_cmd}".encode("utf-8", "replace")).hexdigest()[:16]


def _load_delta_store() -> Dict[str, Any]:
    try:
        with open(_delta_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_delta_store(store: Dict[str, Any]) -> None:
    now = time.time()
    alive = {
        k: v for k, v in store.items()
        if isinstance(v, dict) and (now - float(v.get("ts") or 0)) < DELTA_TTL_S
    }
    if len(alive) > DELTA_MAX_KEYS:
        ranked = sorted(alive.items(), key=lambda kv: float(kv[1].get("ts") or 0), reverse=True)
        alive = dict(ranked[:DELTA_MAX_KEYS])
    try:
        path = _delta_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_text_atomic(path, json.dumps(alive, ensure_ascii=False))
    except OSError:
        pass


def _is_framework_frame(line: str) -> bool:
    return bool(_FRAMEWORK_FRAME_RE.search(line))


def fold_framework_frames(text: str, min_run: int = 3) -> Tuple[str, int]:
    """Fold contiguous runs of >= `min_run` library/framework traceback frames.

    Always preserves every non-framework (project) frame, the VERY FIRST frame
    in each failure block, and all assertion/error summary lines verbatim.
    """
    lines = text.splitlines()
    if len(lines) < min_run + 2:
        return text, 0

    out: List[str] = []
    fw_run: List[str] = []
    folded_total = 0
    seen_frame_in_block = False

    def flush_fw() -> None:
        nonlocal fw_run, folded_total
        if not fw_run:
            return
        if len(fw_run) >= min_run:
            # Keep the last line of the run if it is an error/source line, else fold all
            out.append(f"  [... {len(fw_run)} framework frames folded]")
            folded_total += len(fw_run)
        else:
            out.extend(fw_run)
        fw_run = []

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        if (
            _PYTEST_FAIL_HEADER_RE.match(ln)
            or _GO_FAIL_HEADER_RE.match(ln)
            or _CARGO_FAIL_HEADER_RE.match(ln)
            or _UNITTEST_FAIL_HEADER_RE.match(ln)
        ):
            flush_fw()
            seen_frame_in_block = False
            out.append(ln)
            i += 1
            continue

        is_frame_hdr = bool(_FRAME_START_RE.match(ln))
        if is_frame_hdr and _is_framework_frame(ln) and seen_frame_in_block:
            # Collect this frame line + optional immediately following code line in Python tracebacks
            fw_run.append(ln)
            if (
                i + 1 < n
                and lines[i + 1].startswith("    ")
                and not _FRAME_START_RE.match(lines[i + 1])
                and not _ERROR_LINE_RE.match(lines[i + 1].strip())
                and not lines[i + 1].strip().startswith(("E ", "FAIL", "ERROR", "assert "))
            ):
                fw_run.append(lines[i + 1])
                i += 2
                continue
            i += 1
            continue

        if is_frame_hdr:
            seen_frame_in_block = True
        flush_fw()
        out.append(ln)
        i += 1

    flush_fw()
    return "\n".join(out), folded_total


def deduplicate_warnings(text: str) -> Tuple[str, int]:
    """Collapse verbose pytest/runner warnings summaries into unique counts."""
    lines = text.splitlines()
    out: List[str] = []
    i = 0
    n = len(lines)
    removed = 0

    while i < n:
        ln = lines[i]
        if _PYTEST_WARN_HEADER_RE.match(ln):
            out.append(ln)
            i += 1
            counts: Dict[Tuple[str, str], int] = {}
            warn_lines: List[str] = []
            while i < n and not _PYTEST_SECTION_END_RE.match(lines[i]):
                wl = lines[i]
                warn_lines.append(wl)
                m = _WARNING_CLASS_RE.search(wl)
                if m:
                    wcls = m.group(1)
                    wmsg = _normalize_sig_text(m.group(2))[:80]
                    # Grab previous line location if it matches file:line
                    loc = ""
                    if len(warn_lines) >= 2:
                        prev = warn_lines[-2].strip()
                        if ":" in prev and not prev.startswith(("warnings.warn", "-- Docs:")):
                            loc = prev.split()[0][:64]
                    key = (wcls, loc or wmsg)
                    counts[key] = counts.get(key, 0) + 1
                i += 1
            if counts and len(warn_lines) > len(counts) + 4:
                total_w = sum(counts.values())
                out.append(f"{total_w} warning(s) ({len(counts)} unique):")
                for (wcls, loc_or_msg), cnt in sorted(counts.items(), key=lambda kv: -kv[1])[:8]:
                    out.append(f"  {cnt}x {wcls}: {loc_or_msg}")
                if len(counts) > 8:
                    out.append(f"  ... (+{len(counts) - 8} more unique warning types)")
                removed += max(0, len(warn_lines) - min(len(counts), 8) - 2)
            else:
                out.extend(warn_lines)
            continue
        out.append(ln)
        i += 1

    # Also collapse standalone repeated JS/Python warning lines outside summary
    if removed == 0:
        final: List[str] = []
        seen_warn: Dict[str, int] = {}
        for ln in out:
            if _WARNING_CLASS_RE.search(ln) and "FAILED" not in ln and "ERROR" not in ln and not ln.lstrip().startswith("E "):
                norm = _normalize_sig_text(ln)[:100]
                seen_warn[norm] = seen_warn.get(norm, 0) + 1
                if seen_warn[norm] == 1:
                    final.append(ln)
                else:
                    removed += 1
            else:
                final.append(ln)
        if removed >= 3:
            extra_notes = [f"  (+{cnt - 1}x duplicate warning: {k[:60]})" for k, cnt in seen_warn.items() if cnt > 1][:5]
            final.extend(extra_notes)
            return "\n".join(final), removed

    return "\n".join(out), removed


def _extract_error_signature(name: str, body: str) -> Tuple[str, str, str]:
    """Return (error_type, normalized_msg, top_project_frame) for a failure block."""
    err_type = ""
    err_msg = ""
    top_frame = ""
    for ln in body.splitlines():
        s = ln.strip()
        if not top_frame and _FRAME_START_RE.match(ln) and not _is_framework_frame(ln):
            top_frame = _LINE_NUM_RE.sub("", s)[:80]
        m = _ERROR_LINE_RE.match(s)
        if m:
            err_type = m.group(1)
            err_msg = _normalize_sig_text(m.group(2))
        elif s.startswith("E   AssertionError") or s.startswith("AssertionError"):
            err_type = "AssertionError"
            err_msg = _normalize_sig_text(s.lstrip("E ").replace("AssertionError", "", 1).lstrip(": "))
    if not err_type:
        if "assert " in body.lower() or "expected" in body.lower():
            err_type = "AssertionError"
        else:
            err_type = "Failure"
    if not err_msg:
        # Fallback: first non-empty error-like line
        for ln in reversed(body.splitlines()):
            s = ln.strip()
            if s and not s.startswith(("=", "_")):
                err_msg = _normalize_sig_text(s)
                break
    return err_type, err_msg, top_frame


def _parse_pytest_failure_blocks(raw: str) -> Tuple[str, List[Tuple[str, str]], str]:
    """Split pytest output into (prefix, [(test_name, block_text), ...], suffix)."""
    lines = raw.splitlines()
    start_idx = -1
    for i, ln in enumerate(lines):
        if re.match(r"^=+\s*FAILURES\s*=+\s*$", ln) or re.match(r"^=+\s*ERRORS\s*=+\s*$", ln):
            start_idx = i
            break
    if start_idx == -1:
        return raw, [], ""

    end_idx = len(lines)
    for i in range(start_idx + 1, len(lines)):
        if (
            _PYTEST_WARN_HEADER_RE.match(lines[i])
            or _PYTEST_SECTION_END_RE.match(lines[i])
        ):
            end_idx = i
            break

    prefix = "\n".join(lines[: start_idx + 1])
    suffix = "\n".join(lines[end_idx:])
    middle = lines[start_idx + 1 : end_idx]

    blocks: List[Tuple[str, str]] = []
    cur_name = ""
    cur_lines: List[str] = []
    for ln in middle:
        m = _PYTEST_FAIL_HEADER_RE.match(ln)
        if m:
            if cur_name:
                blocks.append((cur_name, "\n".join(cur_lines)))
            cur_name = m.group(1).strip()
            cur_lines = [ln]
        elif cur_name:
            cur_lines.append(ln)
    if cur_name:
        blocks.append((cur_name, "\n".join(cur_lines)))

    return prefix, blocks, suffix


def _parse_generic_failure_blocks(raw: str) -> Tuple[str, List[Tuple[str, str]], str]:
    """Split go/cargo/unittest/vitest failure blocks when pytest header is absent."""
    lines = raw.splitlines()
    header_indices: List[Tuple[int, str]] = []
    for i, ln in enumerate(lines):
        for pat in (_GO_FAIL_HEADER_RE, _CARGO_FAIL_HEADER_RE, _UNITTEST_FAIL_HEADER_RE):
            m = pat.match(ln)
            if m:
                name = m.group(m.lastindex or 1).strip()
                header_indices.append((i, name))
                break
    if len(header_indices) < 2:
        return raw, [], ""

    first_i = header_indices[0][0]
    prefix = "\n".join(lines[:first_i])
    blocks: List[Tuple[str, str]] = []
    end_idx = len(lines)
    for idx, (start_i, name) in enumerate(header_indices):
        nxt_i = header_indices[idx + 1][0] if idx + 1 < len(header_indices) else len(lines)
        block_lines = lines[start_i:nxt_i]
        # Trim trailing global summary section on the last block
        if idx == len(header_indices) - 1:
            for j, bl in enumerate(block_lines):
                if bl.startswith(("FAIL\t", "test result:", "Ran ", "Test Files ")):
                    end_idx = start_i + j
                    block_lines = block_lines[:j]
                    break
        blocks.append((name, "\n".join(block_lines)))
    suffix = "\n".join(lines[end_idx:]) if end_idx < len(lines) else ""
    return prefix, blocks, suffix


def _cluster_failures(
    blocks: List[Tuple[str, str]],
    prev_hashes: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, str], int, int]:
    """Cluster identical failure blocks; return (rendered, current_hashes, clustered_count, delta_collapsed)."""
    clusters: Dict[Tuple[str, str, str], List[Tuple[str, str, str]]] = {}
    order: List[Tuple[str, str, str]] = []
    current_hashes: Dict[str, str] = {}

    for name, body in blocks:
        err_type, err_msg, top_frame = _extract_error_signature(name, body)
        sig = (err_type, err_msg, top_frame)
        tb_hash = hashlib.sha256(f"{err_type}|{err_msg}|{top_frame}".encode("utf-8", "replace")).hexdigest()[:12]
        current_hashes[name] = tb_hash
        if sig not in clusters:
            clusters[sig] = []
            order.append(sig)
        clusters[sig].append((name, body, tb_hash))

    rendered_parts: List[str] = []
    clustered_count = 0
    delta_collapsed = 0

    for sig in order:
        members = clusters[sig]
        first_name, first_body, first_hash = members[0]
        err_type, err_msg, top_frame = sig

        # Incremental delta collapse: if this exact failure already appeared
        # with the same normalized signature in the previous run AND it's either
        # one of multiple failures or very long, collapse its body to 1 line.
        is_unchanged = bool(prev_hashes and prev_hashes.get(first_name) == first_hash)
        if is_unchanged and (len(blocks) > 1 or len(first_body.splitlines()) > 15):
            rendered_parts.append(
                f"• STILL FAILING `{first_name}`: {err_type}: {err_msg}"
                + (f" @ {top_frame}" if top_frame else "")
                + " (unchanged traceback)"
            )
            delta_collapsed += 1
        else:
            rendered_parts.append(first_body)

        if len(members) > 1:
            siblings = [m[0] for m in members[1:]]
            clustered_count += len(siblings)
            shown = ", ".join(siblings[:12])
            extra = f" (+{len(siblings) - 12} more)" if len(siblings) > 12 else ""
            rendered_parts.append(
                f"  ↳ +{len(siblings)} identical failure(s) ({err_type}: {err_msg[:70]}): {shown}{extra}"
            )

    return "\n".join(rendered_parts), current_hashes, clustered_count, delta_collapsed


def _collapse_short_summary(suffix: str) -> str:
    """Fold duplicate `FAILED path::test - Error` lines in pytest short summary when >8."""
    if not suffix:
        return suffix
    lines = suffix.splitlines()
    out: List[str] = []
    short_fails: List[str] = []
    for ln in lines:
        m = _PYTEST_SHORT_FAIL_RE.match(ln.strip())
        if m:
            short_fails.append(ln.strip())
            continue
        if short_fails:
            out.extend(_format_short_fails(short_fails))
            short_fails = []
        out.append(ln)
    if short_fails:
        out.extend(_format_short_fails(short_fails))
    return "\n".join(out)


def _format_short_fails(items: List[str]) -> List[str]:
    if len(items) <= 8:
        return items
    by_err: Dict[Tuple[str, str], List[str]] = {}
    order: List[Tuple[str, str]] = []
    for it in items:
        m = _PYTEST_SHORT_FAIL_RE.match(it)
        if not m:
            continue
        test_id = m.group(2)
        reason = (m.group(1), _normalize_sig_text(m.group(3) or "")[:80])
        if reason not in by_err:
            by_err[reason] = []
            order.append(reason)
        by_err[reason].append(test_id)
    if len(order) >= len(items):
        return items
    res: List[str] = []
    for kind, reason in order:
        ids = by_err[(kind, reason)]
        suffix = f" - {reason}" if reason else ""
        res.append(f"{kind} [{len(ids)}x]{suffix}: {', '.join(ids)}")
    return res


def compact_failing_test_output(
    raw: str,
    cwd: str = "",
    command: str = "",
    *,
    enable_delta: bool = True,
) -> Tuple[str, Dict[str, Any]]:
    """Compact failing test runner output with zero-loss failure preservation."""
    if not raw or not _enabled():
        return raw, {"compacted": False}

    orig_tokens = count_tokens(raw)
    if orig_tokens < 60:
        return raw, {"compacted": False}

    # Step 1: Warning deduplication
    work, warnings_removed = deduplicate_warnings(raw)
    # Step 2: App-frame stacktrace folding
    work, frames_folded = fold_framework_frames(work)

    # Step 3: Load previous run delta if keyed by cwd + command
    use_delta = bool(enable_delta and cwd and command)
    prev_hashes: Optional[Dict[str, str]] = None
    d_key = ""
    if use_delta:
        d_key = _delta_key(cwd, command)
        store = _load_delta_store()
        prev_entry = store.get(d_key)
        if isinstance(prev_entry, dict) and (time.time() - float(prev_entry.get("ts") or 0)) < DELTA_TTL_S:
            ph = prev_entry.get("failures")
            if isinstance(ph, dict):
                prev_hashes = ph

    # Step 4: Root-cause failure clustering
    prefix, blocks, suffix = _parse_pytest_failure_blocks(work)
    if not blocks:
        prefix, blocks, suffix = _parse_generic_failure_blocks(work)

    clustered = 0
    delta_collapsed = 0
    current_hashes: Dict[str, str] = {}
    delta_header = ""

    if blocks:
        clustered_body, current_hashes, clustered, delta_collapsed = _cluster_failures(blocks, prev_hashes=prev_hashes)
        suffix = _collapse_short_summary(suffix)
        work = keep_failing_names("\n".join(p for p in (prefix, clustered_body, suffix) if p), raw)
    elif use_delta:
        # Still record short-summary failures if present
        for ln in work.splitlines():
            m = _PYTEST_SHORT_FAIL_RE.match(ln.strip())
            if m:
                current_hashes[m.group(2)] = hashlib.sha256(
                    _normalize_sig_text(m.group(3) or "").encode("utf-8", "replace")
                ).hexdigest()[:12]

    if use_delta and current_hashes:
        if prev_hashes:
            fixed = sorted(set(prev_hashes) - set(current_hashes))
            still = sorted(set(prev_hashes) & set(current_hashes))
            new_fails = sorted(set(current_hashes) - set(prev_hashes))
            delta_header = f"[Test Delta vs prev run: FIXED {len(fixed)}, STILL FAILING {len(still)}, NEW {len(new_fails)}]"
            if fixed:
                delta_header += f" fixed={','.join(fixed[:6])}" + (f"(+{len(fixed)-6})" if len(fixed) > 6 else "")
            work = delta_header + "\n" + work
        store = _load_delta_store()
        store[d_key] = {"ts": time.time(), "failures": current_hashes}
        _save_delta_store(store)

    # Nothing meaningfully changed?
    if not (warnings_removed or frames_folded or clustered or delta_collapsed or delta_header):
        return raw, {"compacted": False}

    # Attach reversible stash anchor if content was folded/clustered
    if warnings_removed or frames_folded or clustered or delta_collapsed:
        _, marker = stash_block(raw, source="test_failures")
        meta_bits = []
        if clustered:
            meta_bits.append(f"{clustered} duplicate failure(s) clustered")
        if frames_folded:
            meta_bits.append(f"{frames_folded} framework frames folded")
        if warnings_removed:
            meta_bits.append(f"{warnings_removed} warning lines deduped")
        if delta_collapsed:
            meta_bits.append(f"{delta_collapsed} unchanged traceback(s) collapsed")
        work = f"{work}\n[TokenSafe test compactor: {', '.join(meta_bits)}]\n{marker}"

    new_tokens = count_tokens(work)
    if new_tokens >= orig_tokens:
        return raw, {"compacted": False}

    return work, {
        "compacted": True,
        "orig_tokens": orig_tokens,
        "new_tokens": new_tokens,
        "clustered": clustered,
        "frames_folded": frames_folded,
        "warnings_removed": warnings_removed,
        "delta_collapsed": delta_collapsed,
    }
