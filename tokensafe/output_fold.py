"""Error-aware output folding shared by wrap, hooks and the MCP proxy.

Plain head/tail folding hides the one line an agent needs: the error in the
middle of a 500-line build or render log.  This selector keeps every error
block (with a little context) first, then fills the remaining budget with the
head and tail in original order.
"""

import re
from typing import List, Sequence

ERROR_LINE_RE = re.compile(
    r"(?i)(?:\b(error|failed|failure|fatal|traceback|exception|panic|undefined|"
    r"unexpected token|not found|cannot|denied)\b|✖|×)"
)

# Lines of context kept around each error line.
ERROR_CONTEXT = 2


def is_error_line(line: str) -> bool:
    return bool(ERROR_LINE_RE.search(line or ""))


def fold_lines(
    lines: Sequence[str],
    head: int = 15,
    tail: int = 15,
    max_lines: int = 40,
    label: str = "lines omitted by TokenSafe",
) -> List[str]:
    """Returns at most ``max_lines`` lines: error blocks, then head and tail.

    The original order is preserved; gaps are marked with an omission line so
    the reader sees that content was dropped.  Output that already fits is
    returned unchanged.
    """
    lines = list(lines)
    if len(lines) <= max_lines:
        return lines

    keep = set()
    # Error lines get first claim on the budget; cap them so a log of only
    # errors still leaves room for the head/tail context.
    error_budget = max(8, max_lines // 2)
    for index, line in enumerate(lines):
        if not is_error_line(line):
            continue
        if len(keep) >= error_budget:
            break
        for nearby in range(max(0, index - ERROR_CONTEXT), min(len(lines), index + ERROR_CONTEXT + 1)):
            keep.add(nearby)

    for index in range(min(head, len(lines))):
        if len(keep) >= max_lines:
            break
        keep.add(index)
    for index in range(max(0, len(lines) - tail), len(lines)):
        if len(keep) >= max_lines:
            break
        keep.add(index)

    selected = sorted(keep)
    out: List[str] = []
    previous = -1
    for index in selected:
        if previous >= 0 and index > previous + 1:
            out.append(f"... [{index - previous - 1} {label}] ...")
        out.append(lines[index])
        previous = index
    if previous < len(lines) - 1:
        out.append(f"... [{len(lines) - previous - 1} {label}] ...")
    return out
