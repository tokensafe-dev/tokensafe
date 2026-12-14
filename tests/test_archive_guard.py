"""Tests for tokensafe.archive_guard (private tools dirs & safe tar/zip extraction)."""

import io
import os
import stat
import tarfile
import tempfile
import unittest
import zipfile

from tokensafe.archive_guard import (
    PrivateDirectoryError,
    UnsafeArchiveError,
    ensure_private_tools_dir,
    safe_extract_tar,
    safe_extract_zip,
)


def _add_tar_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = mode
    tf.addfile(info, io.BytesIO(data))


class TestArchiveGuard(unittest.TestCase):
    def test_private_dir_creation_and_permission_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tools_dir = os.path.join(tmp, "tools")
            ensured = ensure_private_tools_dir(tools_dir)
            self.assertEqual(os.path.realpath(ensured), os.path.realpath(tools_dir))
            if os.name == "posix":
                mode = stat.S_IMODE(os.lstat(ensured).st_mode)
                self.assertEqual(mode & 0o077, 0)

                os.chmod(ensured, 0o775)
                with self.assertRaises(PrivateDirectoryError) as ctx:
                    ensure_private_tools_dir(ensured)
                self.assertEqual(ctx.exception.code, "tools_directory_not_private")

                os.chmod(ensured, 0o700)
                link_dir = os.path.join(tmp, "tools-link")
                os.symlink(ensured, link_dir)
                with self.assertRaises(PrivateDirectoryError) as ctx_link:
                    ensure_private_tools_dir(link_dir)
                self.assertEqual(ctx_link.exception.code, "tools_directory_not_private")

    def test_safe_extract_tar_happy_path_and_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            arc = os.path.join(tmp, "pkg.tar.gz")
            with tarfile.open(arc, "w:gz") as tf:
                _add_tar_bytes(tf, "package/bin/tool.sh", b"#!/bin/sh\necho ok\n", mode=0o755)
                _add_tar_bytes(tf, "package/README.md", b"hello\n")

            dest = os.path.join(tmp, "tools", "mytool")
            res = safe_extract_tar(arc, dest, strip_prefix="package")
            self.assertEqual(res["files"], 2)
            self.assertTrue(os.path.isfile(os.path.join(dest, "bin", "tool.sh")))
            self.assertTrue(os.path.isfile(os.path.join(dest, "README.md")))

    def test_rejects_traversal_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            arc = os.path.join(tmp, "bad.tar.gz")
            with tarfile.open(arc, "w:gz") as tf:
                _add_tar_bytes(tf, "ok.txt", b"ok")
                _add_tar_bytes(tf, "../escape.txt", b"pwn")

            dest = os.path.join(tmp, "tools", "bad")
            with self.assertRaises(UnsafeArchiveError) as ctx:
                safe_extract_tar(arc, dest)
            self.assertEqual(ctx.exception.code, "archive_unsafe")
            self.assertFalse(os.path.exists(dest))
            self.assertFalse(os.path.exists(os.path.join(tmp, "escape.txt")))

    def test_rejects_escaping_symlink_and_allows_internal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            arc_bad = os.path.join(tmp, "bad-sym.tar.gz")
            with tarfile.open(arc_bad, "w:gz") as tf:
                sym = tarfile.TarInfo("bin/python")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "../../../../etc/passwd"
                tf.addfile(sym)

            with self.assertRaises(UnsafeArchiveError):
                safe_extract_tar(arc_bad, os.path.join(tmp, "tools", "s1"), allow_symlinks_within_root=True)

            arc_ok = os.path.join(tmp, "ok-sym.tar.gz")
            with tarfile.open(arc_ok, "w:gz") as tf:
                _add_tar_bytes(tf, "bin/python3.12", b"binary")
                sym = tarfile.TarInfo("bin/python3")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "python3.12"
                tf.addfile(sym)

            dest = os.path.join(tmp, "tools", "s2")
            safe_extract_tar(arc_ok, dest, allow_symlinks_within_root=True)
            self.assertEqual(os.readlink(os.path.join(dest, "bin", "python3")), "python3.12")

    def test_rejects_file_count_and_size_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            arc = os.path.join(tmp, "many.tar.gz")
            with tarfile.open(arc, "w:gz") as tf:
                _add_tar_bytes(tf, "a.txt", b"123456")
                _add_tar_bytes(tf, "b.txt", b"123456")

            with self.assertRaises(UnsafeArchiveError):
                safe_extract_tar(arc, os.path.join(tmp, "tools", "c1"), max_files=1)
            with self.assertRaises(UnsafeArchiveError):
                safe_extract_tar(arc, os.path.join(tmp, "tools", "c2"), max_bytes=10)

    def test_safe_extract_zip_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            zpath = os.path.join(tmp, "bad.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../../evil.txt", "boom")

            with self.assertRaises(UnsafeArchiveError):
                safe_extract_zip(zpath, os.path.join(tmp, "tools", "z1"))


if __name__ == "__main__":
    unittest.main()
