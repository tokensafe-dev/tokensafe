#!/usr/bin/env python3
"""Symbol-read fidelity sweep: does `smart_read_file(path, symbol)` return the body?

The 2026-12-11 audit measured 55 % of the symbols in the 40 largest engine
modules coming back without their declaration, while the response still said
"Full body". This is the stand that found it, reduced to an in-process call so
it runs in CI with no host, no licence and no network.

For every function, method and class in the sampled modules it renders what the
tool would return, asks the tool for that symbol and checks that the
declaration's own statements are in the answer. It prints a per-file breakdown
and exits non-zero when more than `--max-miss` share of the served bodies is
wrong.

    python3 scripts/mcp_symbol_fidelity.py                  # 40 largest modules
    python3 scripts/mcp_symbol_fidelity.py --files 12
    python3 scripts/mcp_symbol_fidelity.py --max-miss 0.02
    python3 scripts/mcp_symbol_fidelity.py --verbose        # list every miss

Exit codes: 0 within budget, 1 over it, 2 nothing measured.
"""

from __future__ import annotations

import argparse
import ast
import collections
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
# Keep the sweep out of the user's own metrics/pointer state.
os.environ.setdefault("TOKENSAFE_DATA_DIR", os.path.join(ROOT, ".tokensafe", "fidelity-sweep"))

import tokensafe.mcp_server as mcp  # noqa: E402

# A sweep reads thousands of symbols in one process. With the metered quota in
# the path the run trips the monthly limit a few hundred reads in and every
# later answer is a pause banner, which looks exactly like a regression. The
# check measures what the reader returns, not what the plan allows.
mcp.LicenseManager.check_quota = classmethod(
    lambda cls, tracker=None: {"tier": "team", "max_tokens_monthly": None,
                               "is_quota_exceeded": False, "warning": None}
)

ENGINE_DIR = os.path.join(ROOT, "tokensafe")


def _norm(text: str) -> str:
    return " ".join(str(text).split())


def _loose(probe: str, haystack: str) -> bool:
    """Quote-insensitive containment without gluing tokens together.

    `ast.unparse` of one statement and of the whole module can pick different
    quote characters for the same code, so a byte comparison reports a miss for
    a body that is present. Collapsing all whitespace is not an option either:
    it welds `a, b` to `a,b` in one rendering and not the other.
    """
    if probe in haystack:
        return True
    return probe.replace('"', "'") in haystack.replace('"', "'")


def _statement_probes(node: ast.AST, source_lines: list[str] | None = None):
    statements = list(getattr(node, "body", []))
    if statements and isinstance(statements[0], ast.Expr) and \
            isinstance(getattr(statements[0], "value", None), ast.Constant) and \
            isinstance(statements[0].value.value, str):
        statements = statements[1:]
    lines = []
    for statement in statements:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # Nested declarations are folded by design; their shape is asserted
            # by the enclosing body.
            continue
        if source_lines is not None:
            start = getattr(statement, "lineno", None)
            end = getattr(statement, "end_lineno", start)
            if isinstance(start, int) and isinstance(end, int):
                for ln in range(start, end + 1):
                    if 1 <= ln <= len(source_lines):
                        lines.append(source_lines[ln - 1])
                continue
        lines.extend(ast.unparse(statement).splitlines())
    picked = []
    for index in sorted({0, len(lines) - 1, len(lines) // 2,
                         len(lines) // 4, len(lines) - 1 - len(lines) // 4}):
        if not 0 <= index < len(lines):
            continue
        line = lines[index].strip()
        if len(line) >= 6 and not line.startswith("#") and line[:3] not in ('"""', "'''"):
            picked.append(line)
    return picked


def _declarations(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
    except (OSError, SyntaxError):
        return []

    found = []

    def walk(node, prefix, depth):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                name = f"{prefix}.{child.name}" if prefix else child.name
                found.append((name, child, "class"))
                walk(child, name, depth + 1)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if depth > 1:
                    continue
                name = f"{prefix}.{child.name}" if prefix else child.name
                found.append((name, child, "func"))

    walk(tree, "", 0)
    return found


def _call(path: str, symbol: str) -> str:
    """The text the tool returns for one symbol read (in process, no host)."""
    result = mcp.handle_tool_call("smart_read_file", {"path": path, "symbol": symbol})
    return "".join(
        str(block.get("text") or "")
        for block in (result.get("content") or [])
        if isinstance(block, dict)
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--files", type=int, default=40, help="how many of the largest modules to sample")
    parser.add_argument("--max-miss", type=float, default=0.02,
                        help="budget for mis-sliced bodies as a share of served ones (default 0.02)")
    parser.add_argument("--verbose", action="store_true", help="list every miss")
    args = parser.parse_args(argv)

    candidates = []
    for name in sorted(os.listdir(ENGINE_DIR)):
        if not name.endswith(".py"):
            continue
        path = os.path.join(ENGINE_DIR, name)
        try:
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            declarations = _declarations(path)
        except (OSError, SyntaxError):
            continue
        candidates.append((len(source), path, declarations, source.splitlines()))
    candidates.sort(reverse=True)
    candidates = candidates[: max(1, args.files)]

    verdicts = collections.Counter()
    misses = []
    per_file = collections.Counter()
    per_file_total = collections.Counter()

    for _size, path, declarations, source_lines in candidates:
        for name, node, kind in declarations:
            probes = _statement_probes(node, source_lines)
            if not probes:
                continue
            per_file_total[os.path.basename(path)] += 1
            text = _call(path, name)
            if "Pointer Hit" in text or "Reused session read" in text:
                verdict = "dedup"
            elif "does not fit one response" in text:
                verdict = "overflow"
            elif not all(_loose(probe, text) for probe in probes):
                verdict = "miss"
                per_file[os.path.basename(path)] += 1
                misses.append((os.path.basename(path), name, kind, [p for p in probes if not _loose(p, text)][:2]))
            else:
                verdict = "ok"
            verdicts[verdict] += 1

    served = verdicts["ok"] + verdicts["miss"]
    if not served:
        print("nothing measured: no declaration was served")
        return 2
    share = verdicts["miss"] / served
    print(f"sampled {len(candidates)} modules, {served} served bodies")
    print(f"ok={verdicts['ok']} miss={verdicts['miss']} overflow={verdicts['overflow']} "
          f"dedup={verdicts['dedup']}")
    print(f"mis-slice share: {share:.2%} (budget {args.max_miss:.2%})")
    if per_file:
        print("by file:")
        for name, count in per_file.most_common():
            print(f"  {name}: {count}/{per_file_total[name]}")
    if args.verbose:
        for file_name, symbol, kind, lost in misses:
            print(f"  MISS {file_name}:{symbol} ({kind}) lost={lost}")
    if share > args.max_miss:
        print("OVER budget: a symbol read did not return its declaration")
        return 1
    print("ok: within budget")
    return 0


if __name__ == "__main__":
    sys.exit(main())
