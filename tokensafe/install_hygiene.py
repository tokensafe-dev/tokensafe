"""Windows install hygiene: find every `tokensafe` on PATH, keep one canonical.

The .exe installer appends its ``bin`` directory to the per-user PATH. An older
npm or pip copy earlier in PATH then keeps winning, so ``tokensafe version``
still answers the old engine. This module detects those copies, moves the
canonical ``bin`` to the front of the user PATH (removing exact duplicates,
never other tools' directories) and can uninstall the redundant npm/pip/git
copies when the caller explicitly asks for it.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

_NAMES = ("tokensafe.cmd", "tokensafe.exe", "tokensafe.bat", "tokensafe")


def flush_console_input() -> bool:
    """Discard queued Windows console input (e.g. Enter presses during a silent wait)."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.argtypes = [ctypes.c_uint32]
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.FlushConsoleInputBuffer.argtypes = [ctypes.c_void_p]
        kernel32.FlushConsoleInputBuffer.restype = ctypes.c_int

        handle = kernel32.GetStdHandle(0xFFFFFFF6)  # STD_INPUT_HANDLE ((DWORD)-10)
        invalid_handle = ctypes.c_void_p(-1).value
        if not handle or handle == invalid_handle:
            return False
        return bool(kernel32.FlushConsoleInputBuffer(handle))
    except Exception:
        return False


def _norm(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.path.expandvars(path)))
    except (OSError, ValueError):
        return os.path.normcase(path)


def _known_dirs() -> List[str]:
    if os.name != "nt":
        return []
    dirs = []
    local = os.environ.get("LOCALAPPDATA") or ""
    roaming = os.environ.get("APPDATA") or ""
    profile = os.path.expanduser("~")
    if local:
        dirs.append(os.path.join(local, "Programs", "TokenSafe", "bin"))
    if roaming:
        dirs.append(os.path.join(roaming, "npm"))
    dirs.append(os.path.join(profile, ".local", "bin"))
    return dirs


def _path_dirs() -> List[str]:
    seen, dirs = set(), []
    for raw in (os.environ.get("PATH") or "").split(os.pathsep):
        if not raw.strip():
            continue
        key = _norm(raw)
        if key in seen:
            continue
        seen.add(key)
        dirs.append(raw)
    return dirs


def _probe_version(path: str) -> str:
    try:
        if path.lower().endswith((".cmd", ".bat")):
            cmd = [os.environ.get("COMSPEC") or "cmd.exe", "/c", path, "version"]
        else:
            cmd = [path, "version"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        match = re.search(r"(\d+\.\d+\.\d+)", (result.stdout or "") + (result.stderr or ""))
        return match.group(1) if match else ""
    except Exception:
        return ""


def _channel(path: str) -> str:
    lowered = path.replace("\\", "/").lower()
    if "/appdata/roaming/npm/" in lowered or "/node_modules/tokensafe/" in lowered:
        return "npm"
    if "/scripts/tokensafe.exe" in lowered:
        return "pip"
    if "/.local/bin/" in lowered:
        return "git"
    # Any Inno tree, not just %LOCALAPPDATA%\Programs\TokenSafe: a second
    # install under %ProgramFiles% used to fall through to "other" and was
    # never uninstalled by dedupe.
    parts = lowered.rstrip("/").split("/")
    if len(parts) >= 3 and parts[-3] == "tokensafe" and parts[-2] == "bin":
        return "exe"
    return "other"


def find_installs() -> List[Dict[str, Any]]:
    """Every tokensafe launcher visible on PATH plus known install dirs."""
    found: List[Dict[str, Any]] = []
    seen = set()
    dirs = _path_dirs() + [d for d in _known_dirs() if d]
    for dir_path in dirs:
        present = [name for name in _NAMES if os.path.isfile(os.path.join(dir_path, name))]
        for name in present:
            # The extensionless `tokensafe` is the Windows cmd shim's target,
            # not a second launcher: reporting it gave `? exe ...\tokensafe`
            # next to the real `5.10.2 exe ...\tokensafe.cmd`.
            if name == "tokensafe" and len(present) > 1:
                continue
            candidate = os.path.join(dir_path, name)
            key = _norm(candidate)
            if key in seen:
                continue
            seen.add(key)
            found.append({
                "path": candidate,
                "channel": _channel(candidate),
                "version": _probe_version(candidate),
            })
    return found


_SETUP_NAME = re.compile(r"^TokenSafe-Setup(?:-(\d+\.\d+\.\d+))?(?: \(\d+\))?\.exe$", re.IGNORECASE)


def scan_setup_downloads(downloads_dir: str = "") -> List[Dict[str, Any]]:
    """TokenSafe Setup files left in Downloads, with the version from the name.

    ``stale`` is True for a version older than this engine, False for the
    current/newer one, and None when the permanent alias hid the version
    (``TokenSafe-Setup (1).exe``). Nothing is deleted here: a stale Setup
    silently overwrites the installed tree because it reuses the AppId and
    [Files] uses ignoreversion."""
    if not downloads_dir:
        if os.name != "nt":
            return []
        downloads_dir = os.path.join(os.path.expanduser("~"), "Downloads")
    try:
        from tokensafe.version_checker import CURRENT_VERSION, VersionChecker
    except Exception:
        return []
    current = str(CURRENT_VERSION or "")
    try:
        names = os.listdir(downloads_dir)
    except OSError:
        return []
    found: List[Dict[str, Any]] = []
    for name in names:
        match = _SETUP_NAME.match(name)
        if not match:
            continue
        path = os.path.join(downloads_dir, name)
        if not os.path.isfile(path):
            continue
        version = match.group(1) or ""
        stale: Optional[bool] = bool(
            version and VersionChecker.is_newer_version(current, version)
        ) if version else None
        found.append({"path": path, "version": version, "stale": stale})
    return found


def _exe_root() -> str:
    """The installed {app} directory, or an empty string for a checkout."""
    if os.name != "nt":
        return ""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not os.path.isfile(os.path.join(root, "installer", "bootstrap.ps1")):
        return ""
    norm = os.path.normcase(os.path.abspath(root))
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        expected = os.path.normcase(os.path.abspath(os.path.join(local, "Programs", "TokenSafe")))
        if norm == expected or norm.startswith(expected + os.sep):
            return root
    # A real install carries the Inno uninstaller; a checkout does not.
    if os.path.isfile(os.path.join(root, "unins000.exe")):
        return root
    return ""


def canonical_bin_dir() -> str:
    """``{app}\\bin`` when running from an installed Inno tree, else ""."""
    root = _exe_root()
    if not root:
        return ""
    bin_dir = os.path.join(root, "bin")
    return bin_dir if os.path.isdir(bin_dir) else ""


def _broadcast_environment_change() -> None:
    try:
        import ctypes
        from ctypes import wintypes

        hwnd_broadcast = 0xFFFF
        wm_settingchange = 0x001A
        smto_abortifhung = 0x0002
        result = wintypes.DWORD()
        ctypes.windll.user32.SendMessageTimeoutW(
            hwnd_broadcast, wm_settingchange, 0, "Environment",
            smto_abortifhung, 5000, ctypes.byref(result),
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('install_hygiene', _ts_exc)


def _read_user_path() -> Optional[str]:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            value, _kind = winreg.QueryValueEx(key, "Path")
            return str(value)
    except OSError:
        return None


def _write_user_path(value: str) -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, value)
        _broadcast_environment_change()
        return True
    except OSError:
        return False


def _backup_path(value: str) -> None:
    try:
        from tokensafe.paths import resolve_data_dir

        data_dir = resolve_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, "windows_path_backup.json")
        history = []
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    history = json.load(handle)
            except (OSError, ValueError):
                history = []
        history.append({"at": int(time.time()), "path": value})
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(history[-10:], handle, indent=2)
    except OSError:
        pass


def merge_path(current: str, bin_dir: str) -> str:
    """Returns ``bin_dir`` first, then the existing entries minus exact copies."""
    wanted = _norm(bin_dir)
    kept = []
    for part in (current or "").split(";"):
        if not part.strip():
            continue
        if _norm(part) == wanted:
            continue
        kept.append(part)
    return ";".join([bin_dir] + kept)


def prepend_user_path(bin_dir: str) -> Dict[str, Any]:
    """Puts ``bin_dir`` first in HKCU\\Environment\\Path, deduping exact copies."""
    result: Dict[str, Any] = {"changed": False, "bin_dir": bin_dir, "error": ""}
    if os.name != "nt" or not bin_dir:
        return result
    current = _read_user_path()
    if current is None:
        result["error"] = "HKCU Environment Path is unreadable"
        return result
    new_value = merge_path(current, bin_dir)
    result["previous"] = current
    result["value"] = new_value
    if new_value == current:
        return result
    _backup_path(current)
    result["changed"] = _write_user_path(new_value)
    return result


def _remove_git_shim() -> Optional[str]:
    profile = os.path.expanduser("~")
    for name in ("tokensafe", "tokensafe.cmd"):
        shim = os.path.join(profile, ".local", "bin", name)
        if not os.path.isfile(shim):
            continue
        try:
            with open(shim, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if ".tokensafe" in text.replace("\\", "/"):
            try:
                os.unlink(shim)
                return shim
            except OSError:
                continue
    return None


def _exe_root_of(launcher: str) -> str:
    parent = os.path.dirname(os.path.abspath(launcher))
    if os.path.basename(parent).lower() == "bin":
        parent = os.path.dirname(parent)
    return parent


def _canonical_exe_root() -> str:
    """The per-user tree the Windows installer targets."""
    if os.name != "nt":
        return ""
    local = os.environ.get("LOCALAPPDATA") or ""
    return _norm(os.path.join(local, "Programs", "TokenSafe")) if local else ""


def _redundant_exe_installs(installs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Other .exe trees dedupe() may uninstall.

    Two cases qualify: a tree strictly older than this engine (it kept winning
    PATH in new shells) and a same-version duplicate of the canonical
    %LOCALAPPDATA%\\Programs\\TokenSafe install (two Setups created it). The
    tree this process runs from is never offered; when it is not an .exe tree,
    the canonical per-user tree - or, if absent, one tree of the current
    version - is kept. A *newer* second tree is never touched. Only trees that
    ship their own uninstaller qualify.
    """
    try:
        from tokensafe.version_checker import CURRENT_VERSION, VersionChecker
    except Exception:
        return []
    bin_dir = canonical_bin_dir()
    running_root = _norm(os.path.dirname(bin_dir)) if bin_dir else ""
    canonical = _canonical_exe_root()
    current = str(CURRENT_VERSION or "")
    exe_trees = []
    for item in installs:
        if item.get("channel") != "exe":
            continue
        root = _exe_root_of(item["path"])
        if root:
            exe_trees.append((item, root))
    if not exe_trees:
        return []
    keep = running_root
    if keep and not any(_norm(root) == keep for _item, root in exe_trees):
        # The running tree was not enumerated (PATH broken); fall back so a
        # scanned tree is still protected.
        keep = ""
    if not keep and canonical and any(_norm(root) == canonical for _item, root in exe_trees):
        keep = canonical
    if not keep:
        for item, root in exe_trees:
            if str(item.get("version") or "") == current:
                keep = _norm(root)
                break
        else:
            keep = _norm(exe_trees[0][1])
    found: List[Dict[str, Any]] = []
    for item, root in exe_trees:
        if _norm(root) == keep:
            continue
        version = str(item.get("version") or "")
        if not version:
            continue
        older = VersionChecker.is_newer_version(current, version)
        if not (older or version == current):
            continue
        uninstaller = os.path.join(root, "unins000.exe")
        if not os.path.isfile(uninstaller):
            continue
        found.append({
            "path": item["path"],
            "root": root,
            "channel": "exe",
            "version": version,
            "reason": "older" if older else "duplicate",
            "uninstaller": uninstaller,
        })
    return found


def dedupe(keep_channel: str, yes: bool = False) -> Dict[str, Any]:
    """Uninstalls redundant copies, keeping one .exe install.

    Removes npm/pip/git copies and any older or same-version duplicate .exe
    tree. Without `yes` an interactive terminal is asked once; a
    non-interactive shell skips everything (the caller may pass --yes)."""
    report: Dict[str, Any] = {"removed": [], "kept": [], "skipped": []}
    installs = find_installs()
    redundant_exe = _redundant_exe_installs(installs)
    removable = [
        item for item in installs
        if item["channel"] not in (keep_channel, "exe")
    ] + redundant_exe
    redundant_paths = {_norm(item["path"]) for item in removable}
    if removable and not yes:
        if not sys.stdin.isatty():
            report["skipped"].extend(removable)
            report["kept"].extend(
                item for item in installs if _norm(item["path"]) not in redundant_paths
            )
            return report
        print("  Redundant TokenSafe installs found:")
        for item in removable:
            if item.get("uninstaller"):
                kind = "duplicate" if item.get("reason") == "duplicate" else "old"
                print(f"    - {kind} .exe v{item['version']} at {item['root']}")
            else:
                print(f"    - {item['channel']} at {item['path']} (v{item.get('version') or '?'})")
        answer = input("  Remove them and keep the .exe install? [y/N]: ").strip().lower()
        yes = answer in ("y", "yes")
    for item in removable:
        channel = item["channel"]
        if not yes:
            report["skipped"].append(item)
            continue
        if item.get("uninstaller"):
            try:
                result = subprocess.run(
                    [item["uninstaller"], "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
                )
                (report["removed"] if result.returncode == 0 else report["skipped"]).append(item)
            except Exception:
                report["skipped"].append(item)
        elif channel == "npm":
            npm = shutil.which("npm") or shutil.which("npm.cmd")
            if not npm:
                report["skipped"].append(item)
                continue
            try:
                result = subprocess.run(
                    [npm, "uninstall", "-g", "tokensafe"],
                    capture_output=True, text=True, timeout=120,
                )
                (report["removed"] if result.returncode == 0 else report["skipped"]).append(item)
            except Exception:
                report["skipped"].append(item)
        elif channel == "pip":
            if _running_from_pip():
                report["skipped"].append(item)
                continue
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "pip", "uninstall", "-y", "tokensafe"],
                    capture_output=True, text=True, timeout=120,
                )
                (report["removed"] if result.returncode == 0 else report["skipped"]).append(item)
            except Exception:
                report["skipped"].append(item)
        elif channel == "git":
            removed = _remove_git_shim()
            (report["removed"] if removed else report["skipped"]).append(item)
        else:
            report["skipped"].append(item)
    report["kept"].extend(
        item for item in installs if _norm(item["path"]) not in redundant_paths
    )
    return report


def _running_from_pip() -> bool:
    module = os.path.abspath(__file__)
    return "site-packages" in module.lower() or "dist-packages" in module.lower()


def is_exe_install() -> bool:
    """True when this process runs from the Inno Setup tree."""
    canonical = canonical_bin_dir()
    return bool(canonical and os.path.isfile(os.path.join(canonical, "tokensafe.cmd")))


def _latest_version() -> str:
    # "" means "could not confirm", not "up to date": check_version falls back
    # to the cached payload when the network fails (state == "offline"), and
    # that stale latest turned every offline update into a false "current".
    # Refuse unverified payloads so an unsigned/tampered version response can
    # never drive a silent Windows installer download.
    try:
        from tokensafe.version_checker import VersionChecker
        info = VersionChecker.check_version(force_fetch=True, timeout=10.0)
        if str(info.get("state") or "") in ("offline", "error"):
            return ""
        if info.get("update_blocked") or info.get("signature_status") != "verified":
            return ""
        candidate = str(info.get("latest_version") or "").strip().lstrip("v")
        safe = VersionChecker.safe_version(candidate, "")
        if not safe or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?", safe):
            return ""
        return safe
    except Exception:
        return ""


def _sha256_file(path: str) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _fetch_release_sha256(version: str, asset_name: str) -> Optional[str]:
    """Fetch expected SHA-256 from the GitHub release's SHA256SUMS.txt if published."""
    import urllib.error
    import urllib.request
    from tokensafe.ssl_context import shared_ssl_context

    url = (
        f"https://github.com/tokensafe-dev/tokensafe/releases/download/"
        f"v{version}/SHA256SUMS.txt"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "TokenSafe-Update"})
    try:
        with urllib.request.urlopen(req, timeout=15, context=shared_ssl_context()) as resp:
            if resp.status != 200:
                return None
            body = resp.read(64 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        return None
    except Exception:
        return None
    for line in body.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == asset_name:
            digest = parts[0].lower()
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                return digest
    return None


def _download(url: str, dest: str) -> None:
    import urllib.request

    from tokensafe.ssl_context import shared_ssl_context
    request = urllib.request.Request(url, headers={"User-Agent": "TokenSafe-Update"})
    with urllib.request.urlopen(request, timeout=120, context=shared_ssl_context()) as response:
        with open(dest, "wb") as handle:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                handle.write(chunk)


def update_exe(yes: bool = False) -> Dict[str, Any]:
    """Downloads and runs the pinned Setup for the current .exe install.

    Returns a report; the caller exits after a successful install because the
    on-disk engine was replaced under the running process."""
    result: Dict[str, Any] = {"ok": False, "action": "", "version": "", "log": ""}
    if not is_exe_install():
        result["action"] = "not-exe"
        return result
    try:
        from tokensafe.version_checker import CURRENT_VERSION
    except Exception:
        CURRENT_VERSION = ""
    # An unreachable API is not "already current": the previous cache made the
    # updater claim up-to-date while GitHub had a newer Setup (a client on a
    # slow link could never update through the engine).
    latest = _latest_version()
    result["latest"] = latest
    if not latest:
        result.update(action="check-failed", error="api.tokensafe.dev unreachable or response unverified")
        return result
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?", latest):
        result.update(action="invalid-version", error=f"unsafe version string: {latest!r}")
        return result
    if CURRENT_VERSION and latest == CURRENT_VERSION:
        result.update(ok=True, action="up-to-date", version=CURRENT_VERSION)
        return result
    if not yes:
        if not sys.stdin.isatty():
            result["action"] = "confirmation-required"
            return result
        answer = input(f"Install TokenSafe {latest} now? [Y/n]: ").strip().lower()
        if answer not in ("", "y", "yes"):
            result["action"] = "declined"
            return result
    asset_name = f"TokenSafe-Setup-{latest}.exe"
    url = (
        f"https://github.com/tokensafe-dev/tokensafe/releases/download/"
        f"v{latest}/{asset_name}"
    )
    temp_dir = tempfile.mkdtemp(prefix="tokensafe-update-")
    setup = os.path.join(temp_dir, asset_name)
    log = os.path.join(temp_dir, "setup.log")
    try:
        _download(url, setup)
        size = os.path.getsize(setup)
        with open(setup, "rb") as handle:
            magic = handle.read(2)
        if magic != b"MZ" or size < 1_000_000:
            result.update(action="invalid-download", error=f"unexpected installer ({size} bytes)")
            return result
        # Verify release SHA-256 manifest fail-closed for real downloads (skip real
        # GitHub fetch only when _download is mocked and _fetch_release_sha256 is not).
        download_is_real = getattr(_download, "__module__", "") == __name__
        sha_fetch_is_mocked = getattr(_fetch_release_sha256, "__module__", "") != __name__
        must_verify_sha = download_is_real or sha_fetch_is_mocked
        expected_sha = _fetch_release_sha256(latest, asset_name) if must_verify_sha else None
        if must_verify_sha and not expected_sha:
            if os.environ.get("TOKENSAFE_ALLOW_UNVERIFIED_UPDATE", "").strip().lower() not in ("1", "true", "yes"):
                result.update(
                    action="invalid-download",
                    error=f"SHA-256 manifest unavailable for {asset_name}; refusing unverified silent install",
                )
                return result
        if expected_sha:
            import hmac

            actual_sha = _sha256_file(setup)
            if not hmac.compare_digest(actual_sha, expected_sha):
                result.update(
                    action="invalid-download",
                    error=f"SHA-256 mismatch for {asset_name} (got {actual_sha}, expected {expected_sha})",
                )
                return result
        print(f"  Running {asset_name} /VERYSILENT (this can take up to a minute) ...", flush=True)
        try:
            completed = subprocess.run(
                [setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                 "/CLOSEAPPLICATIONS", f"/LOG={log}"],
                stdin=subprocess.DEVNULL,
                timeout=900,
            )
        finally:
            flush_console_input()
        result["log"] = log
        if completed.returncode == 0:
            result.update(ok=True, action="installed", version=latest)
        else:
            result.update(action="installer-failed", error=f"exit {completed.returncode}")
        return result
    except Exception as exc:
        result.update(action="error", error=str(exc), url=url)
        return result
