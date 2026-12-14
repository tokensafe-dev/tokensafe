"""Private cache directory and safe archive extraction helpers.

Protects tool/runtime cache directories against shared-write hijacking
(`tools_directory_not_private`) and prevents tar/zip extraction vulnerabilities
such as path traversal, device nodes, escaping symlinks, and archive bombs
(`archive_unsafe`). Uses only the Python standard library.
"""

from __future__ import annotations

import os
import posixpath
import shutil
import stat
import tarfile
import tempfile
import zipfile
from typing import Any, Dict, List, Optional

DEFAULT_MAX_FILES = 10_000
DEFAULT_MAX_BYTES = 1_073_741_824  # 1 GiB


class ArchiveGuardError(RuntimeError):
    """Base error raised when a cache directory or archive violates safety rules."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class PrivateDirectoryError(ArchiveGuardError):
    """Raised when a tools/cache directory is shared-writable, symlinked, or foreign-owned."""

    def __init__(self, message: str):
        super().__init__("tools_directory_not_private", message)


class UnsafeArchiveError(ArchiveGuardError):
    """Raised when an archive contains unsafe members or exceeds size/count limits."""

    def __init__(self, message: str):
        super().__init__("archive_unsafe", message)


def ensure_private_tools_dir(path: str, *, create: bool = True) -> str:
    """Verify (and optionally create) a private tools cache directory.

    On POSIX systems, refuses directories that are symlinks, owned by another UID,
    or writable by group/others (`mode & 0o022 != 0`). On Windows, refuses
    symlinks/reparse points while leaving NTFS ACLs intact.
    """
    abs_path = os.path.abspath(os.path.expanduser(path))
    if os.path.lexists(abs_path):
        st = os.lstat(abs_path)
        if stat.S_ISLNK(st.st_mode):
            raise PrivateDirectoryError(f"tools directory must not be a symlink: {abs_path}")
        if not stat.S_ISDIR(st.st_mode):
            raise PrivateDirectoryError(f"tools path exists and is not a directory: {abs_path}")
        if os.name == "posix":
            uid = os.getuid()
            if st.st_uid != uid:
                raise PrivateDirectoryError(
                    f"tools directory owned by uid {st.st_uid}, expected {uid}: {abs_path}"
                )
            if (st.st_mode & 0o022) != 0:
                raise PrivateDirectoryError(
                    f"tools directory must not be writable by group or others (mode {oct(stat.S_IMODE(st.st_mode))}): {abs_path}"
                )
        return abs_path

    if not create:
        raise PrivateDirectoryError(f"tools directory does not exist: {abs_path}")

    parent = os.path.dirname(abs_path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    if os.path.lexists(parent) and stat.S_ISLNK(os.lstat(parent).st_mode):
        raise PrivateDirectoryError(f"tools parent directory must not be a symlink: {parent}")

    os.makedirs(abs_path, mode=0o700, exist_ok=True)
    if os.name == "posix":
        # Enforce 0o700 regardless of the process umask.
        os.chmod(abs_path, 0o700)
        st = os.lstat(abs_path)
        if st.st_uid != os.getuid() or (st.st_mode & 0o022) != 0:
            raise PrivateDirectoryError(f"created tools directory failed privacy check: {abs_path}")
    return abs_path


def _normalize_member_path(raw_name: str, strip_prefix: Optional[str] = None) -> str:
    if "\x00" in raw_name:
        raise UnsafeArchiveError("archive member name contains NUL byte")
    name = raw_name.replace("\\", "/")
    if not name or name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
        raise UnsafeArchiveError(f"archive member uses absolute path: {raw_name!r}")

    parts = [p for p in name.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise UnsafeArchiveError(f"archive member uses parent traversal: {raw_name!r}")

    if strip_prefix:
        prefix_parts = [p for p in strip_prefix.strip("/").split("/") if p]
        if parts[: len(prefix_parts)] != prefix_parts:
            raise UnsafeArchiveError(
                f"archive member {raw_name!r} is outside required prefix {strip_prefix!r}"
            )
        parts = parts[len(prefix_parts) :]

    return posixpath.join(*parts) if parts else ""


def _resolve_symlink_inside_root(rel_link_dir: str, linkname: str) -> str:
    if "\x00" in linkname or not linkname:
        raise UnsafeArchiveError(f"invalid symlink target: {linkname!r}")
    target = linkname.replace("\\", "/")
    if target.startswith("/") or (len(target) >= 2 and target[1] == ":"):
        raise UnsafeArchiveError(f"symlink points to absolute path: {linkname!r}")
    joined = posixpath.normpath(posixpath.join(rel_link_dir, target)) if rel_link_dir else posixpath.normpath(target)
    if joined == ".." or joined.startswith("../"):
        raise UnsafeArchiveError(f"symlink escapes archive root: {linkname!r}")
    return joined


def validate_tar_members(
    tf: tarfile.TarFile,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allow_symlinks_within_root: bool = False,
    strip_prefix: Optional[str] = None,
) -> List[tuple]:
    """Validate all members of an open TarFile before any disk write occurs."""
    validated: List[tuple] = []
    seen_paths = set()
    total_files = 0
    total_bytes = 0

    for member in tf.getmembers():
        rel = _normalize_member_path(member.name, strip_prefix=strip_prefix)
        if not rel:
            if member.isdir():
                continue
            raise UnsafeArchiveError(f"non-directory member collapses to empty path: {member.name!r}")

        if rel in seen_paths:
            raise UnsafeArchiveError(f"duplicate archive member path: {rel!r}")
        seen_paths.add(rel)

        if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
            raise UnsafeArchiveError(f"device or FIFO member not allowed: {rel!r}")
        if member.islnk():
            raise UnsafeArchiveError(f"hardlink member not allowed: {rel!r}")
        if member.issym():
            if not allow_symlinks_within_root:
                raise UnsafeArchiveError(f"symlink member not allowed: {rel!r}")
            _resolve_symlink_inside_root(posixpath.dirname(rel), member.linkname)
        elif not (member.isdir() or member.isreg()):
            raise UnsafeArchiveError(f"unsupported tar member type for {rel!r}")

        if member.size < 0:
            raise UnsafeArchiveError(f"negative member size for {rel!r}")

        total_files += 1
        if total_files > max_files:
            raise UnsafeArchiveError(f"archive exceeds max file limit ({max_files})")
        if member.isreg():
            total_bytes += int(member.size)
            if total_bytes > max_bytes:
                raise UnsafeArchiveError(f"archive exceeds max uncompressed size ({max_bytes} bytes)")

        validated.append((member, rel))

    return validated


def safe_extract_tar(
    archive_path: str,
    dest_dir: str,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allow_symlinks_within_root: bool = False,
    strip_prefix: Optional[str] = None,
    private_tools_parent: bool = True,
) -> Dict[str, Any]:
    """Safely inspect and extract a tar/tar.gz archive into `dest_dir`."""
    abs_dest = os.path.abspath(dest_dir)
    parent = os.path.dirname(abs_dest)
    if private_tools_parent:
        ensure_private_tools_dir(parent, create=True)
    else:
        os.makedirs(parent, exist_ok=True)

    if os.path.lexists(abs_dest) and stat.S_ISLNK(os.lstat(abs_dest).st_mode):
        raise PrivateDirectoryError(f"destination must not be a symlink: {abs_dest}")

    try:
        tf_ctx = tarfile.open(archive_path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise UnsafeArchiveError(f"cannot read tar archive: {exc}") from exc

    with tf_ctx as tf:
        members = validate_tar_members(
            tf,
            max_files=max_files,
            max_bytes=max_bytes,
            allow_symlinks_within_root=allow_symlinks_within_root,
            strip_prefix=strip_prefix,
        )

        staging = tempfile.mkdtemp(prefix=".extract-", dir=parent)
        if os.name == "posix":
            os.chmod(staging, 0o700)
        file_count = 0
        byte_count = 0
        try:
            for member, rel in members:
                out_path = os.path.join(staging, *rel.split("/"))
                real_out = os.path.realpath(os.path.dirname(out_path))
                real_stage = os.path.realpath(staging)
                if real_out != real_stage and not real_out.startswith(real_stage + os.sep):
                    raise UnsafeArchiveError(f"resolved path escapes staging root: {rel!r}")

                if member.isdir():
                    os.makedirs(out_path, exist_ok=True)
                    continue
                if member.issym():
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    os.symlink(member.linkname, out_path)
                    file_count += 1
                    continue

                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise UnsafeArchiveError(f"could not read file payload for {rel!r}")
                with src, open(out_path, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=65_536)
                if os.name == "posix":
                    # Strip setuid/setgid/sticky and group/other write bits.
                    safe_mode = (member.mode & 0o755) or 0o644
                    os.chmod(out_path, safe_mode & ~0o022)
                file_count += 1
                byte_count += int(member.size)

            if os.path.exists(abs_dest):
                shutil.rmtree(abs_dest)
            os.replace(staging, abs_dest)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    return {"directory": abs_dest, "files": file_count, "bytes": byte_count}


def safe_extract_zip(
    archive_path: str,
    dest_dir: str,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    strip_prefix: Optional[str] = None,
    private_tools_parent: bool = True,
) -> Dict[str, Any]:
    """Safely inspect and extract a zip archive into `dest_dir`."""
    abs_dest = os.path.abspath(dest_dir)
    parent = os.path.dirname(abs_dest)
    if private_tools_parent:
        ensure_private_tools_dir(parent, create=True)
    else:
        os.makedirs(parent, exist_ok=True)

    if os.path.lexists(abs_dest) and stat.S_ISLNK(os.lstat(abs_dest).st_mode):
        raise PrivateDirectoryError(f"destination must not be a symlink: {abs_dest}")

    try:
        zf_ctx = zipfile.ZipFile(archive_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise UnsafeArchiveError(f"cannot read zip archive: {exc}") from exc

    with zf_ctx as zf:
        entries: List[tuple] = []
        seen = set()
        total_files = 0
        total_bytes = 0
        for info in zf.infolist():
            rel = _normalize_member_path(info.filename, strip_prefix=strip_prefix)
            if not rel:
                if info.is_dir():
                    continue
                raise UnsafeArchiveError(f"non-directory zip entry collapses to empty path: {info.filename!r}")
            if rel in seen:
                raise UnsafeArchiveError(f"duplicate zip member path: {rel!r}")
            seen.add(rel)
            # Reject symlinks encoded in POSIX external attributes (0o120000).
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise UnsafeArchiveError(f"zip symlink member not allowed: {rel!r}")
            if info.file_size < 0:
                raise UnsafeArchiveError(f"negative zip entry size for {rel!r}")
            total_files += 1
            if total_files > max_files:
                raise UnsafeArchiveError(f"archive exceeds max file limit ({max_files})")
            if not info.is_dir():
                total_bytes += int(info.file_size)
                if total_bytes > max_bytes:
                    raise UnsafeArchiveError(f"archive exceeds max uncompressed size ({max_bytes} bytes)")
            entries.append((info, rel))

        staging = tempfile.mkdtemp(prefix=".extract-", dir=parent)
        if os.name == "posix":
            os.chmod(staging, 0o700)
        file_count = 0
        byte_count = 0
        try:
            for info, rel in entries:
                out_path = os.path.join(staging, *rel.split("/"))
                if info.is_dir():
                    os.makedirs(out_path, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with zf.open(info, "r") as src, open(out_path, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=65_536)
                file_count += 1
                byte_count += int(info.file_size)

            if os.path.exists(abs_dest):
                shutil.rmtree(abs_dest)
            os.replace(staging, abs_dest)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    return {"directory": abs_dest, "files": file_count, "bytes": byte_count}
