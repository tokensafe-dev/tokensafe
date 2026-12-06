"""Compact Blender CLI / headless render logs.

A render log is mostly per-frame progress (`Fra:… | Time:…`) plus a
`Saved:` line per frame.  Plain head/tail folding hides the one thing that
matters: a Python traceback.  Blender also exits 0 on a `--python` exception,
so the reducer reports FAILED independently of the process return code.
"""

import re
from typing import Tuple

_PROGRESS_RE = re.compile(r"^(?:Fra:|Saved:|\s*\| Time:|\s*INFO|\s*Info:|\s*Syncing|\s*Writing|\s*Rendering|\s*Sample )", re.I)
_KEEP_RE = re.compile(
    r"(Read blend|Saved:|Error|Traceback|Warning|Blender quit|^\s*File \"|"
    r"^(?:TypeError|KeyError|NameError|AttributeError|ValueError|RuntimeError|"
    r"StopIteration|ImportError|ModuleNotFoundError|Exception)\b)",
    re.I,
)
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\)", re.I)
_EXC_RE = re.compile(
    r"^((?:[A-Za-z_][\w.]*)?(?:Error|Exception)|StopIteration|KeyError|NameError|"
    r"TypeError|AttributeError|ValueError|RuntimeError|ImportError|ModuleNotFoundError):\s*(.*)$"
)
_SAVED_RE = re.compile(r"^Saved:\s*'?([^']+)'?", re.I)


class BlenderLogReducer:
    """Folds a Blender log into a verdict plus error/context lines."""

    @staticmethod
    def detect(cmd: str, raw: str) -> bool:
        text = f"{cmd or ''}\n{raw or ''}"
        if re.search(r"\bblender(?:\.app/contents/macos/blender)?\b", text, re.I) and (
            "--background" in text or "--python" in text or "--python-expr" in text
        ):
            return True
        return bool(
            re.search(r"^Blender \d", raw or "", re.M)
            or "Read blend:" in (raw or "")
            or re.search(r"^Fra:\d+", raw or "", re.M)
        )

    @staticmethod
    def reduce(raw: str, returncode: int = 0) -> Tuple[str, bool]:
        """Returns (compact_text, was_reduced)."""
        text = raw or ""
        if not text.strip():
            return text, False
        lines = text.splitlines()
        if not BlenderLogReducer.detect("", text) and not _TRACEBACK_RE.search(text):
            return text, False

        saved = [m.group(1) for m in (_SAVED_RE.match(ln.strip()) for ln in lines) if m]
        frames = sum(1 for ln in lines if ln.lstrip().startswith("Fra:"))
        kept = []
        in_traceback = False
        traceback_lines = 0
        exception = ""
        for line in lines:
            stripped = line.strip()
            if _TRACEBACK_RE.search(line):
                in_traceback = True
                traceback_lines = 0
                kept.append(line)
                continue
            if in_traceback:
                kept.append(line)
                traceback_lines += 1
                match = _EXC_RE.match(stripped)
                if match:
                    exception = f"{match.group(1)}: {match.group(2)}".strip(": ")
                    in_traceback = False
                if traceback_lines > 40:
                    in_traceback = False
                continue
            if _PROGRESS_RE.match(stripped) and not _KEEP_RE.search(stripped):
                continue
            if _KEEP_RE.search(stripped):
                kept.append(line)

        # De-duplicate consecutive repeats while preserving order.
        deduped = []
        for line in kept:
            if not deduped or deduped[-1] != line:
                deduped.append(line)

        failed = bool(exception) or bool(_TRACEBACK_RE.search(text)) or returncode != 0
        if failed:
            verdict = f"blender: FAILED · {exception or 'traceback / non-zero exit'}"
        else:
            verdict = f"blender: {frames or len(saved)} frames, {len(saved)} saved · OK"
        body = "\n".join(deduped)
        compact = f"{verdict}\n{body}".strip()
        return compact, True
