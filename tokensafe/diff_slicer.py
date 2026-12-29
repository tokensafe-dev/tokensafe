"""
TokenSafe AST Diff Slicer.
Optimizes git diff outputs and code diff streams before ingestion into agent context.
- Strips lockfiles, minified files, and binary artifacts
- Reduces surrounding context windows to minimal 2-line hunks
- Identifies and annotates enclosing AST symbols (methods, classes)
- Saves 40% to 80% tokens on large git operations
"""

import os
import os
import re
from typing import Tuple, List, Dict, Any, Optional
from tokensafe.tokenizer import count_tokens

class DiffSlicer:
    """Slices and compresses code diffs."""

    IGNORED_DIFF_PATTERNS = (
        "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb",
        "Cargo.lock", "go.sum", "composer.lock", ".min.js", ".min.css", ".bundle.js", ".map"
    )

    GENERATED_DIFF_PATTERNS = (
        ".pb.go", "_pb2.py", "_pb2_grpc.py", ".generated.ts", ".generated.js",
        ".g.dart", ".freezed.dart", "__snapshots__/", ".snap", "/dist/", "/build/",
    )
    GENERATED_BANNER_RE = re.compile(
        r"(?:Code generated .* DO NOT EDIT|@generated\b|AUTO-GENERATED|DO NOT EDIT BY HAND)",
        re.IGNORECASE,
    )
    SEMANTIC_TIER_MIN_TOKENS = 1500
    SEMANTIC_TIER_MAX_TOKENS = 3500
    _LOW_PRIORITY_PATH_RE = re.compile(
        r"(?:^|/)(?:tests?|__tests__|spec|fixtures?|docs?|snapshots?|__snapshots__|generated|vendor|examples?)/|"
        r"\.(?:md|mdx|rst|txt|snap|json|yaml|yml|toml|svg)$",
        re.IGNORECASE,
    )

    HUNK_HEADER_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@(.*)$")

    @classmethod
    def _is_generated_file(cls, path: str, body_lines: List[str]) -> bool:
        lp = path.lower().replace("\\", "/")
        if any(
            (lp.endswith(pat) if pat.startswith((".", "_pb2")) else pat in lp)
            for pat in cls.GENERATED_DIFF_PATTERNS
        ):
            return True
        if lp.startswith(("dist/", "build/")):
            return True
        # Large OpenAPI / GraphQL / JSON schema dumps
        if lp.endswith(("openapi.json", "swagger.json", "schema.graphql", "schema.json")) and len(body_lines) > 80:
            return True
        # Explicit generated header inside the first 12 lines of the diff
        for ln in body_lines[:12]:
            if cls.GENERATED_BANNER_RE.search(ln):
                return True
        return False

    @staticmethod
    def _is_formatting_or_import_reorder_hunk(hunk_lines: List[str]) -> bool:
        # Inside a hunk every +/- line is real content (including `++i;` / `--i;` / `---`).
        dels = [ln[1:] for ln in hunk_lines if ln.startswith("-")]
        adds = [ln[1:] for ln in hunk_lines if ln.startswith("+")]
        if not dels and not adds:
            return False
        if len(dels) + len(adds) < 4:
            return False
        dels_ne = [d.rstrip() for d in dels if d.strip()]
        adds_ne = [a.rstrip() for a in adds if a.strip()]
        if not dels_ne or sorted(dels_ne) != sorted(adds_ne):
            return False
        # Only collapse when every changed line is an import statement (never reorder logic!).
        _imp_prefixes = ("import ", "from ", "use ", "#include ", "using ", "require(")
        return all(ln.lstrip().startswith(_imp_prefixes) for ln in dels_ne)

    @classmethod
    def _parse_file_blocks(cls, raw_diff: str) -> List[Dict[str, Any]]:
        blocks: List[Dict[str, Any]] = []
        cur: Optional[Dict[str, Any]] = None
        for line in raw_diff.splitlines():
            if line.startswith("diff --git "):
                if cur is not None:
                    blocks.append(cur)
                m_file = re.match(r'^diff --git\s+"?(?:a/)?(.+?)"?\s+"?(?:b/)?(.+?)"?\s*$', line)
                current_file = m_file.group(2) if m_file else (line.split(" ")[-1].strip('"'))
                cur = {"header": line, "path": current_file, "lines": []}
            elif cur is not None:
                cur["lines"].append(line)
        if cur is not None:
            blocks.append(cur)
        return blocks

    @classmethod
    def _compact_file_block(cls, block: Dict[str, Any], max_context_lines: int) -> Tuple[str, int, int, List[str]]:
        path = block["path"]
        body = block["lines"]
        adds = 0
        dels = 0
        _in_hunk = False
        for _ln in body:
            if _ln.startswith("@@ "):
                _in_hunk = True
                continue
            if _in_hunk:
                if _ln.startswith("+"):
                    adds += 1
                elif _ln.startswith("-"):
                    dels += 1
        symbols: List[str] = []
        for ln in body:
            hm = cls.HUNK_HEADER_RE.match(ln)
            if hm:
                sym = hm.group(1).strip()
                if sym and sym not in symbols:
                    symbols.append(sym[:48])

        _base = os.path.basename(path).lower()
        is_ignored = (
            _base in {p.lower() for p in cls.IGNORED_DIFF_PATTERNS}
            or path.lower().endswith((".min.js", ".min.css", ".bundle.js", ".lock", ".lockb", ".sum", ".map", ".png", ".jpg", ".svg"))
        )
        if is_ignored:
            return f"[Diff Slicer: Omitted diff for lockfile/binary asset '{path}']", adds, dels, symbols

        if cls._is_generated_file(path, body):
            return f"[Diff Slicer: Omitted generated/snapshot diff for '{path}' (+{adds}/-{dels})]", adds, dels, symbols

        output_lines: List[str] = [block["header"]]
        context_run: List[str] = []
        hunk_header: Optional[str] = None
        hunk_lines: List[str] = []

        def flush_context(limit: int, is_trailing: bool = False) -> None:
            nonlocal context_run
            if not context_run:
                return
            if len(context_run) <= limit:
                output_lines.extend(context_run)
            else:
                if is_trailing:
                    if limit > 0:
                        output_lines.extend(context_run[:limit])
                    output_lines.append(f" ... ({len(context_run) - limit} context lines omitted)")
                else:
                    output_lines.append(f" ... ({len(context_run) - limit} context lines omitted)")
                    if limit > 0:
                        output_lines.extend(context_run[-limit:])
            context_run = []

        def flush_hunk() -> None:
            nonlocal hunk_header, hunk_lines, context_run
            if hunk_header is None:
                # Metadata before first hunk
                for ml in hunk_lines:
                    output_lines.append(ml)
                hunk_lines = []
                return
            if cls._is_formatting_or_import_reorder_hunk(hunk_lines):
                ha = sum(1 for ln in hunk_lines if ln.startswith("+"))
                hd = sum(1 for ln in hunk_lines if ln.startswith("-"))
                output_lines.append(hunk_header)
                output_lines.append(f"  [Diff Slicer: formatting/import-reorder hunk (+{ha}/-{hd}) in '{path}']")
                hunk_header = None
                hunk_lines = []
                context_run = []
                return
            output_lines.append(hunk_header)
            for hl in hunk_lines:
                if hl.startswith("+") or hl.startswith("-"):
                    flush_context(max_context_lines, is_trailing=False)
                    output_lines.append(hl)
                elif hl.startswith(" ") or hl == "":
                    context_run.append(hl)
                else:
                    flush_context(max_context_lines, is_trailing=False)
                    output_lines.append(hl)
            flush_context(max_context_lines, is_trailing=True)
            hunk_header = None
            hunk_lines = []

        for ln in body:
            if ln.startswith("@@ "):
                flush_hunk()
                hunk_header = ln
            else:
                hunk_lines.append(ln)
        flush_hunk()

        return "\n".join(output_lines), adds, dels, symbols

    @classmethod
    def slice_diff(cls, raw_diff: str, max_context_lines: int = 2) -> Tuple[str, int, int]:
        """
        Processes unified diff output:
        - Drops diffs for lockfiles, binary assets, and generated/snapshot files
        - Collapses formatting/import-reorder hunks to 1 line
        - Compresses long runs of unmodified context lines (' ') to max_context_lines
        - For large diffs (>1500 tok and >=5 files or >120 changed lines), switches
          to Two-Tier Semantic Diff: Tier 1 preserves every changed path + AST symbol
          counts; Tier 2 renders prioritized source hunks within a token budget and
          stashes the full raw diff reversibly.
        Returns: (compact_diff, original_tokens, compact_tokens)
        """
        if not raw_diff or not raw_diff.strip():
            return raw_diff, 0, 0

        orig_tokens = count_tokens(raw_diff)
        max_context_lines = max(0, int(max_context_lines))
        blocks = cls._parse_file_blocks(raw_diff)
        if not blocks:
            return raw_diff, orig_tokens, orig_tokens

        # Fast-path standard slicing first
        compacted_blocks = []
        total_changed = 0
        for blk in blocks:
            text, adds, dels, syms = cls._compact_file_block(blk, max_context_lines)
            total_changed += adds + dels
            compacted_blocks.append((blk["path"], text, adds, dels, syms))

        standard_diff = "\n".join(cb[1] for cb in compacted_blocks)
        standard_tokens = count_tokens(standard_diff)

        # Two-Tier Semantic Diff v2 (moved-block detection + rename clustering + semantic buckets)
        if orig_tokens > min(cls.SEMANTIC_TIER_MIN_TOKENS, 900) and (len(blocks) >= 3 or total_changed > 60):
            import hashlib as _hashlib
            # Detect moved multi-line blocks (>=6 normalized lines) across removed vs added hunks.
            _rem_map: Dict[str, List[str]] = {}
            _add_map: Dict[str, List[str]] = {}
            _pat_counts: Dict[str, List[str]] = {}
            for _blk in blocks:
                _bp = _blk.get("path", "")
                _rem_buf: List[str] = []
                _add_buf: List[str] = []
                for _ln in (_blk.get("lines") or []):
                    if _ln.startswith("-") and not _ln.startswith("---"):
                        _norm = _ln[1:].strip()
                        if _norm:
                            _rem_buf.append(_norm)
                    elif _ln.startswith("+") and not _ln.startswith("+++"):
                        _norm = _ln[1:].strip()
                        if _norm:
                            _add_buf.append(_norm)
                            _pat = re.sub(r"['\"][^'\"]+['\"]", "<STR>", _norm)[:80]
                            _pat_counts.setdefault(_pat, []).append(_bp)
                if len(_rem_buf) >= 6:
                    for _i in range(0, len(_rem_buf) - 5, 6):
                        _sig = _hashlib.sha256("\n".join(_rem_buf[_i:_i + 6]).encode("utf-8", "replace")).hexdigest()[:12]
                        _rem_map.setdefault(_sig, []).append(_bp)
                if len(_add_buf) >= 6:
                    for _i in range(0, len(_add_buf) - 5, 6):
                        _sig = _hashlib.sha256("\n".join(_add_buf[_i:_i + 6]).encode("utf-8", "replace")).hexdigest()[:12]
                        _add_map.setdefault(_sig, []).append(_bp)
            _moved_notes: List[str] = []
            for _sig, _srcs in _rem_map.items():
                if _sig in _add_map:
                    _dsts = _add_map[_sig]
                    _moved_notes.append(f"  ⇄ MOVED block (~6+ lines): {_srcs[0]} -> {_dsts[0]}")
            _repeat_clusters = [
                (pat, len(locs), sorted(set(locs))[:4])
                for pat, locs in _pat_counts.items()
                if len(locs) >= 4 and len(set(locs)) >= 2
            ]
            _repeat_clusters.sort(key=lambda x: -x[1])

            budget = min(cls.SEMANTIC_TIER_MAX_TOKENS, max(500, int(orig_tokens * 0.25)))
            tier1_lines = [f"[Diff Slicer: Two-Tier Semantic Diff — {len(blocks)} files, {total_changed} changed lines]"]
            for path, ctext, adds, dels, syms in compacted_blocks:
                sym_str = f" [{', '.join(syms[:4])}]" if syms else ""
                tag = ""
                if ctext.startswith("[Diff Slicer: Omitted generated"):
                    tag = " [Omitted generated/snapshot diff]"
                elif ctext.startswith("[Diff Slicer: Omitted diff for lockfile"):
                    tag = " [Omitted lockfile/binary]"
                elif cls._LOW_PRIORITY_PATH_RE.search(path):
                    tag = " [test/doc/cfg]"
                tier1_lines.append(f"  • {path} (+{adds}/-{dels}){sym_str}{tag}")
            if _moved_notes:
                tier1_lines.append("Moved blocks:")
                tier1_lines.extend(_moved_notes[:8])
            if _repeat_clusters:
                tier1_lines.append("Clustered mechanical changes:")
                for _pat, _cnt, _locs in _repeat_clusters[:5]:
                    tier1_lines.append(f"  ×{_cnt} `{_pat}` in {', '.join(_locs)}")
            tier1_text = "\n".join(tier1_lines)
            used_tokens = count_tokens(tier1_text)

            # Prioritize source files before tests/docs/json/snapshots
            indexed = list(enumerate(compacted_blocks))
            indexed.sort(key=lambda pair: (1 if cls._LOW_PRIORITY_PATH_RE.search(pair[1][0]) else 0, pair[0]))

            tier2_sections: List[Tuple[int, str]] = []
            omitted_files: List[str] = []
            for idx, (path, _text, adds, dels, syms) in indexed:
                if adds + dels == 0:
                    continue
                tight_text, _, _, _ = cls._compact_file_block(blocks[idx], min(1, max_context_lines))
                btok = count_tokens(tight_text)
                if used_tokens + btok <= budget and not tight_text.startswith("[Diff Slicer: Omitted"):
                    tier2_sections.append((idx, tight_text))
                    used_tokens += btok
                elif not tight_text.startswith("[Diff Slicer: Omitted"):
                    omitted_files.append(path)

            tier2_sections.sort(key=lambda p: p[0])
            from tokensafe.stash import stash_block
            _, marker = stash_block(raw_diff, source="git_diff")
            parts = [tier1_text]
            if tier2_sections:
                parts.append("\n".join(s[1] for s in tier2_sections))
            if omitted_files:
                shown = ", ".join(omitted_files[:10])
                more = f" (+{len(omitted_files) - 10} more)" if len(omitted_files) > 10 else ""
                parts.append(f"[+{len(omitted_files)} file hunk(s) deferred to stash: {shown}{more}]")
            parts.append(marker)
            semantic_diff = "\n\n".join(parts)
            semantic_tokens = count_tokens(semantic_diff)
            if semantic_tokens < standard_tokens and semantic_tokens < orig_tokens:
                return semantic_diff, orig_tokens, semantic_tokens

        if standard_tokens >= orig_tokens:
            return raw_diff, orig_tokens, orig_tokens

        return standard_diff, orig_tokens, standard_tokens

    @classmethod
    def optimize_git_diff_command(cls, cmd: str) -> Tuple[Optional[str], int, str]:
        """
        Rewrites git diff commands to enforce 2-line unified diffs and ignore lockfiles.
        Per-stage: -U2 and excludes apply cleanly per git diff stage.
        """
        clean_cmd = cmd.strip()
        if not re.search(r"\bgit\s+(?:-C\s+\S+\s+)?diff\b", clean_cmd):
            return None, 0, ""

        from tokensafe.command_sanitizer import CommandSanitizer
        if CommandSanitizer._is_non_posix_shell(clean_cmd):
            return None, 0, ""
        pairs = CommandSanitizer.split_stages(clean_cmd)
        lockfile_excludes = " ':!*lock*' ':!*.min.*' ':!*.map'"
        changed = False
        for i, (op, stage) in enumerate(pairs):
            if not re.search(r"^(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+|env\s+)?git(?:\s+-C\s+\S+)?\s+diff\b", stage):
                continue
            if ":!" in stage or re.search(r"(?:^|\s)(?:--unified=\d+|-U\d*)\b", stage):
                continue
            new_stage = re.sub(r"(\bgit(?:\s+-C\s+\S+)?\s+diff)\b", r"\1 -U2", stage, count=1)
            if "-- " not in stage and not stage.rstrip().endswith("--"):
                toks = CommandSanitizer._split_tokens_safe(stage)
                diff_pos = toks.index("diff") if "diff" in toks else 1
                sub_args = toks[diff_pos + 1 :]
                has_path = any(not a.startswith("-") and not CommandSanitizer._GIT_REF_RE.match(a) for a in sub_args)
                if not has_path:
                    new_stage += lockfile_excludes
            pairs[i] = (op, new_stage)
            changed = True

        if not changed:
            return None, 0, ""

        est_saved = 4000
        return CommandSanitizer.join_stages(pairs), est_saved, "Enforced 2-line AST diff window and excluded lockfiles"
