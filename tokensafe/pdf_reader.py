"""PDF text extraction and page rendering for smart_read_file (stage 2.1).

A PDF is not a binary blob to hand over as base64: most documents carry a text
layer, and a page without one (a scanned page) can be rendered to an image
block instead. Both paths are optional-dependency cascades so TokenSafe keeps
its zero-required-deps install:

    text:    pymupdf (fitz) -> pypdf -> ``pdftotext`` CLI
    render:  pymupdf (fitz) -> ``pdftoppm`` CLI -> macOS ``qlmanage``

A machine with none of them gets a one-line hint to ``pip install pymupdf``,
never an ImportError traceback.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional, Tuple

# One call returns at most this many pages and this many characters of text;
# a 300-page manual would otherwise be re-sent on every turn it is in context.
MAX_PAGES_PER_CALL = 20
MAX_TEXT_CHARS = 20000
TEXT_TIMEOUT_S = 20.0
RENDER_TIMEOUT_S = 30.0

_PAGES_RE = re.compile(r"^\s*\d+(\s*-\s*\d+)?(\s*,\s*\d+(\s*-\s*\d+)?)*\s*$|^\s*all\s*$", re.IGNORECASE)


def is_pdf(path: str) -> bool:
    """Extension fast path, or a %PDF- magic header for misnamed files."""
    if os.path.splitext(path)[1].lower() == ".pdf":
        return True
    try:
        with open(path, "rb") as handle:
            return handle.read(5) == b"%PDF-"
    except OSError:
        return False


def parse_pages(spec: object, page_count: Optional[int] = None) -> List[int]:
    """Turn a pages argument into sorted 1-based page numbers.

    Accepts ``1``, ``"1"``, ``"1-3"``, ``"1,4-6"`` or ``"all"``/None/"" (all
    pages). Raises ValueError with a usable hint on anything else; ranges are
    clamped to ``page_count`` when it is known and capped at MAX_PAGES_PER_CALL.
    """
    if spec is None:
        raw = "all"
    elif isinstance(spec, bool):
        raise ValueError("pages must be '1', '1-3', '1,4-6' or 'all'")
    elif isinstance(spec, int):
        raw = str(spec)
    else:
        raw = str(spec).strip()
        if not raw:
            raw = "all"
    if not _PAGES_RE.match(raw):
        raise ValueError(f"invalid pages {spec!r} — use '1', '1-3', '1,4-6' or 'all'")
    if raw.lower() == "all":
        if page_count is None:
            return list(range(1, MAX_PAGES_PER_CALL + 1))
        return list(range(1, min(page_count, MAX_PAGES_PER_CALL) + 1))
    wanted = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            first_s, last_s = (part.strip() for part in chunk.split("-", 1))
            first, last = int(first_s), int(last_s)
            if first < 1 or last < first:
                raise ValueError(f"invalid pages {spec!r} — ranges are 1-based and ascending")
            wanted.update(range(first, last + 1))
        else:
            value = int(chunk)
            if value < 1:
                raise ValueError(f"invalid pages {spec!r} — pages are 1-based")
            wanted.add(value)
    pages = sorted(wanted)
    if page_count is not None:
        pages = [p for p in pages if p <= page_count]
        if not pages:
            raise ValueError(f"page(s) {spec!r} out of range — the document has {page_count} page(s)")
    return pages[:MAX_PAGES_PER_CALL]


def _import_pymupdf():
    """pymupdf first (the new name), legacy fitz second; None when absent."""
    try:
        import pymupdf  # type: ignore
        return pymupdf
    except Exception as _ts_exc:
        _ts_record_swallowed('pdf_reader', _ts_exc)
    try:
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import fitz  # type: ignore
        return fitz
    except Exception:
        return None


def _import_pypdf():
    try:
        import pypdf  # type: ignore
        return pypdf
    except Exception:
        return None


def _pdftotext_bin() -> str:
    return shutil.which("pdftotext") or ""


def _pdftoppm_bin() -> str:
    return shutil.which("pdftoppm") or ""


def _fitz_open(path: str):
    fitz = _import_pymupdf()
    if fitz is None:
        return None
    try:
        return fitz.open(path)
    except Exception:
        return None


def backends_available() -> Dict[str, List[str]]:
    """Which text/render backends this machine has, for doctor and errors."""
    text, render = [], []
    if _import_pymupdf() is not None:
        text.append("pymupdf")
        render.append("pymupdf")
    if _import_pypdf() is not None:
        text.append("pypdf")
    if _pdftotext_bin():
        text.append("pdftotext")
    if _pdftoppm_bin():
        render.append("pdftoppm")
    if os.path.exists("/usr/bin/qlmanage"):
        render.append("qlmanage")
    return {"text": text, "render": render}


def page_count(path: str) -> Optional[int]:
    """Number of pages via pymupdf -> pypdf -> a /Type /Page regex probe."""
    doc = _fitz_open(path)
    if doc is not None:
        try:
            return int(doc.page_count)
        except Exception as _ts_exc:
            _ts_record_swallowed('pdf_reader', _ts_exc)
        finally:
            try:
                doc.close()
            except Exception:
                pass
    pypdf = _import_pypdf()
    if pypdf is not None:
        try:
            return len(pypdf.PdfReader(path).pages)
        except Exception as _ts_exc:
            _ts_record_swallowed('pdf_reader', _ts_exc)
    try:
        with open(path, "rb") as handle:
            blob = handle.read(8 * 1024 * 1024)
        count = len(re.findall(rb"/Type\s*/Page\b", blob))
        return count or None
    except OSError:
        return None


def _join_pages(chunks: List[Tuple[int, str]]) -> str:
    parts = []
    for number, text in chunks:
        cleaned = (text or "").strip("\n")
        parts.append(f"--- page {number} ---\n{cleaned}" if cleaned else f"--- page {number} ---\n(no text on this page)")
    return "\n\n".join(parts)


def _text_pymupdf(path: str, pages: List[int]) -> Optional[List[Tuple[int, str]]]:
    doc = _fitz_open(path)
    if doc is None:
        return None
    try:
        out = []
        for number in pages:
            if number < 1 or number > doc.page_count:
                break
            out.append((number, doc[number - 1].get_text("text") or ""))
        return out
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _text_pypdf(path: str, pages: List[int]) -> Optional[List[Tuple[int, str]]]:
    pypdf = _import_pypdf()
    if pypdf is None:
        return None
    try:
        reader = pypdf.PdfReader(path)
        out = []
        for number in pages:
            if number < 1 or number > len(reader.pages):
                break
            try:
                text = reader.pages[number - 1].extract_text() or ""
            except Exception:
                text = ""
            out.append((number, text))
        return out
    except Exception:
        return None


def _text_pdftotext(path: str, pages: List[int]) -> Optional[List[Tuple[int, str]]]:
    binary = _pdftotext_bin()
    if not binary or not pages:
        return None
    out: List[Tuple[int, str]] = []
    # One invocation per contiguous run so "1-3,7" costs two processes, not four.
    runs: List[List[int]] = []
    for number in pages:
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    for run in runs:
        try:
            proc = subprocess.run(
                [binary, "-enc", "UTF-8", "-f", str(run[0]), "-l", str(run[-1]), path, "-"],
                capture_output=True, timeout=TEXT_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        raw = proc.stdout.decode("utf-8", errors="replace")
        pieces = raw.split("\f")
        for offset, number in enumerate(run):
            out.append((number, pieces[offset] if offset < len(pieces) else ""))
    return out


def extract_text(
    path: str,
    pages: object = None,
    max_chars: int = MAX_TEXT_CHARS,
) -> Dict[str, object]:
    """Extract the text layer of ``pages`` (default: all pages).

    Returns ``{"success": True, backend, pages, page_count, text, chars,
    truncated, no_text_layer}`` or ``{"success": False, error, no_backend}``.
    """
    count = page_count(path)
    try:
        wanted = parse_pages(pages, count)
    except ValueError as exc:
        return {"success": False, "error": str(exc), "no_backend": False, "page_count": count}
    if not wanted:
        return {"success": False, "error": "no pages selected", "no_backend": False, "page_count": count}
    if count is not None:
        wanted = [p for p in wanted if p <= count]
    last_error = ""
    for name, fn in (("pymupdf", _text_pymupdf), ("pypdf", _text_pypdf), ("pdftotext", _text_pdftotext)):
        try:
            chunks = fn(path, wanted)
        except Exception as exc:  # a broken backend should not hide the next one
            last_error = f"{name}: {exc}"
            chunks = None
        if chunks is None:
            continue
        full = _join_pages(chunks)
        text = full
        truncated = False
        if max_chars and len(text) > max_chars:
            text = text[:max_chars].rstrip() + "\n… [PDF text truncated; pass pages='N-M' for the rest]"
            truncated = True
        no_text_layer = not any((chunk[1] or "").strip() for chunk in chunks)
        return {
            "success": True,
            "backend": name,
            "pages": [number for number, _ in chunks],
            "page_count": count,
            "text": text,
            "full_text": full,
            "chars": len(text),
            "truncated": truncated,
            "no_text_layer": no_text_layer,
        }
    error = "no PDF text backend available — install pymupdf (`pip install pymupdf`)"
    if last_error:
        error += f" (last backend error: {last_error})"
    return {"success": False, "error": error, "no_backend": True, "page_count": count}


def _render_pymupdf(path: str, page: int, max_edge: int) -> Optional[Dict[str, object]]:
    fitz = _import_pymupdf()
    if fitz is None:
        return None
    doc = _fitz_open(path)
    if doc is None:
        return None
    try:
        if page < 1 or page > doc.page_count:
            return None
        target = doc[page - 1]
        rect = target.rect
        longest = max(float(rect.width or 0), float(rect.height or 0))
        zoom = (max_edge / longest) if longest > max_edge else 1.0
        pix = target.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        data = pix.tobytes("png")
        return {"success": True, "backend": "pymupdf", "data": data,
                "width": int(pix.width), "height": int(pix.height), "page": page}
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _render_pdftoppm(path: str, page: int, max_edge: int) -> Optional[Dict[str, object]]:
    binary = _pdftoppm_bin()
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "-png", "-f", str(page), "-l", str(page), "-singlefile",
             "-scale-to", str(int(max_edge)), path],  # no output root = stdout; "-" wrote ./-.png
            capture_output=True, timeout=RENDER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        return None
    width, height = _png_dimensions(proc.stdout) or (0, 0)
    return {"success": True, "backend": "pdftoppm", "data": proc.stdout,
            "width": width, "height": height, "page": page}


def _render_qlmanage(path: str, page: int, max_edge: int) -> Optional[Dict[str, object]]:
    binary = shutil.which("qlmanage")
    if not binary or page != 1:
        return None
    tmp = tempfile.mkdtemp(prefix="tokensafe_pdf_ql_")
    try:
        dest = os.path.join(tmp, "page.png")
        try:
            subprocess.run(
                [binary, "-t", "-s", str(int(max_edge)), "-o", tmp, path],
                capture_output=True, timeout=RENDER_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        produced = [name for name in os.listdir(tmp) if name.endswith(".png")]
        if not produced:
            return None
        with open(os.path.join(tmp, produced[0]), "rb") as handle:
            data = handle.read()
        width, height = _png_dimensions(data) or (0, 0)
        return {"success": True, "backend": "qlmanage", "data": data,
                "width": width, "height": height, "page": page}
    except OSError:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _png_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    try:
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        return (width, height) if width and height else None
    except Exception:
        return None


def render_page(path: str, page: int = 1, max_edge: int = 1024) -> Dict[str, object]:
    """Render one page to PNG bytes via pymupdf -> pdftoppm -> qlmanage."""
    try:
        number = int(page)
    except (TypeError, ValueError):
        return {"success": False, "error": f"invalid page {page!r} — pages are 1-based"}
    if number < 1:
        return {"success": False, "error": f"invalid page {page!r} — pages are 1-based"}
    max_edge = max(256, min(int(max_edge or 1024), 2048))
    for name, fn in (("pymupdf", _render_pymupdf), ("pdftoppm", _render_pdftoppm), ("qlmanage", _render_qlmanage)):
        try:
            result = fn(path, number, max_edge)
        except Exception:
            result = None
        if result and result.get("success"):
            return result
    count = page_count(path)
    if count is not None and number > count:
        return {"success": False, "error": f"page {number} out of range — the document has {count} page(s)"}
    return {
        "success": False,
        "error": "no PDF render backend available — install pymupdf (`pip install pymupdf`) or poppler-utils for pdftoppm",
    }
