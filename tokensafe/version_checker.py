"""
TokenSafe Version Checker & Passive Nudge Engine.
Maintains a 24h cached version status to provide zero-latency terminal banners,
soft update recommendations, and critical forced update notifications.
"""

import os
import sys
import json
import time
import re
import shlex
import subprocess
import threading
import urllib.parse
import urllib.request
import urllib.error
from typing import Dict, Any, Optional, Tuple

CURRENT_VERSION = "6.0.14"
CACHE_TTL = 86400  # 24 hours
# When the cloud is unreachable we must NOT cache the synthesized "up to date"
# answer for a full day — otherwise an update released right after an outage
# stays invisible for up to 24h (this is exactly why the macOS dialog appeared
# "broken" while the backend was redeploying).
FALLBACK_CACHE_TTL = 900  # 15 minutes

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Script-mode guard: notify_os_update_background spawns this file directly
# (`python3 tokensafe/version_checker.py --check-bg`), which sets sys.path[0] to the
# tokensafe/ directory — `import tokensafe.*` fails unless PROJECT_ROOT is on the path
# FIRST. The old ordering (import before path setup) made every background
# update check die silently in the bare except of __main__, so version_cache.json
# was never written and the update dialog never appeared.
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.paths import resolve_data_dir
from tokensafe.bounded_flock import lock_file, unlock_file

DATA_DIR = resolve_data_dir()
CACHE_FILE = os.path.join(DATA_DIR, "version_cache.json")

# Keys a payload write must never drop: they record that the user was already
# asked about this version (see VersionChecker.save_cache).
_NOTIFY_MARKER_KEYS = ("last_os_notify_version", "last_os_notify_at")
_DEFAULT_DATA_DIR = DATA_DIR
_DEFAULT_CACHE_FILE = CACHE_FILE
CLOUD_CHECK_URL = os.environ.get("TOKENSAFE_VERSION_URL", "https://api.tokensafe.dev/api/version/check")

# The command an "Update Now" click runs is decided locally, never by the
# network. The version-check response (and its on-disk cache) may carry an
# `update_command`, but it is only honored when it is byte-for-byte one of
# these fixed strings; anything else falls back to DEFAULT_UPDATE_COMMAND.
# Executing a server-supplied string would turn a compromised or spoofed API
# into remote code execution on every client that clicks the dialog.
DEFAULT_UPDATE_COMMAND = "tokensafe update"
ALLOWED_UPDATE_COMMANDS = (
    "tokensafe update",
    "npx -y tokensafe@latest update",
)

# ANSI color codes
RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RED = "\033[31m"
DIM = "\033[2m"

class VersionChecker:
    """Manages cached client-side version discovery and CLI banners."""

    @classmethod
    def _effective_data_dir(cls) -> str:
        if DATA_DIR != _DEFAULT_DATA_DIR:
            return DATA_DIR
        return resolve_data_dir()

    @classmethod
    def get_cache_path(cls) -> str:
        if CACHE_FILE != _DEFAULT_CACHE_FILE:
            parent = os.path.dirname(CACHE_FILE) or "."
            os.makedirs(parent, exist_ok=True)
            return CACHE_FILE
        dd = cls._effective_data_dir()
        os.makedirs(dd, exist_ok=True)
        return os.path.join(dd, "version_cache.json")

    @staticmethod
    def safe_update_command(candidate: Any = None) -> str:
        """Maps an untrusted `update_command` (API response / cache) to a local one.

        Only exact members of ALLOWED_UPDATE_COMMANDS pass through; every other
        value, including near-misses with extra arguments, separators or
        whitespace, yields DEFAULT_UPDATE_COMMAND.
        """
        if isinstance(candidate, str) and candidate in ALLOWED_UPDATE_COMMANDS:
            return candidate
        return DEFAULT_UPDATE_COMMAND

    SIGNATURE_PREFIX = "tokensafe-version-v1"

    @classmethod
    def signed_payload(cls, data: Dict[str, Any]) -> str:
        """The canonical bytes the API signs. Must match `routes.go` byte-for-byte.

        Every field the client acts on is inside the signature, including
        `update_command`: the allowlist decides *what* may run, the signature
        decides whether the server actually asked for it.
        """
        return "\n".join([
            cls.SIGNATURE_PREFIX,
            str(data.get("latest_version") or ""),
            str(data.get("min_supported_version") or ""),
            "1" if data.get("update_available") else "0",
            "1" if data.get("force_update") else "0",
            str(data.get("update_command") or ""),
            str(data.get("signed_at") or ""),
        ])

    @classmethod
    def verify_signature(cls, data: Dict[str, Any]) -> bool:
        """True only when `signature` is a valid Ed25519 signature for this payload.

        The key is the embedded one (plus retired keys kept for rotation); an
        environment variable cannot substitute it, which is the point of pinning
        it in the client.
        """
        if not isinstance(data, dict):
            return False
        try:
            sig = bytes.fromhex(str(data.get("signature") or "").strip())
        except ValueError:
            return False
        try:
            from tokensafe import license_manager as _lm

            msg = cls.signed_payload(data).encode("utf-8")
            keys = [_lm.EMBEDDED_ED25519_PUBLIC_KEY, *_lm.LEGACY_ED25519_PUBLIC_KEYS]
            for key in keys:
                try:
                    pub = bytes.fromhex(str(key))
                except ValueError:
                    continue
                if _lm._ed25519_verify_bytes(sig, msg, pub):
                    return True
        except Exception:
            return False
        return False

    @classmethod
    def apply_signature_state(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        """Fail-closed on execution: an unverified payload may inform, not act.

        The banner still reports that a newer version exists, but
        `update_command` is blanked and `update_blocked` is set, so no dialog or
        notification can run a command on the strength of an unverified answer.
        """
        out = dict(data or {})
        verified = cls.verify_signature(out)
        out["signature_status"] = "verified" if verified else "unverified"
        out["update_blocked"] = not verified
        if verified:
            out["update_command"] = cls.safe_update_command(out.get("update_command"))
            out.pop("update_blocked_reason", None)
        else:
            out["update_command"] = ""
            out["update_blocked_reason"] = (
                "version response signature missing or invalid; nothing was executed"
            )
        return out

    _VERSION_RE = re.compile(r"v?\d{1,6}(?:\.\d{1,6}){0,3}(?:[-+][0-9A-Za-z.]{1,32})?")

    @classmethod
    def safe_version(cls, candidate: Any, fallback: str = CURRENT_VERSION) -> str:
        """Returns `candidate` only when it is a plain version string.

        Version strings from the API are interpolated into AppleScript / dialog
        text; a value carrying quotes or newlines could break out of the
        AppleScript string literal, so anything non-semver becomes `fallback`.
        """
        if isinstance(candidate, str) and cls._VERSION_RE.fullmatch(candidate):
            return candidate
        return fallback

    @classmethod
    def load_cache(cls) -> Optional[Dict[str, Any]]:
        cache_path = cls.get_cache_path()
        if not os.path.exists(cache_path):
            return None
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def parse_semver(v: str) -> Tuple[int, int, int]:
        """Parses a version string into a (major, minor, patch) integer tuple."""
        clean = str(v or "").strip().lstrip("v")
        parts = re.findall(r"\d+", clean)
        nums = [int(p) for p in parts[:3]]
        while len(nums) < 3:
            nums.append(0)
        return (nums[0], nums[1], nums[2])

    @classmethod
    def is_newer_version(cls, candidate: str, current: str) -> bool:
        """Returns True strictly when candidate is semantically strictly greater than current."""
        return cls.parse_semver(candidate) > cls.parse_semver(current)

    @classmethod
    def _mutate_cache(cls, mutate):
        """Read-modify-write the cache under one lock. Returns the written dict or None.

        Concurrent hook processes used to each replace the whole file from a
        snapshot they had read earlier, so a background version check that began
        before the dialog claimed its marker overwrote it on the way out. Hooks
        fire per tool call, which made that loss reliable: "Later" was remembered
        for a few seconds and the dialog came back on the next call.
        """
        cache_path = cls.get_cache_path()
        lock_path = f"{cache_path}.lock"
        handle = None
        kind = ""
        try:
            os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
            handle = open(lock_path, "a+", encoding="utf-8")
            kind = lock_file(handle, timeout=1.0)
        except Exception:
            handle = None
        try:
            data = cls.load_cache() or {}
            result = mutate(data)
            if result is None:
                result = data
            tmp = f"{cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2)
            # Windows refuses os.replace while another hook has the cache open
            # for reading; retry briefly instead of dropping the write (a lost
            # marker meant the next hook asked about the same update again).
            for attempt in range(4):
                try:
                    os.replace(tmp, cache_path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            return result
        except Exception:
            return None
        finally:
            if handle is not None:
                unlock_file(handle, kind)
                handle.close()

    @classmethod
    def save_cache(cls, data: Dict[str, Any]):
        """Overlays a payload on the cache without dropping the notify markers."""
        def mutate(on_disk: Dict[str, Any]) -> Dict[str, Any]:
            merged = dict(on_disk)
            merged.update(data)
            for key in _NOTIFY_MARKER_KEYS:
                if key not in data and key in on_disk:
                    merged[key] = on_disk[key]
            return merged

        cls._mutate_cache(mutate)

    @classmethod
    def _claim_notify_marker(cls, latest: str, at: int) -> None:
        """Records "the user was asked about this version" before the dialog exists."""
        def mutate(on_disk: Dict[str, Any]) -> Dict[str, Any]:
            out = dict(on_disk)
            out["last_os_notify_version"] = latest
            out["last_os_notify_at"] = at
            return out

        cls._mutate_cache(mutate)

    @classmethod
    def _restore_notify_marker(cls, version: str, at: int) -> None:
        """Undoes a claim when no dialog appeared (no display, osascript missing)."""
        def mutate(on_disk: Dict[str, Any]) -> Dict[str, Any]:
            out = dict(on_disk)
            if version and at:
                out["last_os_notify_version"] = version
                out["last_os_notify_at"] = at
            else:
                out.pop("last_os_notify_version", None)
                out.pop("last_os_notify_at", None)
            return out

        cls._mutate_cache(mutate)

    @staticmethod
    def _cache_matches_version(cached: Optional[Dict[str, Any]], current_version: str) -> bool:
        """True when cached payload was recorded for `current_version` (invalidates cache on upgrade)."""
        if not cached:
            return False
        cached_ver = str(cached.get("client_version") or "").strip().lstrip("v")
        curr_ver = str(current_version or "").strip().lstrip("v")
        return bool(cached_ver) and cached_ver == curr_ver

    @classmethod
    def check_version(
        cls,
        current_version: str = CURRENT_VERSION,
        license_key: str = "",
        force_fetch: bool = False,
        timeout: float = 1.5,
        cache_only: bool = False
    ) -> Dict[str, Any]:
        """
        Retrieves version status. Returns cached result if within TTL and matching
        `current_version`, otherwise makes a fast network request (< 1.5s timeout).
        Falls back gracefully on network or offline scenarios.
        """
        now = int(time.time())
        if not license_key:
            try:
                from tokensafe.license_manager import LicenseManager
                license_key = LicenseManager.get_active_license_key()
            except Exception:
                license_key = ""

        cached = cls.load_cache()
        cache_matches = cls._cache_matches_version(cached, current_version)

        if not force_fetch and cache_matches:
            checked_at = cached.get("checked_at", 0)
            ttl = int(cached.get("ttl", CACHE_TTL))
            if now - checked_at < ttl:
                return cls.apply_signature_state(cached)

        # Offline fallback payload (cached only briefly, see FALLBACK_CACHE_TTL).
        # A failed check is NEVER "up to date": it records the failure state and
        # preserves whatever update verdict the previous cache had instead of
        # silently overwriting it with False (that overwrite is what made real
        # updates invisible for 24h after an outage).
        previous = cached or {}
        payload = {
            "checked_at": now,
            "ttl": FALLBACK_CACHE_TTL,
            "client_version": current_version,
            "latest_version": cls.safe_version(previous.get("latest_version"), current_version),
            "min_supported_version": previous.get("min_supported_version", "1.1.0"),
            "state": "offline",
            "source": "offline",
            "update_available": bool(previous.get("update_available")),
            "force_update": bool(previous.get("force_update")),
            "message": "Version check failed (offline or network error) — showing last known status.",
            "update_command": cls.safe_update_command(previous.get("update_command")),
        }
        for k in ("last_os_notify_version", "last_os_notify_at"):
            if k in previous:
                payload[k] = previous[k]
        payload = cls.apply_signature_state(payload)

        # cache_only (panel boot seed): never touch the network. A matching
        # cache is returned as-is; a fresh data dir gets the offline payload so
        # the panel shows a failed-check state instead of "unknown" forever.
        if cache_only:
            if cache_matches:
                return cls.apply_signature_state(cached)
            cls.save_cache(payload)
            return payload

        try:
            from tokensafe.license_manager import LicenseManager as _Licenses
            if _Licenses.renew_if_due(timeout=timeout):
                license_key = _Licenses.get_active_license_key()
        except Exception as _ts_exc:
            _ts_record_swallowed('version_checker', _ts_exc)

        try:
            import platform as _plat
            plat_str = f"{_plat.system().lower()}-{_plat.machine().lower()}"
            # The license is a credential: it travels in the Authorization
            # header, never in a URL (query strings end up in proxy and server
            # logs, browser history and Referer). The API still accepts the
            # query form for older clients.
            params = f"?version={urllib.parse.quote(current_version)}&platform={urllib.parse.quote(plat_str)}&client_type=cli"
            url = f"{CLOUD_CHECK_URL}{params}"
            headers = {"User-Agent": f"TokenSafe-CLI/{current_version}"}
            if license_key:
                headers["Authorization"] = f"Bearer {license_key}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("version check response is not an object")
                    # Fail-closed before normalisation: a payload whose
                    # signature does not verify keeps its banner but loses
                    # the command, so nothing is executed on its word.
                    data = cls.apply_signature_state(data)
                    data["checked_at"] = now
                    # Provenance for the panel: where this answer came from and
                    # that the check itself succeeded.
                    data["source"] = "network"
                    data.setdefault("state", "ok")
                    # Never let the network choose what runs locally.
                    if not data.get("update_blocked"):
                        data["update_command"] = cls.safe_update_command(data.get("update_command"))
                    data["latest_version"] = cls.safe_version(data.get("latest_version"), current_version)
                    # Guarantee client_version is recorded in cache
                    if not data.get("client_version"):
                        data["client_version"] = current_version
                    # Sanity check: never report an update if latest is not strictly newer
                    latest_ver = data.get("latest_version", current_version)
                    if data.get("update_available") and not cls.is_newer_version(latest_ver, current_version):
                        data["update_available"] = False
                    # TS1 sunset: transparently swap in the reissued TS2 key.
                    # Never persist the key inside version_cache.json — it is a secret.
                    # Security best practice (PY-AUTH-001): only accept an auto-reissued
                    # key from a verified (signed) response, and refuse foreign email or
                    # tier/expiry downgrades over an active valid license.
                    reissued = data.pop("reissued_license_key", "")
                    if (
                        data.get("signature_status") == "verified"
                        and isinstance(reissued, str)
                        and reissued.startswith("TS2.")
                    ):
                        try:
                            from tokensafe.license_manager import LicenseManager
                            new_valid, new_payload, _ = LicenseManager.validate_license(reissued)
                            if new_valid and isinstance(new_payload, dict):
                                cur_tier, cur_payload = LicenseManager.get_active_license()
                                tier_rank = {"guest": 0, "free": 1, "solo": 2, "team": 3, "enterprise": 4}
                                allow_swap = True
                                if cur_tier in tier_rank and tier_rank[cur_tier] >= 2 and isinstance(cur_payload, dict):
                                    cur_email = str(cur_payload.get("email") or "").strip().lower()
                                    new_email = str(new_payload.get("email") or "").strip().lower()
                                    new_tier = str(new_payload.get("tier") or "").strip().lower()
                                    cur_exp = int(cur_payload.get("expires_at") or 0)
                                    new_exp = int(new_payload.get("expires_at") or 0)
                                    if cur_email and new_email != cur_email:
                                        allow_swap = False
                                    elif tier_rank.get(new_tier, 0) < tier_rank.get(cur_tier, 0):
                                        allow_swap = False
                                    elif cur_exp > 0 and 0 < new_exp < cur_exp:
                                        allow_swap = False
                                if allow_swap:
                                    LicenseManager.save_license(reissued)
                        except Exception as _ts_exc:
                            _ts_record_swallowed('version_checker', _ts_exc)
                    # Preserve last OS notification timestamps across cache refreshes
                    if cached and cls._cache_matches_version(cached, current_version):
                        for k in ("last_os_notify_version", "last_os_notify_at"):
                            if k in cached and k not in data:
                                data[k] = cached[k]
                    data.pop("ttl", None)  # authoritative server answer: full 24h cache
                    cls.save_cache(data)
                    return data
        except Exception as _ts_exc:
            _ts_record_swallowed('version_checker', _ts_exc)

        # Network failure: record the failed check (state/source above) with the
        # previous verdict preserved — never return or cache a fresh "up to date".
        cls.save_cache(payload)
        return payload

    @classmethod
    def get_banner(
        cls,
        current_version: str = CURRENT_VERSION,
        license_key: str = "",
        cache_only: bool = False,
        timeout: float = 1.5,
    ) -> Optional[str]:
        """
        Returns a styled ANSI banner string if an update is available or required,
        or None if up to date. When cache_only=True, reads cached version state
        without blocking on network roundtrips.
        """
        if cache_only:
            cached = cls.load_cache()
            if not cls._cache_matches_version(cached, current_version):
                return None
            info = cached or {}
        else:
            info = cls.check_version(current_version=current_version, license_key=license_key, timeout=timeout)
        force_update = info.get("force_update", False)
        update_available = info.get("update_available", False)
        latest = info.get("latest_version", current_version)
        blocked = bool(info.get("update_blocked"))
        cmd = "" if blocked else cls.safe_update_command(info.get("update_command"))
        if blocked:
            _hint = f"{BOLD}tokensafe update{RESET}{RED} yourself (response not signed)"
            _soft = f"{BOLD}tokensafe update{RESET}{CYAN} yourself (response not signed)"
        else:
            _hint = f"{BOLD}{cmd}{RESET}{RED}"
            _soft = f"{BOLD}{cmd}{RESET}{CYAN}"

        # Sanity check: never show banner for downgrade or equal version
        if update_available and not cls.is_newer_version(latest, current_version):
            update_available = False
            force_update = False

        if force_update:
            return (
                f"\n{RED}{BOLD}╔════════════════════════════════════════════════════════════════════════╗{RESET}\n"
                f"{RED}{BOLD}║ 🚨 CRITICAL UPDATE REQUIRED: TokenSafe v{current_version} is deprecated!          ║{RESET}\n"
                f"{RED}║ Please run {_hint} immediately to continue using TokenSafe.   ║{RESET}\n"
                f"{RED}{BOLD}╚════════════════════════════════════════════════════════════════════════╝{RESET}\n"
            )
        elif update_available:
            return (
                f"\n{CYAN}💡 TokenSafe update available: {DIM}v{current_version}{RESET}{CYAN} → {GREEN}{BOLD}v{latest}{RESET}{CYAN}"
                f" (run {_soft} to upgrade){RESET}\n"
            )

        return None

    @staticmethod
    def _posix_single_quote(text: str) -> str:
        """Quotes text for safe embedding inside a single-quoted shell string."""
        return "'" + text.replace("'", "'\\''") + "'"

    @classmethod
    def show_os_dialog(
        cls,
        current_version: str = CURRENT_VERSION,
        latest_version: str = CURRENT_VERSION,
        update_command: str = "tokensafe update",
        update_blocked: bool = False
    ) -> bool:
        """
        Displays a native OS desktop popup dialog with English texts and 'Update Now' / 'Later' buttons.
        Uses zero external third-party packages (macOS AppleScript, Windows ctypes/PowerShell, Linux zenity/notify-send).

        `update_command` is re-validated here (defense in depth): whatever the
        caller passes, only an ALLOWED_UPDATE_COMMANDS entry is ever executed.
        `update_blocked` refuses the dialog outright when the version payload
        carried no valid signature: the banner may inform, nothing may run.
        """
        if update_blocked:
            return False
        update_command = cls.safe_update_command(update_command)
        current_version = cls.safe_version(current_version)
        latest_version = cls.safe_version(latest_version, current_version)
        plat = sys.platform

        if plat == "darwin":
            try:
                # TCC-safe: driving Terminal.app via AppleScript requires an Automation
                # permission prompt that background (hook-spawned) processes can never
                # satisfy, which made "Update Now" silently fail. `do shell script` needs
                # no such permission. The updater runs inside a LOGIN shell so that
                # profile-managed PATH entries (nvm, homebrew, volta, ~/.local/bin…)
                # resolve the `tokensafe` executable; a bare non-interactive shell
                # would not see them and log "command not found".
                log_dir = os.path.join(os.path.expanduser("~"), ".tokensafe", "logs")
                os.makedirs(log_dir, mode=0o700, exist_ok=True)
                log_path = os.path.join(log_dir, "update.log")
                inner_cmd = f"nohup {update_command} > {cls._posix_single_quote(log_path)} 2>&1 &"
                shell_cmd = (
                    'SHELL_BIN=${SHELL:-/bin/zsh}; [ -x "$SHELL_BIN" ] || SHELL_BIN=/bin/zsh; '
                    f'nohup "$SHELL_BIN" -lc {cls._posix_single_quote(inner_cmd)} >/dev/null 2>&1 &'
                )
                # Escape the shell command for embedding inside an AppleScript string literal
                escaped_shell = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
                apple_script = f'''
                set dialogResult to display dialog "A new version of TokenSafe (v{latest_version}) is available.\\n\\nCurrent version: v{current_version}\\nLatest version: v{latest_version}\\n\\nWould you like to update now?" with title "TokenSafe Update Available" buttons {{"Later", "Update Now"}} default button "Update Now" with icon note
                if button returned of dialogResult is "Update Now" then
                    do shell script "{escaped_shell}"
                end if
                '''
                subprocess.Popen(
                    ["osascript", "-e", apple_script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True
                )
                return True
            except Exception:
                return False

        elif plat == "win32":
            return cls._show_windows_dialog(current_version, latest_version, update_command)

        elif plat.startswith("linux"):
            try:
                zenity_cmd = [
                    "zenity",
                    "--question",
                    "--title=TokenSafe Update Available",
                    f"--text=A new version of TokenSafe (v{latest_version}) is available.\n\nCurrent version: v{current_version}\nLatest version: v{latest_version}\n\nWould you like to update now?",
                    "--ok-label=Update Now",
                    "--cancel-label=Later"
                ]
                p = subprocess.Popen(zenity_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                def _zenity_wait():
                    if p.wait() == 0:
                        cmd_argv = shlex.split(update_command)
                        for term in (
                            ["x-terminal-emulator", "-e", *cmd_argv],
                            ["gnome-terminal", "--", *cmd_argv],
                            ["konsole", "-e", *cmd_argv],
                            ["xterm", "-e", *cmd_argv],
                        ):
                            try:
                                subprocess.Popen(term)
                                break
                            except Exception as _ts_exc:
                                _ts_record_swallowed('version_checker', _ts_exc)

                threading.Thread(target=_zenity_wait, daemon=True).start()
                return True
            except Exception as _ts_exc:
                _ts_record_swallowed('version_checker', _ts_exc)

            try:
                subprocess.Popen([
                    "notify-send",
                    "TokenSafe Update Available",
                    f"A new version (v{latest_version}) is available. Run: {update_command}"
                ])
                return True
            except Exception:
                return False

        return False

    @classmethod
    def _show_windows_dialog(
        cls, current_version: str, latest_version: str, update_command: str
    ) -> bool:
        """Shows the yes/no prompt from a DETACHED helper process.

        A daemon thread inside the hook process died with it before the modal
        was ever visible, which is why the Windows dialog never appeared. The
        helper owns the window and survives the hook; on IDYES it opens a
        visible console for the allowlisted update command.
        """
        try:
            msg = (
                f"A new version of TokenSafe (v{latest_version}) is available.\n\n"
                f"Current version: v{current_version}\n"
                f"Latest version:  v{latest_version}\n\n"
                "Would you like to update now?"
            )
            title = "TokenSafe Update Available"
            script = (
                "import ctypes, shlex, subprocess\n"
                f"msg = {msg!r}\n"
                f"title = {title!r}\n"
                f"cmd = {update_command!r}\n"
                "flags = 0x00000004 | 0x00000040 | 0x00010000 | 0x00040000\n"
                "res = ctypes.windll.user32.MessageBoxW(0, msg, title, flags)\n"
                "if res == 6:\n"
                "    subprocess.Popen(['cmd.exe', '/c', 'start', '', 'cmd.exe', '/k',\n"
                "                      *shlex.split(cmd)], creationflags=0x00000008)\n"
            )
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            subprocess.Popen(
                [sys.executable, "-c", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
            return True
        except Exception:
            return False

    @classmethod
    def notify_os_update(
        cls,
        current_version: str = CURRENT_VERSION,
        license_key: str = "",
        force: bool = False,
        timeout: float = 1.5,
        force_fetch: bool = False
    ) -> bool:
        """
        Checks if an update is available and presents a native OS desktop popup dialog.
        Throttled to at most once per 24 hours per target version unless force=True.
        Returns True if prompt was dispatched, False otherwise.
        """
        info = cls.check_version(
            current_version=current_version,
            license_key=license_key,
            timeout=timeout,
            force_fetch=force_fetch,
        )
        # A failed check is not an update: never dispatch a dialog from the
        # offline fallback payload (its verdict is last-known, not verified).
        if str(info.get("state") or "") in ("offline", "error"):
            return False
        if info.get("update_blocked"):
            # Unverified payload: the banner may say an update exists, but a
            # popup exists only to run a command, so it is refused here.
            return False
        update_available = info.get("update_available", False)
        latest = cls.safe_version(info.get("latest_version", current_version), current_version)
        cmd = cls.safe_update_command(info.get("update_command"))

        # Sanity check: never notify if latest is not strictly newer (prevents downgrades)
        if not cls.is_newer_version(latest, current_version) and not force:
            return False

        if not update_available and not force:
            return False

        # Cross-process claim BEFORE checking/updating last_os_notify_at so two concurrent
        # processes never both pass the 24h guard and show duplicate dialogs.
        dd = cls._effective_data_dir()
        os.makedirs(dd, exist_ok=True)
        claim_path = os.path.join(dd, ".update_dialog.claim")
        sentinel_path = os.path.join(dd, f".update_notify-{latest}")
        now = int(time.time())
        sentinel_created = False
        try:
            if os.path.exists(claim_path):
                if (now - os.path.getmtime(claim_path)) < 60:
                    return False
                os.remove(claim_path)
            fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            os.close(fd)
        except FileExistsError:
            return False
        except OSError:
            pass

        try:
            # Per-version sentinel, independent of version_cache.json: O_EXCL
            # cannot race, while the cache marker is lost when a concurrent
            # reader makes the cache's os.replace fail on Windows. A lost
            # marker is exactly what showed the same update twice.
            if not force:
                try:
                    fd = os.open(sentinel_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    try:
                        age = now - os.path.getmtime(sentinel_path)
                    except OSError:
                        age = CACHE_TTL
                    if age < CACHE_TTL:
                        return False
                    try:
                        os.remove(sentinel_path)
                        fd = os.open(sentinel_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    except OSError:
                        return False
                os.write(fd, str(now).encode("utf-8"))
                os.close(fd)
                sentinel_created = True

            # Re-read cache inside the lock/claim so stale or concurrent updates are visible
            cached = cls.load_cache() or dict(info)
            last_notified_ver = cached.get("last_os_notify_version", "")
            last_notified_at = cached.get("last_os_notify_at", 0)
            if not force and last_notified_ver == latest and (now - last_notified_at) < CACHE_TTL:
                return False

            # Record the marker BEFORE showing anything. The dialog is
            # asynchronous on macOS (osascript is detached), so writing the marker
            # afterwards left two windows: a concurrent hook could pass its own
            # check and show a second copy, and a crash or a still-open dialog
            # meant the next tool call asked again.
            cls._claim_notify_marker(latest, now)

            dispatched = cls.show_os_dialog(
                current_version=current_version,
                latest_version=latest,
                update_command=cmd
            )
            if not dispatched:
                # Nothing appeared (no display, no osascript): do not burn the
                # 24h snooze on a prompt the user never saw.
                cls._restore_notify_marker(last_notified_ver, last_notified_at)
                if sentinel_created:
                    try:
                        os.remove(sentinel_path)
                    except OSError:
                        pass
            return dispatched
        finally:
            try:
                os.remove(claim_path)
            except OSError:
                pass

    @classmethod
    def notify_os_update_background(
        cls,
        current_version: str = CURRENT_VERSION,
        license_key: str = "",
        force: bool = False
    ):
        """
        Dispatches notify_os_update in a detached, non-blocking background OS process.
        Avoids in-process daemon threads to prevent OpenSSL cleanup SIGSEGV races during fast CLI exit.
        """
        now = int(time.time())
        cached = cls.load_cache()
        if not force and cls._cache_matches_version(cached, current_version):
            checked_at = cached.get("checked_at", 0)
            update_available = cached.get("update_available", False)
            latest = cached.get("latest_version", current_version)
            last_notified_ver = cached.get("last_os_notify_version", "")
            last_notified_at = cached.get("last_os_notify_at", 0)

            # A cached "no update" is only trustworthy for an hour: right after
            # a release the API's `latest` still lags npm, and that stale payload
            # used to silence the dialog for the full TTL (24h). Past an hour,
            # spawn the detached check again; it re-fetches with a 10 s budget.
            ttl = int(cached.get("ttl", CACHE_TTL))
            fresh = now - checked_at < ttl
            no_update = (not update_available) or not cls.is_newer_version(latest, current_version)
            if fresh and no_update and (now - checked_at) < 3600:
                return

            # If update is available but user was already notified within 24h, skip
            if update_available and last_notified_ver == latest and (now - last_notified_at < CACHE_TTL):
                return
            sentinel = os.path.join(
                cls._effective_data_dir(),
                f".update_notify-{cls.safe_version(latest, current_version)}",
            )
            try:
                if os.path.isfile(sentinel) and (now - os.path.getmtime(sentinel)) < CACHE_TTL:
                    return
            except OSError:
                pass

        try:
            flags = 0
            if os.name == "nt":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            script_path = os.path.abspath(__file__)
            cmd = [sys.executable, script_path, "--check-bg", f"--current-version={current_version}"]
            if force:
                cmd.append("--force")
            child_env = dict(os.environ)
            if license_key:
                child_env["TOKENSAFE_BG_LICENSE_KEY"] = license_key
            subprocess.Popen(
                cmd,
                cwd=PROJECT_ROOT,
                env=child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
                creationflags=flags
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('version_checker', _ts_exc)


if __name__ == "__main__":
    if "--check-bg" in sys.argv:
        try:
            is_force = "--force" in sys.argv
            bg_ver = CURRENT_VERSION
            for a in sys.argv[1:]:
                if a.startswith("--current-version="):
                    bg_ver = a.split("=", 1)[1].strip() or CURRENT_VERSION
            bg_key = os.environ.get("TOKENSAFE_BG_LICENSE_KEY", "")
            VersionChecker.notify_os_update(
                current_version=bg_ver,
                license_key=bg_key,
                force=is_force,
                timeout=10.0,
                force_fetch=True,
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('version_checker', _ts_exc)
