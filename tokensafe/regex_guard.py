"""Runs a caller's regex so that it can always be stopped.

Python's `re` backtracks and holds the GIL for the whole of one match: a
pattern such as `(a+)+$` on one unlucky line froze the entire MCP server, and
no thread, timer or cancellation could reach it. Patterns that can repeat are
matched in a child process that ends itself at the search deadline.
"""
from __future__ import annotations

import marshal
import re
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Union

_MAX_REMEMBERED = 50_000

# The parent kills the child at the deadline. SIGALRM's default action does the
# same from the kernel if the parent is gone by then (Windows has no SIGALRM).
# Not faulthandler.dump_traceback_later(exit=True): it walks the running
# thread's frames without the GIL and can segfault, which macOS reports to the
# user as "Python quit unexpectedly".
_WORKER = """
import marshal, re, signal, struct, sys
if hasattr(signal, "setitimer"):
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.setitimer(signal.ITIMER_REAL, float(sys.argv[1]))
read, out = sys.stdin.buffer.read, sys.stdout.buffer
def take():
    head = read(4)
    return marshal.loads(read(struct.unpack(">I", head)[0])) if len(head) == 4 else None
source, flags = take()
search = re.compile(source, flags).search
while True:
    texts = take()
    if texts is None:
        break
    found = (search(text) for text in texts)
    body = marshal.dumps([m.span() if m else None for m in found])
    out.write(struct.pack(">I", len(body)) + body)
    out.flush()
"""


class RegexStopped(Exception):
    """The regex did not finish: out of time, or its process could not run."""

    def __init__(self, timed_out: bool):
        super().__init__("regex time limit reached" if timed_out else "regex process failed")
        self.timed_out = timed_out


class Hit(NamedTuple):
    """The part of `re.Match` the searches use."""

    text: str
    span: Any

    def start(self) -> int:
        return self.span[0]

    def end(self) -> int:
        return self.span[1]

    def group(self, _index: int = 0) -> str:
        return self.text[self.span[0]:self.span[1]]


class GuardedPattern:
    """`search()` like a compiled pattern; raises RegexStopped at the deadline."""

    def __init__(self, source: str, flags: int, seconds: float):
        self._spec = (source, int(flags))
        self._seconds = max(0.1, seconds)
        self._deadline = time.monotonic() + self._seconds
        self._proc: Optional[subprocess.Popen] = None
        self._timer: Optional[threading.Timer] = None
        self._seen: Dict[str, Any] = {}

    def _send(self, payload: Any) -> None:
        body = marshal.dumps(payload)
        self._proc.stdin.write(struct.pack(">I", len(body)) + body)
        self._proc.stdin.flush()

    def prefetch(self, texts: Iterable[str]) -> None:
        """Match many texts in one round trip; later `search()` calls reuse it."""
        wanted = [t for t in dict.fromkeys(texts) if t not in self._seen]
        if not wanted:
            return
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise RegexStopped(True)
        try:
            if self._proc is None:
                self._proc = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-c", _WORKER, str(left)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                self._timer = threading.Timer(left, self._proc.kill)
                self._timer.daemon = True
                self._timer.start()
                self._send(self._spec)
            self._send(wanted)
            head = self._proc.stdout.read(4)
            size = struct.unpack(">I", head)[0] if len(head) == 4 else -1
            body = self._proc.stdout.read(size) if size >= 0 else b""
        except (OSError, ValueError, RuntimeError):
            size, body = -1, b""
        if size < 0 or len(body) != size:
            self.close()
            raise RegexStopped(time.monotonic() >= self._deadline - 0.1)
        if len(self._seen) + len(wanted) > _MAX_REMEMBERED:
            self._seen.clear()
        self._seen.update(zip(wanted, marshal.loads(body)))

    def search(self, text: str) -> Optional[Hit]:
        if text not in self._seen:
            self.prefetch([text])
        span = self._seen[text]
        return Hit(text, span) if span else None

    def close(self) -> None:
        proc, self._proc = self._proc, None
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        if proc is None:
            return
        proc.kill()
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except OSError:
                pass
        proc.wait()


def compile_guarded(source: str, flags: int, seconds: float) -> Union["re.Pattern[str]", GuardedPattern]:
    """Compile (re.error as usual). Without a quantifier nothing can blow up,
    so those patterns stay in process."""
    compiled = re.compile(source, flags)
    return GuardedPattern(source, flags, seconds) if any(c in source for c in "*+?{") else compiled


def prefetch(pattern: Any, texts: List[str]) -> None:
    if isinstance(pattern, GuardedPattern):
        pattern.prefetch(texts)


def close(pattern: Any) -> None:
    if isinstance(pattern, GuardedPattern):
        pattern.close()


def stopped_note(stopped: RegexStopped, where: str) -> str:
    """What the caller must know: where it ended and what was not searched."""
    if not stopped.timed_out:
        return (f"_The regex process failed at `{where}`; that file and everything after it were not "
                "searched. Retry, or search literally (use_regex=false)._")
    return (f"_The regex ran out of time in `{where}`; that file and everything after it were not searched. "
            "Avoid nested repeats like (a+)+, narrow `path`, or search literally (use_regex=false)._")
