"""Binary and image detection shared by hooks, MCP tools and command filters.

A read of a PNG/`.blend`/`.glb` must never be routed through the text slicer:
counting newline bytes in a binary file produces a meaningless "line window"
and a fake TOOL_READ saving.  The extension set is a fast path; a NUL/UTF-8
probe covers extensionless binaries and mislabelled assets.
"""

import os
from typing import Optional

# One table for every caller: the MCP peek, the proxy shim and the binary
# detector. Each kept its own copy before and drifted (.tif/.tiff was binary to
# one and unknown to the others).
IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}

# Recognised as images, decodable only when a plugin exists (Pillow with
# pillow-heif, or macOS sips for HEIC).
OPTIONAL_IMAGE_MIME = {
    ".heic": "image/heic",
    ".avif": "image/avif",
}

IMAGE_EXTENSIONS = frozenset(set(IMAGE_MIME) | set(OPTIONAL_IMAGE_MIME))

# Formats every vision provider accepts inline. Anything else (tiff, heic,
# avif, bmp, ico) must be re-encoded to one of these before it travels as
# an image block, or the upstream rejects the whole request.
VISION_MIME = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


def is_vision_mime(mime: str) -> bool:
    """True for a MIME type a vision provider takes as-is."""
    return str(mime or "").strip().lower() in VISION_MIME


def image_mime_for(path: str) -> str:
    """MIME type for an image path; application/octet-stream for anything else."""
    ext = _ext(path)
    return IMAGE_MIME.get(ext) or OPTIONAL_IMAGE_MIME.get(ext) or "application/octet-stream"

# Formats whose text representation is the payload (glTF JSON, OBJ, PLY, SVG).
# They must NOT be treated as binary even though they may contain long data.
TEXT_ASSET_EXTENSIONS = frozenset({".gltf", ".obj", ".ply", ".svg", ".mtl", ".usda", ".usdc"})

# Known-text formats: skip the 8 KB probe on the hot read path.
TEXT_EXTENSIONS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".cpp", ".cc", ".cxx",
    ".h", ".hpp", ".c", ".m", ".mm", ".swift", ".rb", ".php", ".scala",
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".sql",
    ".html", ".htm", ".css", ".scss", ".sass", ".less",
    ".json", ".jsonc", ".json5", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".md", ".mdx", ".txt", ".xml", ".plist", ".env", ".lock",
})

# Known-binary formats.  Extension matching is case-insensitive.
BINARY_EXTENSIONS = frozenset({
    # images / video
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".ico",
    ".exr", ".hdr", ".mp4", ".webm", ".mov", ".avi", ".mkv",
    # 3D / DCC
    ".blend", ".blend1", ".glb", ".fbx", ".dae", ".3ds", ".stl",
    # archives / documents
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar",
    ".pdf", ".docx", ".xlsx", ".pptx",
    # fonts / native libraries / bytecode
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a",
    ".pyc", ".pyo", ".class", ".jar", ".wasm",
})


def _ext(path: str) -> str:
    return os.path.splitext(str(path or ""))[1].lower()


def is_image_file(path: str) -> bool:
    """True for formats the vision downscaler understands."""
    return _ext(path) in IMAGE_EXTENSIONS


def is_binary_file(path: str, probe_bytes: int = 8192) -> bool:
    """True when `path` is a binary asset and must not be text-sliced.

    Fast path by extension, then a NUL/UTF-8 probe.  Missing/unreadable files
    are reported as non-binary so the caller's own error path handles them.
    """
    ext = _ext(path)
    if ext in TEXT_ASSET_EXTENSIONS or ext in TEXT_EXTENSIONS:
        return False
    if ext in BINARY_EXTENSIONS:
        return True
    try:
        with open(path, "rb") as handle:
            chunk = handle.read(max(1, int(probe_bytes)))
    except OSError:
        return False
    if not chunk:
        return False
    if b"\x00" in chunk:
        return True
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def is_text_file(path: str) -> bool:
    """Inverse of :func:`is_binary_file` for an existing regular file."""
    try:
        return os.path.isfile(path) and not is_binary_file(path)
    except OSError:
        return False


def describe_binary(path: str) -> str:
    """Small human-readable label for error messages."""
    ext = _ext(path) or "no extension"
    try:
        size = os.path.getsize(path)
        return f"{ext}, {size:,} bytes"
    except OSError:
        return ext
