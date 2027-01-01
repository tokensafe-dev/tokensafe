"""Maps the lines of a partly edited file back to the lines the agent read.

Every hunk in a batch addresses the ORIGINAL file, while hunks are applied one
after another. Summing line deltas could not say where an original line went once
a hunk used a wide search window, `replace_all` or a CRLF target, so a later
hunk could overwrite a neighbouring line and still report success. This keeps the
origin of every current line instead.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from typing import List, Optional, Set, Tuple


def count_lines(text: str) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


class LineOrigins:
    def __init__(self, text: str) -> None:
        self.total = count_lines(text)
        self._origin: List[int] = list(range(1, self.total + 1))  # ascending
        self._touched: Set[int] = set()

    def rebase(self, start: Optional[int], end: Optional[int]) -> Tuple[Optional[int], Optional[int]]:
        """Current coordinates of an original window, including lines inserted in it."""
        if start is not None:
            if start > self.total:
                start = len(self._origin) + start - self.total
            elif start >= 1:
                start = bisect_left(self._origin, start) + 1
        if end is not None:
            if end > self.total:
                end = len(self._origin) + end - self.total
            elif end >= 1:
                end = bisect_right(self._origin, end)
        return start, end

    def overlap(self, start: int, end: int) -> Optional[int]:
        """First original line in the range that an earlier hunk already changed."""
        hits = [n for n in self._touched if start <= n <= end]
        return min(hits) if hits else None

    def record(self, spans: List[Tuple[int, int, int]], new_total: int) -> Optional[Tuple[int, int]]:
        """Apply `(first, last, new_count)` line spans (1-based, current coordinates).

        Returns the original lines of the first span.
        """
        first_span = None
        for first, last, count in sorted(spans, reverse=True):
            old = self._origin[first - 1:last]
            if not old:
                continue
            first_span = (old[0], old[-1])
            self._touched.update(range(old[0], old[-1] + 1))
            self._origin[first - 1:last] = [old[min(i, len(old) - 1)] for i in range(count)]
        # Only a changed newline at the end of the file can leave a difference.
        del self._origin[new_total:]
        tail = self._origin[-1] if self._origin else self.total
        self._origin.extend([tail] * (new_total - len(self._origin)))
        return first_span


def changed_spans(
    before: str,
    after: str,
    target: Optional[str],
    replacement: str,
    start: Optional[int],
    end: Optional[int],
    replace_all: bool,
) -> List[Tuple[int, int, int]]:
    """Line spans of `before` that a successful hunk replaced, with their new size."""
    delta = count_lines(after) - count_lines(before)
    if not target:
        first, last = int(start or 1), int(end or count_lines(before))
        return [(first, last, max(0, last - first + 1 + delta))]

    low, high = 0, len(before)
    lines = before.split("\n")
    if start is not None:
        low = sum(len(part) + 1 for part in lines[:start - 1])
    if end is not None:
        high = min(high, sum(len(part) + 1 for part in lines[:end]))
    unix = target.replace("\r\n", "\n")
    for spelling in dict.fromkeys((target, unix, unix.replace("\n", "\r\n"))):
        for lo, hi in ((low, high), (0, len(before))):  # a unique target may sit outside the window
            at = before.find(spelling, lo, hi)
            if at < 0:
                continue
            merged: List[List[int]] = []
            while at >= 0:
                first = before.count("\n", 0, at) + 1
                last = before.count("\n", 0, at + len(spelling) - 1) + 1
                grow = replacement.count("\n") - spelling.count("\n")
                if merged and first <= merged[-1][1]:
                    merged[-1][1] = last
                    merged[-1][2] += grow
                else:
                    merged.append([first, last, grow])
                at = before.find(spelling, at + len(spelling), hi) if replace_all else -1
            return [(a, b, max(0, b - a + 1 + grow)) for a, b, grow in merged]

    # Matched modulo whitespace: the changed block is what differs.
    old, new = before.split("\n"), after.split("\n")
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    last = max(head + 1, len(old) - tail)
    return [(head + 1, last, max(0, last - head + delta))]
