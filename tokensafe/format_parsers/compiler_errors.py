"""
TokenSafe Compiler Error & Stacktrace Cascade Compactor (v3.3.0).

Specialized compactor for:
1. `tsc` / `tsc --noEmit` (TypeScript Compiler output):
   - Deduplicates cascading type errors (e.g. 50 missing symbol errors caused by 1 import issue).
   - Preserves root errors while folding duplicate cascades into the reversible stash.
2. Stacktrace cascade deduplicator:
   - Compresses repetitive recursive or nested framework tracebacks.
"""

import os
import re
from typing import Dict, Any, List, Tuple, Optional
from tokensafe.stash import stash_block
from tokensafe.format_parsers.ansi import strip_ansi

# Regex patterns for tsc output:
# Format A: src/file.ts(12,5): error TS2322: Type 'x' is not assignable...
# Format B: src/file.ts:12:5 - error TS2304: Cannot find name 'y'...
_TSC_LINE_RE = re.compile(
    r"^(?P<file>[^(\s:]+?)(?:\((?P<line1>\d+),(?P<col1>\d+)\)|:(?P<line2>\d+):(?P<col2>\d+)):?\s*(?:-\s*)?error\s+(?P<code>TS\d+):\s*(?P<msg>.+)$",
    re.MULTILINE
)


def _join_places(places: List[str]) -> str:
    """` (src/): a.py:3:5,9:1 b.py:7`: every place, its directory and file named once."""
    root = os.path.commonprefix(places)
    root = root[: root.rfind("/") + 1]
    by_file: Dict[str, List[str]] = {}
    for place in places:
        name, _, position = place[len(root):].partition(":")
        by_file.setdefault(name, []).append(position)
    listed = " ".join(f"{name}:{','.join(p)}" if any(p) else name for name, p in by_file.items())
    return f" ({root}): {listed}" if root else f": {listed}"


class CompilerErrorCompactor:
    """Parses, deduplicates, and compacts compiler errors and stack traces."""

    @classmethod
    def is_tsc_output(cls, raw: str) -> bool:
        if not raw:
            return False
        clean = strip_ansi(raw)
        if "Found " in clean and " error" in clean:
            return True
        matches = _TSC_LINE_RE.findall(clean)
        return len(matches) >= 2 or ("error TS" in clean and len(clean.splitlines()) > 5)

    @classmethod
    def compact_tsc(cls, raw: str) -> Tuple[str, bool]:
        """
        Compacts TypeScript compiler error cascades.
        Returns (compacted_output, was_compacted).
        """
        if not raw:
            return raw, False
        raw = strip_ansi(raw)
        lines = raw.splitlines()
        if len(lines) <= 6:
            return raw, False

        errors: List[Dict[str, Any]] = []
        for line in lines:
            m = _TSC_LINE_RE.match(line.strip())
            if m:
                gd = m.groupdict()
                f = gd.get("file", "")
                line_no = gd.get("line1") or gd.get("line2") or "?"
                col_no = gd.get("col1") or gd.get("col2") or "?"
                code = gd.get("code", "")
                msg = gd.get("msg", "")
                errors.append({
                    "file": f,
                    "line": line_no,
                    "col": col_no,
                    "code": code,
                    "msg": msg,
                    "raw_line": line.strip()
                })

        if not errors:
            return raw, False

        total_errors = len(errors)
        unique_files = {e["file"] for e in errors}
        errors_by_code: Dict[str, List[Dict[str, Any]]] = {}
        for e in errors:
            errors_by_code.setdefault(e["code"], []).append(e)

        # If 4 or fewer errors, keep them all
        if total_errors <= 4:
            return raw, False

        # A cascade repeats the message, not the place: each distinct message is
        # printed once with every location it was reported at.
        shown_errors: List[str] = []
        sorted_codes = sorted(errors_by_code.items(), key=lambda kv: len(kv[1]), reverse=True)
        for code, err_list in sorted_codes:
            by_msg: Dict[str, List[str]] = {}
            for e in err_list:
                by_msg.setdefault(e["msg"], []).append(f"{e['file']}:{e['line']}:{e['col']}")
            shown_errors.append(f"  [{code}] ({len(err_list)} occurrences):")
            for msg, places in by_msg.items():
                shown_errors.append(f"    • {places[0]} — {msg}")
                if len(places) > 1:
                    shown_errors.append(f"      also at: {', '.join(places[1:])}")

        out = "\n".join([
            f"✗ TypeScript compilation failed: {total_errors} errors across {len(unique_files)} files.",
            *shown_errors,
        ])
        if len(out) >= len(raw) * 0.9:
            return raw, False
        _, marker = stash_block(raw, source="tsc_errors")
        return f"{out}\n{marker}", True

    @classmethod
    def compact_stacktrace(cls, raw: str) -> Tuple[str, bool]:
        """
        Deduplicates deep recursive or repetitive stack traces.
        """
        if not raw:
            return raw, False
        raw = strip_ansi(raw)

        is_trace = (
            "Traceback (most recent call last):" in raw
            or "Exception in thread " in raw
            or ("\n    at " in raw and "Error" in raw)
            or ("\tat " in raw and "Exception" in raw)
        )
        if not is_trace:
            return raw, False

        lines = raw.splitlines()
        if len(lines) < 20:
            return raw, False

        # Look for repeated frames
        frame_counts: Dict[str, int] = {}
        for line in lines:
            s = line.strip()
            if s.startswith("File ") or s.startswith("at ") or "\tat " in s:
                frame_counts[s] = frame_counts.get(s, 0) + 1

        # Check if there is massive recursion / repetition (> 4 identical frames)
        max_rep = max(frame_counts.values()) if frame_counts else 0
        if max_rep < 4 and len(lines) < 35:
            return raw, False

        # Extract head (first 5 frames) + tail (last 5 frames)
        _, marker = stash_block(raw, source="stacktrace_cascade")
        head = lines[:6]
        tail = lines[-6:]
        omitted = len(lines) - 12

        out = [
            *head,
            f"  ... [TokenSafe: {omitted} deep recursive/middle stack frames omitted]",
            *tail,
            marker
        ]
        return "\n".join(out), True

    @classmethod
    def compact_linter_and_build(cls, raw: str) -> Tuple[str, bool]:
        """Group ESLint/Biome/Ruff/Flake8, Rust cargo/clippy, Go build/vet, and CI/Docker logs."""
        if not raw or len(raw) < 600:
            return raw, False
        clean = strip_ansi(raw)
        lines = clean.splitlines()
        if len(lines) < 12:
            return raw, False

        from tokensafe.tokenizer import count_tokens
        orig_tok = count_tokens(clean)

        # 1. GitHub Actions / CI logs with ISO timestamps & Docker layer spam
        ci_ts_re = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")
        ci_hits = sum(1 for ln in lines[:40] if ci_ts_re.match(ln) or "##[error]" in ln or "CACHED" in ln)
        if ci_hits >= 5:
            kept: List[str] = []
            dropped = 0
            for ln in lines:
                s = ci_ts_re.sub("", ln).strip()
                if not s:
                    continue
                if re.search(r"(?i)(?:\bCACHED\b|\bDownloading\b|\bExtracting\b|\bPulling fs layer\b|\bWaiting\b|\bVerifying Checksum\b)", s):
                    dropped += 1
                    continue
                if re.search(r"(?i)(?:##\[error\]|\berror\b|\bfailed\b|\bfail\b|panic:|traceback|assert|exit code [1-9])", s):
                    kept.append(s)
                else:
                    dropped += 1
            if kept and dropped >= 6:
                _, marker = stash_block(raw, source="ci_log")
                out = "\n".join([
                    f"[TokenSafe CI/Build Compactor: kept {len(kept)} error/signal line(s), folded {dropped} noise line(s)]",
                    *kept,
                    marker,
                ])
                if count_tokens(out) < orig_tok * 0.80:
                    return out, True

        # 2. ESLint / Ruff / Flake8 rule grouping
        lint_re = re.compile(
            r"^(?P<loc>[^\s:]+(?::\d+(?::\d+)?)?)\s+(?:error|warning|E|W|F)\s+.*?\s+(?P<rule>[a-zA-Z@][a-zA-Z0-9_/\-]{2,}|[EWF]\d{3,4})\s*$"
        )
        ruff_re = re.compile(r"^(?P<loc>[^:\s]+:\d+:\d+):\s+(?P<rule>[A-Z]{1,4}\d{3,4})\s+(?P<msg>.+)$")
        rust_re = re.compile(r"^(?P<kind>error(?:\[E\d+\])?|warning):\s+(?P<msg>.+)$")
        go_re = re.compile(r"^(?P<loc>[^\s:]+\.go:\d+(?::\d+)?):\s+(?P<msg>.+)$")

        by_rule: Dict[str, List[str]] = {}
        matched_lines = 0
        label = "linter/compiler"
        for idx, ln in enumerate(lines):
            s = ln.strip()
            m = ruff_re.match(s)
            if m:
                key = m.group("rule")
                by_rule.setdefault(key, []).append(s)
                matched_lines += 1
                label = "ruff/flake8"
                continue
            m = rust_re.match(s)
            if m:
                key = f"{m.group('kind')}: {m.group('msg')[:60]}"
                # rustc prints the place on the next line: `  --> src/a.rs:3:5`.
                place = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
                by_rule.setdefault(key, []).append(f"{place[4:]}: {s}" if place.startswith("--> ") else s)
                matched_lines += 1
                label = "cargo/rustc"
                continue
            m = lint_re.match(s)
            if m:
                key = m.group("rule")
                by_rule.setdefault(key, []).append(s)
                matched_lines += 1
                label = "eslint/biome"
                continue
            m = go_re.match(s)
            if m:
                key = re.sub(r"\b\w+\b(?=\s+undefined)", "<sym>", m.group("msg")[:60])
                by_rule.setdefault(key, []).append(s)
                matched_lines += 1
                label = "go build/vet"

        if matched_lines >= 6 and len(by_rule) < matched_lines:
            _, marker = stash_block(raw, source="compiler_lint")
            out_lines = [f"[TokenSafe {label} Compactor: {matched_lines} diagnostic(s) grouped into {len(by_rule)} rule(s)]"]
            for rule, items in sorted(by_rule.items(), key=lambda kv: -len(kv[1])):
                out_lines.append(f"  [{rule}] ({len(items)}x):")
                for ex in items[:2]:
                    out_lines.append(f"    • {ex[:140]}")
                if len(items) > 2:
                    places = [ex.split(None, 1)[0].rstrip(":") for ex in items[2:]]
                    out_lines.append(f"    also at{_join_places(places)}")
            out_lines.append(marker)
            out = "\n".join(out_lines)
            if count_tokens(out) < orig_tok * 0.80:
                return out, True

        return raw, False
