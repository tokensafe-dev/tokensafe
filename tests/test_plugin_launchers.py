"""Plugin launcher Python resolution tests (POSIX and Windows layouts)."""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MCP_LAUNCHER = PROJECT_ROOT / "bin" / "tokensafe-mcp"
HOOK_LAUNCHER = PROJECT_ROOT / "bin" / "tokensafe-claude-hook"
BLOCK_START = "# >>> resolve-python >>>"
BLOCK_END = "# <<< resolve-python <<<"


def extract_block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    begin = text.index(BLOCK_START)
    stop = text.index(BLOCK_END) + len(BLOCK_END)
    return text[begin:stop]


def write_executable(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class PluginLaunchersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sh = shutil.which("sh")
        if not self.sh:
            self.skipTest("sh is not available")
        self.block = extract_block(MCP_LAUNCHER)
        self.tmp = Path(tempfile.mkdtemp(prefix="ts-launcher-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "tokensafe-home"
        self.home.mkdir()
        self.empty_path = self.tmp / "empty-bin"
        self.empty_path.mkdir()

    def run_resolver(self, body: str = "ts_find_python && printf 'PY=%s\\n' \"$PY\"") -> subprocess.CompletedProcess[str]:
        lib = self.tmp / "resolve.sh"
        lib.write_text(self.block + "\n", encoding="utf-8")
        script = 'set -eu\n. "$1"\n' + textwrap.dedent(body)
        env = {
            "HOME": str(self.tmp),
            "TOKENSAFE_HOME": str(self.home),
            "PATH": f"{self.empty_path}{os.pathsep}/usr/bin{os.pathsep}/bin",
        }
        return subprocess.run(
            [self.sh, "-c", script, "sh", str(lib)],
            cwd=str(self.tmp),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_both_launchers_share_identical_resolve_block(self) -> None:
        self.assertEqual(extract_block(MCP_LAUNCHER), extract_block(HOOK_LAUNCHER))

    def test_finds_windows_venv_python_exe(self) -> None:
        exe = write_executable(self.home / "venv" / "Scripts" / "python.exe")
        (self.home / "venv" / "pyvenv.cfg").write_text("version = 3.12.16\n", encoding="utf-8")

        result = self.run_resolver()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"PY={exe}")

    def test_finds_windows_managed_runtime_python_exe(self) -> None:
        old_dir = self.home / "runtime" / "3.12.8-20250106"
        new_dir = self.home / "runtime" / "3.12.16-20261124"
        write_executable(old_dir / "python" / "python.exe")
        (old_dir / ".complete").write_text("old\n", encoding="utf-8")
        new_exe = write_executable(new_dir / "python" / "python.exe")
        (new_dir / ".complete").write_text("new\n", encoding="utf-8")

        result = self.run_resolver()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"PY={new_exe}")

    def test_prefers_posix_venv_python_over_windows_exe(self) -> None:
        posix_exe = write_executable(self.home / "venv" / "bin" / "python3")
        write_executable(self.home / "venv" / "Scripts" / "python.exe")
        (self.home / "venv" / "pyvenv.cfg").write_text("version = 3.12.16\n", encoding="utf-8")

        result = self.run_resolver()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"PY={posix_exe}")


if __name__ == "__main__":
    unittest.main()
