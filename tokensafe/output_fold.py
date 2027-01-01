"""Error-aware output folding shared by wrap, hooks and the MCP proxy.

Plain head/tail folding hides the one line an agent needs: the error in the
middle of a 500-line build or render log. Folding happens in two passes:

``fold_runs`` collapses what a log is mostly made of — a run of build/compile
progress lines, a run of passing tests, an exact duplicate — into one line that
says how many it replaced. It never touches an error line.

``fold_lines`` then fits the candidates into a budget: every error line first
(with a little context), then head and tail, each gap marked with the number of
lines it swallowed. Errors are never sacrificed to the budget, because a failure
log that loses its 181st error makes the agent "fix" one error and find the next
only on the following turn; only a pathological log hits ``MAX_KEPT_ERRORS``,
and that overflow is stated explicitly.
"""

import re
from typing import List, Sequence

ERROR_LINE_RE = re.compile(
    r"(?i)(?:\b(error|failed|failure|fatal|traceback|exception|panic|undefined|"
    r"unexpected token|not found|cannot|denied|not ok)\b|✖|×|✗|✕)"
)

# Lines of context kept around each error line.
ERROR_CONTEXT = 2

# A log with more than this many error lines is almost certainly a cascade; keep
# the first N and say how many were left in the stash.
MAX_KEPT_ERRORS = 400

# Progress chatter: "Compiling foo v1.2", "  43% [=====>    ]", "[12/84]".
_BUILD_PROGRESS_RE = re.compile(
    r"(?i)^(?:"
    r"(?:compiling|building|bundling|transpiling|resolving|downloading|fetching|"
    r"installing|linking|optimizing|minifying|preparing|collecting|loading|"
    r"scanning|analyzing|caching)\b[^:]{0,80}"
    r"|\d{1,3}%\s*[\[|#=.\s-]*"
    r"|\[\s*\d+\s*/\s*\d+\s*\]"
    r"|-{3,}>"
    r")$"
)

# Passing-test lines: PASSED, ok, ✓, "... ok".
_PASS_LINE_RE = re.compile(r"(?i)^(?:[✓✔]\s|ok\b|pass(?:ed)?\b|passed\b|test\b.*\bok\b|\.{2,}\s*ok\b)")

_RUN_THRESHOLDS = {
    "build progress": 4,
    "passing test": 5,
}


def is_error_line(line: str) -> bool:
    return bool(ERROR_LINE_RE.search(line or ""))


def _run_class(line: str):
    """Class of a foldable line, or None when the line must be kept as it is."""
    stripped = (line or "").strip()
    if not stripped or is_error_line(stripped):
        return None
    # Warning lines are signal, not noise: never fold them away.
    if stripped.lower().startswith(("warn", "warning")):
        return None
    if _BUILD_PROGRESS_RE.match(stripped):
        return "build progress"
    if _PASS_LINE_RE.match(stripped):
        return "passing test"
    return None


def fold_runs(lines: Sequence[str], max_duplicates: int = 2) -> List[str]:
    """Collapses repetitive runs (progress, passing tests, duplicates) in place.

    A run is replaced only when it is long enough to be noise (4 progress lines,
    5 passing tests, 2 repeated duplicates); shorter runs are kept verbatim so a
    two-line context is not destroyed. Error and warning lines are never folded.
    """
    source = [str(line) for line in lines]
    out: List[str] = []
    index = 0
    while index < len(source):
        line = source[index]
        if is_error_line(line):
            out.append(line)
            index += 1
            continue

        repeat = 1
        while index + repeat < len(source) and source[index + repeat] == line:
            repeat += 1
        if repeat > max_duplicates and line.strip():
            out.append(line)
            if repeat - 1 > 1:
                out.append(f"... [repeated {repeat - 1} more times]")
            index += repeat
            continue

        kind = _run_class(line)
        if kind:
            end = index
            while end < len(source) and _run_class(source[end]) == kind:
                end += 1
            run = end - index
            if run > _RUN_THRESHOLDS[kind]:
                out.append(f"[folded {run} {kind} lines]")
            else:
                out.extend(source[index:end])
            index = end
            continue

        out.append(line)
        index += 1
    return out


def fold_lines(
    lines: Sequence[str],
    head: int = 15,
    tail: int = 15,
    max_lines: int = 40,
    label: str = "lines omitted by TokenSafe",
) -> List[str]:
    """Returns the lines worth keeping: every error, then head and tail.

    The result can exceed ``max_lines`` when the errors alone do; that is
    deliberate — a failure log's error set is the answer, not the noise around
    it. Gaps are marked with the number of lines they replaced, so the reader
    sees that content was dropped and how to get it back.
    """
    source = list(lines)
    if len(source) <= max_lines:
        return source

    keep = set()
    error_indexes = [index for index, line in enumerate(source) if is_error_line(line)]
    kept_errors = error_indexes[:MAX_KEPT_ERRORS]
    overflow_errors = len(error_indexes) - len(kept_errors)
    for index in kept_errors:
        for nearby in range(
            max(0, index - ERROR_CONTEXT), min(len(source), index + ERROR_CONTEXT + 1)
        ):
            keep.add(nearby)

    budget = max(max_lines, len(keep))
    for index in range(min(head, len(source))):
        if len(keep) >= budget:
            break
        keep.add(index)
    for index in range(max(0, len(source) - tail), len(source)):
        if len(keep) >= budget:
            break
        keep.add(index)

    selected = sorted(keep)
    out: List[str] = []
    previous = -1
    for index in selected:
        if previous >= 0 and index > previous + 1:
            out.append(f"... [{index - previous - 1} {label}] ...")
        out.append(source[index])
        previous = index
    if previous < len(source) - 1:
        out.append(f"... [{len(source) - previous - 1} {label}] ...")
    if overflow_errors > 0:
        out.append(f"... [{overflow_errors} more error lines, see expand_ref] ...")
    return out
