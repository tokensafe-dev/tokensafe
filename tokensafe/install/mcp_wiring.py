"""MCP config, plugin manifest, and proxy wiring mixin."""

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from tokensafe.agent_rules import UNIFIED_TOKENSAFE_RULE
from tokensafe.install._shared import (
    AGENTS_REGISTRY,
    AGENTS_SYNC_MARKER,
    BOLD,
    BUNDLED_SKILLS,
    CURSOR_MDC_HEADER,
    CYAN,
    DIM,
    GREEN,
    HOME,
    LEGACY_SKILL_NAMES,
    MCP_SERVER_PATH,
    POINTER_RULE,
    PROJECT_ROOT,
    PROXY_OPT_OUT_FILE,
    PYTHON_BIN,
    RED,
    RESET,
    SELF_HEAL_LOCK,
    SELF_HEAL_LOCK_STALE_SECONDS,
    SKILL_COPY_MARKER,
    STABLE_LINK_NAME,
    YELLOW,
    _DEFAULT_DETECT_PATHS,
    _app_data_dir,
    _asset_root,
    _engine_version,
    _has_vscode_extension,
    _is_dir_link,
    _read_text_file,
    _remove_dir_link,
    _replace_dir_link,
    _same_path,
    _tokensafe_home,
    _win_long,
    ensure_stable_root,
    fget,
    fset,
    get_installer,
)
from tokensafe.win_paths import quote_hook_command


class _McpWiringMixin:
    """MCP config, plugin manifest, and proxy wiring mixin."""

    _TOML_KEY = r'(?:[A-Za-z0-9_-]+|"[^"\n]*"|\'[^\'\n]*\')'

    _CODEX_SECTION_RE = re.compile(
        r'(?ms)^\[mcp_servers\.tokensafe\]\s*\n'
        r'(?:(?!^\[{1,2}[ \t]*(?!["\']?(?:/|[A-Za-z]:\\))'
        + _TOML_KEY + r'(?:[ \t]*\.[ \t]*' + _TOML_KEY + r')*'
        r'[ \t]*\]{1,2}[ \t]*(?:#[^\n]*)?$).)*'
    )

    _CODEX_ORPHAN_LINE_RE = re.compile(r'(?m)^\s*\["[^"\n]*(?:mcp_server\.py|tokensafe[^"\n]*)"\]\s*\n?')

    PROXY_PORT = 8765

    PROXY_BASE_URL = f"http://127.0.0.1:{PROXY_PORT}"

    PROXY_ENV_KEY = "ANTHROPIC_BASE_URL"

    _PLIST_LABEL = "dev.tokensafe.proxy"

    _SERVICE_NAME = "tokensafe-proxy"

    _TASK_NAME = "TokenSafeProxy"

    _WIRING_BACKUP = "proxy_wiring_backup.json"

    ZCODE_V2_CONFIG = os.path.join(HOME, ".zcode", "v2", "config.json")

    ZCODE_PROVIDER_CONFIG = os.path.join(HOME, ".zcode", "v2", "provider_config.json")

    _ZCODE_CLONE_SUFFIX = "-tokensafe"

    # ZCode plans (Start Plan, Individual/Team Coding Plan) are `account:*`
    # providers the app defines in its own registry: no entry in config.json to
    # clone, no clear-text key to fingerprint, and two plans serve the same model
    # ids. A plan's rule points at the proxy and names its real base URL in this
    # request header, which the proxy routes on ahead of every route table.
    ZCODE_PLAN_UPSTREAM_HEADER = "x-tokensafe-upstream"

    ZCODE_PROVIDER_REGISTRY = os.path.join("config", "provider", "zcode-builtin.json")

    ZCODE_LOG_DIR = os.path.join(HOME, ".zcode", "cli", "log")

    # The plans of ZCode 2026-12-14, for an install whose registry is not where
    # any known layout keeps it. A readable registry wins.
    ZCODE_ACCOUNT_PLANS = {
        "account:zai-start-plan": "https://zcode.z.ai/api/v1/zcode-plan/anthropic",
        "account:bigmodel-start-plan": "https://zcode.z.ai/api/v1/zcode-plan/anthropic",
        "account:zai-individual-coding-plan": "https://api.z.ai/api/anthropic",
        "account:zai-team-coding-plan": "https://api.z.ai/api/anthropic",
        "account:bigmodel-individual-coding-plan": "https://open.bigmodel.cn/api/anthropic",
        "account:bigmodel-team-coding-plan": "https://open.bigmodel.cn/api/anthropic",
        "account:zai-offpeak-idle-plan": "https://zcode.z.ai/api/v1/off-peak/anthropic",
        "account:bigmodel-offpeak-idle-plan": "https://zcode.z.ai/api/v1/off-peak/anthropic",
        "account:zai-highspeed-card": "https://zcode.z.ai/api/v1/highspeed/anthropic",
        "account:bigmodel-highspeed-card": "https://zcode.z.ai/api/v1/highspeed/anthropic",
    }

    @classmethod
    def proxy_health(cls, timeout: float = 1.5) -> bool:
        """True when the local proxy answers /health."""
        try:
            import urllib.request
            with urllib.request.urlopen(f"{cls.PROXY_BASE_URL}/health", timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    @classmethod
    def _wait_proxy_health(cls, timeout: float = 15.0) -> bool:
        """Waits for the daemon to bind /health instead of one-shot probing.

        A launchd/systemd restart imports the engine before listen(); the old
        4.8 s budget produced a false "proxy did not answer" on slower
        machines even though the daemon came up seconds later."""
        deadline = fget("time", time).time() + timeout
        while fget("time", time).time() < deadline:
            if cls.proxy_health(timeout=1.5):
                return True
            fget("time", time).sleep(0.5)
        return False

    @classmethod
    def wire_proxy_config(cls) -> Tuple[bool, str]:
        """Points Claude Code at the local proxy via settings.json env.
        Backs up the previous value for `tokensafe proxy off`."""
        if not cls.proxy_health():
            return False, "proxy is not running on 127.0.0.1:8765 — start it first (`tokensafe proxy on` installs a daemon)"
        config_file = fget("os", os).path.join(fget("HOME", HOME), ".claude", "settings.json")
        fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        previous = env.get(cls.PROXY_ENV_KEY)
        if previous == cls.PROXY_BASE_URL:
            return True, "Claude Code already points at the local proxy"
        # Persist rollback info before mutating user config
        try:
            backup_path = cls._wiring_backup_path()
            fget("os", os).makedirs(fget("os", os).path.dirname(backup_path), exist_ok=True)
            backup = {}
            if fget("os", os).path.exists(backup_path):
                try:
                    with open(backup_path, "r", encoding="utf-8") as f:
                        backup = fget("json", json).load(f)
                except Exception:
                    backup = {}
            backup.setdefault("claude_code", {})["ANTHROPIC_BASE_URL"] = previous
            with open(backup_path, "w", encoding="utf-8") as f:
                fget("json", json).dump(backup, f)
        except Exception:
            pass
        env[cls.PROXY_ENV_KEY] = cls.PROXY_BASE_URL
        data["env"] = env
        cls._atomic_write_json(config_file, data)
        return True, "Claude Code wired: ANTHROPIC_BASE_URL=http://127.0.0.1:8765 (rollback: tokensafe proxy off)"

    @classmethod
    def unwire_proxy_config(cls) -> Tuple[bool, str]:
        """Removes the proxy override and restores the pre-wiring value."""
        config_file = fget("os", os).path.join(fget("HOME", HOME), ".claude", "settings.json")
        if not fget("os", os).path.exists(config_file):
            return True, "nothing to unwire"
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        if env.get(cls.PROXY_ENV_KEY) != cls.PROXY_BASE_URL:
            return True, "Claude Code was not wired to the proxy"
        restored = None
        try:
            backup_path = cls._wiring_backup_path()
            if fget("os", os).path.exists(backup_path):
                with open(backup_path, "r", encoding="utf-8") as f:
                    backup = fget("json", json).load(f)
                restored = (backup.get("claude_code") or {}).get("ANTHROPIC_BASE_URL")
        except Exception:
            restored = None
        if restored:
            env[cls.PROXY_ENV_KEY] = restored
        else:
            env.pop(cls.PROXY_ENV_KEY, None)
        if env:
            data["env"] = env
        else:
            data.pop("env", None)
        cls._atomic_write_json(config_file, data)
        return True, "Claude Code unwired (previous base URL restored)"

    @staticmethod
    def _proxy_routes_path() -> str:
        try:
            from tokensafe.paths import resolve_data_dir
            return fget("os", os).path.join(resolve_data_dir(), "proxy_routes.json")
        except Exception:
            return fget("os", os).path.join(fget("HOME", HOME), ".tokensafe", "data", "proxy_routes.json")

    @classmethod
    def _models_key(cls) -> str:
        # Mirrors `proxy.MODEL_ROUTES_KEY`; kept a literal so the installer does
        # not import the proxy module (which starts a server on import paths).
        return "__models__"

    @classmethod
    def _is_proxy_url(cls, url: str) -> bool:
        """True when this URL points back at the proxy daemon itself."""
        try:
            parsed = urlparse(str(url or "").strip())
            host = (parsed.hostname or "").lower()
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except Exception:
            return False
        return host in ("localhost", "127.0.0.1", "::1") and port == cls.PROXY_PORT

    @classmethod
    def register_model_route(cls, model: str, upstream_url: str) -> Tuple[bool, str]:
        """Routes one model name to a provider base URL.

        Custom providers in ZCode keep their API key encrypted, so the installer
        cannot fingerprint it; the model name is the only clear-text handle.
        The client keeps sending its own key, which the proxy forwards.
        """
        model = str(model or "").strip()
        url = str(upstream_url or "").strip()
        if not model or not url:
            return (False, "model and upstream URL are both required")
        if not url.startswith(("http://", "https://")):
            return (False, f"upstream must be an http(s) URL: {url}")
        if cls._is_proxy_url(url):
            return (False, f"upstream is the proxy itself ({url}) — that would loop; use the provider's real base URL")
        path = cls._proxy_routes_path()
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(path), exist_ok=True)
            routes: Dict[str, Any] = {}
            if fget("os", os).path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        loaded = fget("json", json).load(f)
                    routes = loaded if isinstance(loaded, dict) else {}
                except Exception:
                    routes = {}
            models = routes.get(cls._models_key())
            if not isinstance(models, dict):
                models = {}
            models[model] = url
            routes[cls._models_key()] = models
            tmp_path = f"{path}.tmp.{fget('os', os).getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                fget("json", json).dump(routes, f, indent=2)
            fget("os", os).replace(tmp_path, path)
            return (True, f"{model} -> {url}")
        except Exception as e:
            return (False, f"could not write the route table: {e}")

    @classmethod
    def list_model_routes(cls) -> Dict[str, str]:
        try:
            with open(cls._proxy_routes_path(), "r", encoding="utf-8") as f:
                routes = fget("json", json).load(f)
        except Exception:
            return {}
        models = routes.get(cls._models_key()) if isinstance(routes, dict) else None
        return {str(k): str(v) for k, v in models.items()} if isinstance(models, dict) else {}

    @classmethod
    def remove_model_route(cls, model: str) -> Tuple[bool, str]:
        model = str(model or "").strip()
        path = cls._proxy_routes_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                routes = fget("json", json).load(f)
        except Exception:
            return (False, "no route table yet")
        models = routes.get(cls._models_key()) if isinstance(routes, dict) else None
        if not isinstance(models, dict) or model not in models:
            return (False, f"no model route '{model}'")
        del models[model]
        if models:
            routes[cls._models_key()] = models
        else:
            routes.pop(cls._models_key(), None)
        tmp_path = f"{path}.tmp.{fget('os', os).getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            fget("json", json).dump(routes, f, indent=2)
        fget("os", os).replace(tmp_path, path)
        return (True, f"removed {model}")

    @classmethod
    def zcode_custom_providers(cls) -> List[Dict[str, Any]]:
        """Custom providers ZCode defines itself: id, base URL and model ids.

        Their API keys are encrypted in `credentials.json`, but the upstream base
        URL and the model ids sit in `provider_config.json` in clear text — which
        is exactly what a model route needs. Nothing here reads or needs a key.
        """
        try:
            with open(cls.ZCODE_PROVIDER_CONFIG, "r", encoding="utf-8") as f:
                data = fget("json", json).load(f)
        except Exception:
            return []
        rules = ((data.get("config") or {}).get("providerConfigRules") or {}).get("providerRules")
        if not isinstance(rules, list):
            return []
        found: List[Dict[str, Any]] = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            cfg = rule.get("config") if isinstance(rule.get("config"), dict) else {}
            api = cfg.get("api") if isinstance(cfg.get("api"), dict) else {}
            models = [str(m) for m in (cfg.get("personalModelIds") or []) if str(m).strip()]
            if not models:
                models = [str(m) for m in (cfg.get("modelOrder") or []) if str(m).strip()]
            found.append({
                "provider_id": str(rule.get("providerId") or rule.get("providerName") or ""),
                "base_url": str(api.get("baseUrl") or "").strip().rstrip("/"),
                "models": models,
            })
        return found

    @classmethod
    def auto_model_routes(cls) -> Tuple[int, List[str]]:
        """Registers a model route for every custom provider that names its upstream.

        Run from install/update and `proxy on`: a host-defined provider is
        invisible to key-fingerprint wiring, so without this its traffic never
        reaches the proxy and nothing says why. Providers already pointing at the
        proxy, or with no base URL in the file, are reported instead of guessed.
        """
        added = 0
        notes: List[str] = []
        for entry in cls.zcode_custom_providers():
            provider = entry["provider_id"] or "?"
            base_url = str(entry["base_url"] or "").rstrip("/")
            models = entry["models"]
            if not models:
                notes.append(f"{provider}: no models declared — add a route by hand")
                continue
            if not base_url:
                notes.append(f"{provider}: no base URL in provider_config.json — add a route by hand")
                continue
            if cls._is_proxy_url(base_url):
                hint = f"tokensafe proxy route add --model {models[0]} --upstream <real base URL>"
                notes.append(
                    f"{provider}: base URL is the proxy — its traffic needs a route to "
                    f"the real upstream: {hint}"
                )
                continue
            for model in models:
                ok, _msg = cls.register_model_route(model, base_url)
                if ok:
                    added += 1
        return added, notes

    @classmethod
    def _register_proxy_route(cls, label: str, upstream_url: str, api_key: str) -> bool:
        """Registers a key-fingerprint -> upstream route so the proxy forwards
        this agent's traffic to the provider the key belongs to. Only the key
        FINGERPRINT is stored — the key itself never touches the routes file."""
        if not api_key or not upstream_url:
            return False
        try:
            fp = fget("hashlib", hashlib).sha256(api_key.strip().encode("utf-8")).hexdigest()[:16]
            path = cls._proxy_routes_path()
            fget("os", os).makedirs(fget("os", os).path.dirname(path), exist_ok=True)
            routes: Dict[str, Any] = {}
            if fget("os", os).path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        routes = fget("json", json).load(f)
                except Exception:
                    routes = {}
            if not isinstance(routes, dict):
                routes = {}
            routes[fp] = {"upstream_url": upstream_url, "label": label, "added_at": int(fget("time", time).time())}
            # Atomic write: a truncated routes file makes the proxy silently fall
            # back to its default upstream (the live 400-incident class).
            tmp_path = f"{path}.tmp.{fget('os', os).getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                fget("json", json).dump(routes, f, indent=2)
            fget("os", os).replace(tmp_path, path)
            return True
        except Exception as e:
            try:
                fget("sys", sys).stderr.write(f"[TokenSafe] WARN: proxy route registration failed ({label}): {e}\n")
            except Exception:
                pass
            return False

    @classmethod
    def _wire_zcode_provider(cls) -> Tuple[bool, str]:
        """Points the ZCode desktop app at the local proxy by ADDING a clone of the
        currently enabled provider entry (baseURL swapped, apiKey kept). The original
        entry is only disabled, never mutated — rollback removes the clone and
        re-enables the original. Requires an app restart to take effect."""
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        if not fget("os", os).path.isfile(cls.ZCODE_V2_CONFIG):
            return (False, f"{cls.ZCODE_V2_CONFIG} not found — ZCode desktop provider registry missing")
        data, err = cls._load_json_with_backup(cls.ZCODE_V2_CONFIG)
        if err or not isinstance(data, dict):
            return (False, err or f"Failed to parse {cls.ZCODE_V2_CONFIG}")
        providers = data.get("provider")
        if not isinstance(providers, dict):
            return (False, "no provider entries in the ZCode v2 config")

        # Every enabled original is cloned, not just the first one: the user
        # switches profiles, and one clone for `zai-coding-plan` left a session
        # running on `zai-start-plan` outside the proxy entirely (2026-12-12) —
        # the wiring looked done and no request reached 127.0.0.1:8765.
        enabled_originals = [
            k for k, v in providers.items()
            if isinstance(v, dict) and v.get("enabled") is True and not k.endswith(cls._ZCODE_CLONE_SUFFIX)
        ]
        problems: List[str] = []
        for clone_key in [k for k in providers if k.endswith(cls._ZCODE_CLONE_SUFFIX)]:
            clone = providers.get(clone_key) or {}
            origin_key = clone_key[: -len(cls._ZCODE_CLONE_SUFFIX)]
            base_ok = str((clone.get("options") or {}).get("baseURL", "")).rstrip("/") == cls.PROXY_BASE_URL
            # A clone with no original, or one whose baseURL drifted after an app
            # update, is stale: drop it so the pass below re-derives it.
            if origin_key not in providers or not base_ok:
                del providers[clone_key]

        if not enabled_originals:
            # Steady state: the clones are the only enabled entries and they
            # point here. Re-assert the model list from the original so a model
            # added to the clone by hand (which the upstream does not serve —
            # `deepseek-flash` under a z.ai key answered 400 code 1211) is
            # dropped instead of failing every request.
            changed = False
            clones = []
            for key, entry in list(providers.items()):
                if not isinstance(entry, dict) or not key.endswith(cls._ZCODE_CLONE_SUFFIX):
                    continue
                if entry.get("enabled") is not True:
                    continue
                clones.append(key)
                origin = providers.get(key[: -len(cls._ZCODE_CLONE_SUFFIX)])
                if isinstance(origin, dict) and origin.get("models") is not None:
                    if entry.get("models") != origin.get("models"):
                        entry["models"] = fget("json", json).loads(fget("json", json).dumps(origin["models"]))
                        changed = True
            if clones:
                if changed:
                    cls._atomic_write_json(cls.ZCODE_V2_CONFIG, data)
                    return (True, f"ZCode already wired ({len(clones)} clone(s)); model list re-synced from the originals")
                return (True, f"ZCode already wired to the local proxy ({len(clones)} provider clone(s))")
            return (False, "no enabled provider entry found in the ZCode v2 config")

        wired: List[str] = []
        for enabled_key in enabled_originals:
            src = providers[enabled_key]
            opts = src.get("options") if isinstance(src.get("options"), dict) else {}
            api_key = str(opts.get("apiKey") or "")
            base_url = str(opts.get("baseURL") or "").rstrip("/")
            if not api_key or not base_url:
                problems.append(f"{enabled_key} lacks apiKey/baseURL")
                continue
            # Anthropic-kind upstreams need the full messages endpoint on the route.
            # Append for a bare host (https://api.anthropic.com) or an /anthropic
            # mirror base (https://api.z.ai/api/anthropic); leave other paths alone.
            upstream = base_url
            if str(src.get("kind") or "").lower() == "anthropic" and not upstream.endswith("/v1/messages"):
                after_host = upstream.split("://", 1)[-1]
                path = "/" + after_host.split("/", 1)[1] if "/" in after_host else ""
                if not path or path.rstrip("/").endswith("/anthropic"):
                    upstream = f"{upstream.rstrip('/')}/v1/messages"
            if not cls._register_proxy_route(f"zcode:{enabled_key}", upstream, api_key):
                problems.append(f"route registration failed for {enabled_key}")
            clone = fget("json", json).loads(fget("json", json).dumps(src))
            clone["enabled"] = True
            clone["name"] = f"{src.get('name') or enabled_key} — TokenSafe Proxy"
            if not isinstance(clone.get("options"), dict):
                clone["options"] = {}
            clone["options"]["baseURL"] = cls.PROXY_BASE_URL
            providers[f"{enabled_key}{cls._ZCODE_CLONE_SUFFIX}"] = clone
            src["enabled"] = False
            wired.append(enabled_key)

        if not wired:
            return (False, "no provider could be wired: " + "; ".join(problems or ["unknown"]))

        cls._atomic_write_json(cls.ZCODE_V2_CONFIG, data)
        msg = (
            f"ZCode wired: {len(wired)} provider(s) cloned -> {cls.PROXY_BASE_URL} "
            f"({', '.join(wired)}; originals disabled). Rollback: tokensafe proxy off; "
            f"restart the ZCode app to pick up the new providers"
        )
        if problems:
            msg += " [WARN: " + "; ".join(problems) + "]"
        return (True, msg)

    @classmethod
    def _unwire_zcode_provider(cls) -> Tuple[bool, str]:
        """Removes the TokenSafe provider clone and re-enables the original entry."""
        if not fget("os", os).path.isfile(cls.ZCODE_V2_CONFIG):
            return (True, "ZCode v2 config not found — nothing to unwire")
        data, err = cls._load_json_with_backup(cls.ZCODE_V2_CONFIG)
        if err or not isinstance(data, dict):
            return (False, err or f"Failed to parse {cls.ZCODE_V2_CONFIG}")
        providers = data.get("provider")
        if not isinstance(providers, dict):
            return (True, "ZCode not wired (no provider entries)")
        clone_keys = [k for k, v in providers.items() if isinstance(v, dict) and k.endswith(cls._ZCODE_CLONE_SUFFIX)]
        if not clone_keys:
            return (True, "ZCode not wired (no provider clone present)")
        # A deliberate switch to another provider must survive `proxy off`. Read
        # once, before the loop: after the first original is re-enabled it would
        # look like a switch and block the rest of the restore.
        deliberate = any(
            isinstance(v, dict) and v.get("enabled") is True and not k.endswith(cls._ZCODE_CLONE_SUFFIX)
            for k, v in providers.items()
        )
        for ck in clone_keys:
            clone = providers.get(ck) or {}
            origin_key = ck[: -len(cls._ZCODE_CLONE_SUFFIX)]
            was_wired = clone.get("enabled") is True
            del providers[ck]
            origin = providers.get(origin_key)
            # Re-enable every original this wiring had taken out of service, so a
            # rollback restores all profiles and not just the last one. When the
            # user enabled some other profile themselves, originals stay off so
            # `proxy off` never leaves two enabled providers.
            if was_wired and not deliberate and isinstance(origin, dict) and origin.get("enabled") is not True:
                origin["enabled"] = True
        cls._atomic_write_json(cls.ZCODE_V2_CONFIG, data)
        return (True, f"ZCode unwired: {len(clone_keys)} provider clone(s) removed (restart the app)")

    @staticmethod
    def _zcode_install_dirs(base: str) -> List[str]:
        """`base` itself and its `zcode*` subdirectories (the app's folder name varies)."""
        found = [base]
        try:
            found.extend(fget("os", os).path.join(base, name) for name in fget("os", os).listdir(base)
                         if name.lower().startswith("zcode"))
        except OSError:
            pass
        return found

    @classmethod
    def _zcode_provider_registry_path(cls) -> Optional[str]:
        """Where the installed ZCode app keeps its built-in provider registry.

        The app bundle on macOS, then every layout electron-builder and the
        Setup use elsewhere: `<install>/resources/config/provider` next to the
        app, under `/opt`, `%LOCALAPPDATA%\\Programs`, `%PROGRAMFILES%` or
        `%PROGRAMFILES(X86)%`.
        """
        env = fget("os", os).environ
        bases = ["/opt", env.get("PROGRAMFILES") or "", env.get("PROGRAMFILES(X86)") or ""]
        if env.get("LOCALAPPDATA"):
            bases.insert(0, fget("os", os).path.join(env["LOCALAPPDATA"], "Programs"))
        roots = [
            fget("os", os).path.join("/Applications", "ZCode.app", "Contents", "Resources"),
            fget("os", os).path.join(fget("HOME", HOME), "Applications", "ZCode.app", "Contents", "Resources"),
        ]
        for base in bases:
            if base:
                roots.extend(cls._zcode_install_dirs(base))
        for root in roots:
            # A base that already is `resources`, and one that contains it.
            for relative in (cls.ZCODE_PROVIDER_REGISTRY,
                             fget("os", os).path.join("resources", cls.ZCODE_PROVIDER_REGISTRY)):
                path = fget("os", os).path.join(root, relative)
                if fget("os", os).path.isfile(path):
                    return path
        return None

    @classmethod
    def _registry_account_plans(cls, node: Any, out: Dict[str, str]) -> Dict[str, str]:
        """Collects `{providerId: config.api.baseUrl}` of every account provider.

        Walks the whole document: the registry stores its tables as encoded maps
        and the layout is the app's to change.
        """
        if isinstance(node, dict):
            config = node.get("config")
            api = config.get("api") if isinstance(config, dict) else None
            base = api.get("baseUrl") if isinstance(api, dict) else None
            provider_id = node.get("providerId")
            if (isinstance(provider_id, str) and provider_id.startswith("account:")
                    and isinstance(base, str) and base.strip()):
                out[provider_id] = base.strip().rstrip("/")
            for value in node.values():
                cls._registry_account_plans(value, out)
        elif isinstance(node, list):
            for item in node:
                cls._registry_account_plans(item, out)
        return out

    @classmethod
    def _zcode_account_plans(cls) -> Tuple[Dict[str, str], bool]:
        """The account plans ZCode declares, and whether its registry named them.

        The registry is read so a plan added by a ZCode update is wired by the
        next install/update; the built-in table stands in when the file is not
        where any known install keeps it.
        """
        registry = cls._zcode_provider_registry_path()
        if not registry:
            return dict(cls.ZCODE_ACCOUNT_PLANS), False
        try:
            with open(registry, "r", encoding="utf-8") as f:
                return cls._registry_account_plans(fget("json", json).load(f), {}), True
        except Exception:
            return dict(cls.ZCODE_ACCOUNT_PLANS), False

    @staticmethod
    def _zcode_plan_rules(data: Dict[str, Any], create: bool) -> Optional[List[Any]]:
        """ZCode's `providerRules` list, created when `create` asks for it."""
        config = data.get("config")
        if not isinstance(config, dict):
            if not create:
                return None
            config = {}
            data["config"] = config
        box = config.get("providerConfigRules")
        if not isinstance(box, dict):
            if not create:
                return None
            box = {}
            config["providerConfigRules"] = box
        rules = box.get("providerRules")
        if not isinstance(rules, list):
            if not create:
                return None
            rules = []
            box["providerRules"] = rules
        return rules

    @classmethod
    def _wire_zcode_account_plans(cls) -> Tuple[bool, str]:
        """Points ZCode's account plans (Start Plan, Coding Plan) at the proxy.

        A plan has no entry in config.json to clone and no clear-text key to
        fingerprint, and two plans serve the same model ids, so a model route
        cannot tell them apart either. Its rule in provider_config.json gets an
        `api` overlay instead: base URL = the proxy, plus a header naming the
        plan's real base URL, which the proxy routes on ahead of every route
        table. Nothing else in the rule is touched; the app takes notice after
        a restart.
        """
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        path = cls.ZCODE_PROVIDER_CONFIG
        existed = fget("os", os).path.isfile(path)
        data, err = cls._load_json_with_backup(path)
        if err or not isinstance(data, dict):
            return (False, err or f"Failed to parse {path}")
        plans, declared = cls._zcode_account_plans()
        rules = cls._zcode_plan_rules(data, create=True)
        # Without a readable registry a plan id is not proof that this ZCode
        # declares it, and a rule for an unknown id comes back as an incomplete
        # personal provider: wire the plans it already keeps a rule for only.
        known = {str(r.get("providerId") or "") for r in rules if isinstance(r, dict)}
        header = cls.ZCODE_PLAN_UPSTREAM_HEADER
        changed = False
        wired: List[str] = []
        for provider_id in sorted(plans):
            upstream = plans[provider_id]
            if not declared and provider_id not in known:
                continue
            rule = next((r for r in rules if isinstance(r, dict) and r.get("providerId") == provider_id), None)
            if rule is None:
                rule = {"providerId": provider_id}
                rules.append(rule)
            rule_config = rule.get("config")
            if not isinstance(rule_config, dict):
                rule_config = {}
                rule["config"] = rule_config
            api = rule_config.get("api")
            if not isinstance(api, dict):
                api = {}
                rule_config["api"] = api
            headers = api.get("headers")
            if not isinstance(headers, dict):
                headers = {}
                api["headers"] = headers
            if api.get("baseUrl") != cls.PROXY_BASE_URL or headers.get(header) != upstream:
                cls._remember_zcode_plan_overlay(provider_id, api, headers)
                api["baseUrl"] = cls.PROXY_BASE_URL
                headers[header] = upstream
                changed = True
            wired.append(provider_id)
        if declared:
            # A plan the app no longer declares must not keep a stale route.
            for rule in list(rules):
                if isinstance(rule, dict) and str(rule.get("providerId") or "") not in plans:
                    changed = cls._remove_zcode_plan_overlay(rules, rule) or changed
        if not wired:
            return (False, "no ZCode account plan could be wired: the registry lists none "
                           "and no plan has a rule in provider_config.json")
        if not existed:
            # A file ZCode never wrote: the smallest document its schema accepts.
            data.setdefault("schemaVersion", 1)
            data["config"].setdefault(
                "modelConfigRules", {"providerModelRules": [], "manualProviderModelRules": []}
            )
            changed = True
        if not changed:
            return (True, f"ZCode account plans already wired ({len(wired)})")
        cls._atomic_write_json(path, data)
        return (True, f"ZCode account plans wired: {', '.join(wired)} "
                      f"(rollback: tokensafe proxy off; restart the ZCode app)")

    @classmethod
    def _remember_zcode_plan_overlay(cls, provider_id: str, api: Dict[str, Any], headers: Dict[str, Any]) -> None:
        """Saves what a plan's `api` overlay held before the wiring replaced it."""
        try:
            backup_path = cls._wiring_backup_path()
            fget("os", os).makedirs(fget("os", os).path.dirname(backup_path), exist_ok=True)
            backup: Dict[str, Any] = {}
            if fget("os", os).path.exists(backup_path):
                try:
                    with open(backup_path, "r", encoding="utf-8") as f:
                        loaded = fget("json", json).load(f)
                    backup = loaded if isinstance(loaded, dict) else {}
                except Exception:
                    backup = {}
            section = backup.setdefault("zcode_account_plans", {})
            if not isinstance(section, dict):
                section = {}
                backup["zcode_account_plans"] = section
            section.setdefault(provider_id, {
                "baseUrl": api.get("baseUrl"),
                "header": headers.get(cls.ZCODE_PLAN_UPSTREAM_HEADER),
            })
            cls._atomic_write_json(backup_path, backup)
        except Exception:
            pass

    @classmethod
    def _zcode_plan_overlays_remembered(cls) -> Dict[str, Any]:
        try:
            with open(cls._wiring_backup_path(), "r", encoding="utf-8") as f:
                data = fget("json", json).load(f)
            section = data.get("zcode_account_plans") if isinstance(data, dict) else None
            return section if isinstance(section, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _strip_zcode_plan_overlay(cls, rule: Dict[str, Any]) -> bool:
        """Takes the proxy overlay out of one plan rule; True when it held one."""
        rule_config = rule.get("config")
        api = rule_config.get("api") if isinstance(rule_config, dict) else None
        headers = api.get("headers") if isinstance(api, dict) else None
        header = cls.ZCODE_PLAN_UPSTREAM_HEADER
        if not isinstance(headers, dict) or header not in headers:
            return False
        was = cls._zcode_plan_overlays_remembered().get(str(rule.get("providerId") or ""))
        previous = was if isinstance(was, dict) else {}
        headers.pop(header, None)
        if headers:
            api["headers"] = headers
        else:
            api.pop("headers", None)
        if previous.get("baseUrl"):
            api["baseUrl"] = previous["baseUrl"]
        else:
            api.pop("baseUrl", None)
        if not api:
            rule_config.pop("api", None)
        if not rule_config:
            rule.pop("config", None)
        return True

    @classmethod
    def _remove_zcode_plan_overlay(cls, rules: List[Any], rule: Dict[str, Any]) -> bool:
        """Strips one plan rule and drops it when the overlay was all it held."""
        if not cls._strip_zcode_plan_overlay(rule):
            return False
        if set(rule) <= {"providerId"} and rule in rules:
            rules.remove(rule)
        return True

    @classmethod
    def _unwire_zcode_account_plans(cls) -> Tuple[bool, str]:
        """Removes the account-plan overlay and restores what each rule had before."""
        path = cls.ZCODE_PROVIDER_CONFIG
        if not fget("os", os).path.isfile(path):
            return (True, "ZCode account plans not wired (no provider_config.json)")
        data, err = cls._load_json_with_backup(path)
        if err or not isinstance(data, dict):
            return (False, err or f"Failed to parse {path}")
        rules = cls._zcode_plan_rules(data, create=False)
        if rules is None:
            return (True, "ZCode account plans not wired")
        removed: List[str] = []
        for rule in list(rules):
            if isinstance(rule, dict) and cls._remove_zcode_plan_overlay(rules, rule):
                removed.append(str(rule.get("providerId") or "?"))
        if not removed:
            return (True, "ZCode account plans not wired")
        cls._atomic_write_json(path, data)
        return (True, f"ZCode account plans unwired: {', '.join(removed)} (restart the ZCode app)")

    @classmethod
    def _zcode_account_plans_wired(cls) -> List[str]:
        """Account plans whose rule currently points at the proxy."""
        try:
            if not fget("os", os).path.isfile(cls.ZCODE_PROVIDER_CONFIG):
                return []
            with open(cls.ZCODE_PROVIDER_CONFIG, "r", encoding="utf-8") as f:
                rules = cls._zcode_plan_rules(fget("json", json).load(f), create=False) or []
        except Exception:
            return []
        wired: List[str] = []
        for rule in rules:
            if not isinstance(rule, dict) or not isinstance(rule.get("config"), dict):
                continue
            api = rule["config"].get("api")
            headers = api.get("headers") if isinstance(api, dict) else None
            if (isinstance(api, dict) and api.get("baseUrl") == cls.PROXY_BASE_URL
                    and isinstance(headers, dict) and headers.get(cls.ZCODE_PLAN_UPSTREAM_HEADER)):
                wired.append(str(rule.get("providerId") or ""))
        return wired

    @staticmethod
    def _zcode_log_field(line: str, name: str) -> str:
        """`\"name\":\"value\"` of one JSON log line, spaced after the colon or not."""
        for needle in (f'"{name}":"', f'"{name}": "'):
            value = line.partition(needle)[2].partition('"')[0]
            if value:
                return value
        return ""

    @staticmethod
    def _zcode_log_tail(path: str, max_bytes: int) -> List[str]:
        """The last `max_bytes` of a log file as lines (the cut first record dropped)."""
        try:
            with open(path, "rb") as f:
                size = f.seek(0, 2)
                f.seek(max(0, size - max_bytes))
                raw = f.read()
        except OSError:
            return []
        lines = raw.decode("utf-8", "replace").split("\n")
        return lines[1:] if size > max_bytes else lines

    @classmethod
    def _zcode_direct_traffic_today(cls, tail_bytes: int = 2000000) -> Dict[str, int]:
        """ZCode model requests that went straight to a provider today: `profile -> host: n`.

        `proxy status` reads the provider clones and calls ZCode wired while a
        session runs on a profile that was never routed (2026-12-12, 12-15 and
        12-18). The host's own log says which profile actually made requests, so
        the status can name it. Only the tail of today's log is read, and
        nothing here raises.
        """
        counts: Dict[str, int] = {}
        try:
            day = fget("time", time).strftime("%Y-%m-%d", fget("time", time).localtime())
            path = fget("os", os).path.join(cls.ZCODE_LOG_DIR, f"zcode-{day}.jsonl")
            for line in cls._zcode_log_tail(path, tail_bytes):
                if cls._zcode_log_field(line, "event") != "model.sdk.stream.completed":
                    continue
                base = cls._zcode_log_field(line, "baseURL")
                if not base or cls._is_proxy_url(base):
                    continue
                profile = cls._zcode_log_field(line, "providerId") or "?"
                label = f"{profile} -> {urlparse(base).hostname or '?'}"
                counts[label] = counts.get(label, 0) + 1
        except Exception:
            return counts
        return counts

    CODEX_CONFIG = os.path.join(HOME, ".codex", "config.toml")


    _CODEX_BLOCK_START = "# --- TokenSafe proxy (managed) ---"

    _CODEX_BLOCK_END = "# --- end TokenSafe proxy ---"

    # A duplicated table header makes the whole file invalid TOML, so the
    # repair path has to recognise the two headers it may see twice.
    _CODEX_PROVIDER_HEADER_RE = re.compile(
        r'^\s*\[\s*model_providers\s*\.\s*(?:"tokensafe"|tokensafe)\s*\]\s*(?:#.*)?$'
    )

    _CODEX_MCP_HEADER_RE = re.compile(
        r'^\s*\[\s*mcp_servers\s*\.\s*(?:"tokensafe"|tokensafe)\s*\]\s*(?:#.*)?$'
    )

    @classmethod
    def _codex_block(cls) -> List[str]:
        return [
            cls._CODEX_BLOCK_START,
            "[model_providers.tokensafe]",
            'name = "TokenSafe proxy"',
            f'base_url = "{cls.PROXY_BASE_URL}/v1"',
            'env_key = "OPENAI_API_KEY"',
            'wire_api = "responses"',
            cls._CODEX_BLOCK_END,
        ]

    @staticmethod
    def _strip_managed_block(lines: List[str], start: str, end: str) -> List[str]:
        """Drops a previously written block between its two marker lines."""
        out: List[str] = []
        skipping = False
        for line in lines:
            stripped = line.strip()
            if stripped == start:
                skipping = True
                continue
            if skipping:
                if stripped == end:
                    skipping = False
                continue
            out.append(line)
        return out

    @staticmethod
    def _strip_managed_block(lines: List[str], start: str, end: str) -> List[str]:
        """Drops a previously written block between its two marker lines.

        An unclosed start marker (the user deleted the end line, or a tool
        stripped comments) must not swallow the rest of the file: before this
        guard a missing end marker dropped every provider and MCP server
        that came after it. With no end marker only the managed provider
        table that directly follows the marker is removed.
        """
        out: List[str] = []
        index, total = 0, len(lines)
        while index < total:
            if lines[index].strip() != start:
                out.append(lines[index])
                index += 1
                continue
            stop = index + 1
            while stop < total and lines[stop].strip() != end:
                stop += 1
            if stop < total:
                index = stop + 1
                continue
            head = index + 1
            while head < total and not lines[head].lstrip().startswith("["):
                head += 1
            if head < total and _McpWiringMixin._CODEX_PROVIDER_HEADER_RE.match(lines[head]):
                stop = head + 1
                while stop < total and not lines[stop].lstrip().startswith("["):
                    stop += 1
                index = stop
            else:
                index += 1
        return out

    @classmethod
    def _strip_codex_provider_table(cls, lines: List[str], provider_id: str = "tokensafe") -> List[str]:
        """Removes every `[model_providers.<provider_id>]` table (header + body).

        A leftover unmarked copy plus the managed block makes the file invalid
        TOML (`Cannot declare ('model_providers', 'tokensafe') twice`), which
        is why both wiring and unwiring drop any copy before writing one.
        """
        quoted = f'"{provider_id}"'
        pattern = re.compile(
            r'^\s*\[\s*model_providers\s*\.\s*(?:' + re.escape(provider_id)
            + '|' + re.escape(quoted) + r')\s*\]\s*(?:#.*)?$'
        )
        out: List[str] = []
        skipping = False
        for line in lines:
            stripped = line.lstrip()
            if line.strip() in (cls._CODEX_BLOCK_START, cls._CODEX_BLOCK_END):
                skipping = False
            elif stripped.startswith("[") and not stripped.startswith("[["):
                skipping = bool(pattern.match(line))
                if skipping:
                    continue
            if skipping:
                continue
            out.append(line)
        return out

    @classmethod
    def _managed_block_line_mask(cls, lines: List[str]) -> List[bool]:
        """True for each line that sits between the two managed markers."""
        mask: List[bool] = []
        inside = False
        for line in lines:
            stripped = line.strip()
            if stripped == cls._CODEX_BLOCK_START:
                inside = True
                mask.append(True)
                continue
            if stripped == cls._CODEX_BLOCK_END:
                inside = False
                mask.append(True)
                continue
            mask.append(inside)
        return mask

    @classmethod
    def _dedupe_codex_tables(cls, content: str) -> str:
        """Keeps one copy of the Codex tables that must not be declared twice.

        Codex rejects the whole file when `[model_providers.tokensafe]` (or the
        MCP server table) appears twice: "Cannot declare ('model_providers',
        'tokensafe') twice". The marker-enclosed copy is kept; an unmarked
        duplicate is what TokenSafe left behind when the marker comments were
        lost between runs.
        """
        lines = content.splitlines()
        if not lines:
            return content
        managed = cls._managed_block_line_mask(lines)
        for header_re in (cls._CODEX_PROVIDER_HEADER_RE, cls._CODEX_MCP_HEADER_RE):
            hits = [i for i, line in enumerate(lines) if header_re.match(line)]
            if len(hits) < 2:
                continue
            keep = next((i for i in hits if managed[i]), hits[0])
            spans: List[Tuple[int, int]] = []
            for idx in sorted(set(hits) - {keep}):
                end = idx + 1
                while end < len(lines):
                    stop = lines[end].strip()
                    nxt = lines[end].lstrip()
                    if stop in (cls._CODEX_BLOCK_START, cls._CODEX_BLOCK_END):
                        break
                    if nxt.startswith("[") and not nxt.startswith("[["):
                        break
                    end += 1
                spans.append((idx, end))
            for start, end in reversed(spans):
                del lines[start:end]
        result = "\n".join(lines)
        if content.endswith("\n") and not result.endswith("\n"):
            result += "\n"
        return result

    @staticmethod
    def _set_top_level_toml_key(lines: List[str], key: str, value: str) -> Tuple[List[str], Optional[str]]:
        """Sets a key that must stay outside any table; returns its previous value.

        Codex reads `model_provider` from the top level, so a same-named key
        inside `[model_providers.openai]` must not be touched or trusted.
        """
        lines = list(lines)
        pattern = fget("re", re).compile(rf'^\s*{fget("re", re).escape(key)}\s*=\s*"([^"]*)"\s*$')
        first_table = len(lines)
        for index, line in enumerate(lines):
            if line.lstrip().startswith("["):
                first_table = index
                break
        for index in range(first_table):
            match = pattern.match(lines[index])
            if match:
                previous = match.group(1)
                lines[index] = f'{key} = "{value}"'
                return lines, previous
        insertion: List[str] = [f'{key} = "{value}"']
        if first_table:
            insertion.append("")
        lines[first_table:first_table] = insertion
        return lines, None

    @staticmethod
    def _codex_provider_base(lines: List[str], provider_id: str) -> str:
        """The `base_url` of a named `[model_providers.<id>]` table, or ''."""
        if not provider_id:
            return ""
        header = f"[model_providers.{provider_id}]"
        inside = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("["):
                inside = stripped == header
                continue
            if inside:
                match = fget("re", re).match(r'^\s*base_url\s*=\s*"([^"]+)"', line)
                if match:
                    return match.group(1).strip()
        return ""

    @classmethod
    def _wire_codex_provider(cls) -> Tuple[bool, str]:
        """Points Codex CLI at the proxy with a managed `model_providers` block."""
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        path = cls.CODEX_CONFIG
        text = ""
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(path), exist_ok=True)
            if fget("os", os).path.exists(path):
                cls._backup_config(path)
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
        except Exception as e:
            return (False, f"could not read {path}: {e}")
        lines = cls._strip_managed_block(text.splitlines(), cls._CODEX_BLOCK_START, cls._CODEX_BLOCK_END)
        lines = cls._strip_codex_provider_table(lines)
        model = ""
        for line in lines:
            if line.lstrip().startswith("["):
                break
            match = fget("re", re).match(r'^\s*model\s*=\s*"([^"]+)"', line)
            if match:
                model = match.group(1)
                break
        lines, previous_provider = cls._set_top_level_toml_key(lines, "model_provider", "tokensafe")
        if previous_provider != "tokensafe":
            cls._remember_wiring_value("codex", "model_provider", previous_provider)
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")
        lines.extend(cls._codex_block())
        try:
            tmp_path = f"{path}.tmp.{fget('os', os).getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            fget("os", os).replace(tmp_path, path)
        except Exception as e:
            return (False, f"could not write {path}: {e}")
        message = (f"Codex wired: model_provider = tokensafe "
                   f"({cls.PROXY_BASE_URL}/v1, wire_api = responses)")
        if model:
            upstream = (cls._codex_provider_base(lines, previous_provider or "")
                        or "https://api.openai.com/v1")
            ok, route_msg = cls.register_model_route(model, upstream)
            message += f"; route {route_msg}" if ok else f"; route NOT set ({route_msg})"
        else:
            message += "; no top-level `model` — add a route by hand (proxy route add --model …)"
        message += ". Codex sends OPENAI_API_KEY, so keep it set in its environment."
        return (True, message)

    @classmethod
    def _unwire_codex_provider(cls) -> Tuple[bool, str]:
        """Removes the managed block and restores the previous `model_provider`."""
        path = cls.CODEX_CONFIG
        if not fget("os", os).path.isfile(path):
            return (True, "Codex config not found — nothing to unwire")
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as e:
            return (False, f"could not read {path}: {e}")
        has_block = any(cls._CODEX_PROVIDER_HEADER_RE.match(line) for line in text.splitlines())
        if (cls._CODEX_BLOCK_START not in text and 'model_provider = "tokensafe"' not in text
                and not has_block):
            return (True, "Codex not wired")
        lines = cls._strip_managed_block(text.splitlines(), cls._CODEX_BLOCK_START, cls._CODEX_BLOCK_END)
        lines = cls._strip_codex_provider_table(lines)
        previous: Optional[str] = None
        try:
            with open(cls._wiring_backup_path(), "r", encoding="utf-8") as f:
                backup = fget("json", json).load(f)
            previous = ((backup.get("codex") or {}).get("model_provider")
                        if isinstance(backup, dict) else None)
        except Exception:
            previous = None
        out: List[str] = []
        for line in lines:
            if fget("re", re).match(r'^\s*model_provider\s*=\s*"tokensafe"\s*$', line):
                if previous:
                    out.append(f'model_provider = "{previous}"')
                continue
            out.append(line)
        try:
            cls._backup_config(path)
            tmp_path = f"{path}.tmp.{fget('os', os).getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + ("\n" if out else ""))
            fget("os", os).replace(tmp_path, path)
        except Exception as e:
            return (False, f"could not write {path}: {e}")
        return (True, "Codex unwired: TokenSafe provider block removed"
                     + (f" (model_provider restored to {previous})" if previous else ""))

    _CURSOR_STATE_KEY = ("src.vs.platform.reactivestorage.browser."
                         "reactiveStorageServiceImpl.persistentStorage.applicationUser")

    @staticmethod
    def _cursor_state_db() -> str:
        if fget("sys", sys).platform == "darwin":
            return fget("os", os).path.join(fget("HOME", HOME), "Library", "Application Support", "Cursor",
                                "User", "globalStorage", "state.vscdb")
        if fget("os", os).name == "nt":
            appdata = fget("os", os).environ.get("APPDATA") or fget("os", os).path.join(fget("HOME", HOME), "AppData", "Roaming")
            return fget("os", os).path.join(appdata, "Cursor", "User", "globalStorage", "state.vscdb")
        return fget("os", os).path.join(fget("HOME", HOME), ".config", "Cursor", "User", "globalStorage", "state.vscdb")

    @staticmethod
    def _cursor_app_running() -> bool:
        """True while Cursor/Grok Build holds its state store open."""
        try:
            proc = fget("subprocess", subprocess).run(
                ["pgrep", "-f", r"Cursor\.app/Contents/MacOS/Cursor|Grok Build\.app/Contents/MacOS"],
                capture_output=True, text=True, timeout=5,
            )
            return proc.returncode == 0
        except Exception:
            return False

    @classmethod
    def _read_cursor_state(cls, db_path: str) -> Optional[Dict[str, Any]]:
        import sqlite3
        if not db_path or not fget("os", os).path.isfile(db_path):
            return None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        except Exception:
            return None
        try:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?",
                               (cls._CURSOR_STATE_KEY,)).fetchone()
        except Exception:
            return None
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        try:
            data = fget("json", json).loads(row[0])
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    @classmethod
    def _write_cursor_state(cls, db_path: str, state: Dict[str, Any]) -> bool:
        import sqlite3
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            try:
                conn.execute("UPDATE ItemTable SET value = ? WHERE key = ?",
                             (fget("json", json).dumps(state, ensure_ascii=False), cls._CURSOR_STATE_KEY))
                conn.commit()
            finally:
                conn.close()
            return True
        except Exception:
            return False

    @classmethod
    def _cursor_manual_step(cls) -> str:
        return (f"set Settings → Models → Override OpenAI Base URL to {cls.PROXY_BASE_URL}/v1 "
                "and paste your OpenAI key once")

    @classmethod
    def _wire_cursor_provider(cls) -> Tuple[bool, str]:
        """Points Cursor / Grok Build at the proxy through its state store."""
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        db_path = cls._cursor_state_db()
        if not fget("os", os).path.isfile(db_path):
            return (True, "Cursor is not installed (no state.vscdb) — nothing to wire")
        want = f"{cls.PROXY_BASE_URL}/v1"
        state = cls._read_cursor_state(db_path)
        if state is None:
            return (False, "Cursor model state is unreadable — " + cls._cursor_manual_step())
        if str(state.get("openAIBaseUrl") or "").rstrip("/") == want:
            return (True, "Cursor already points at the local proxy")
        if cls._cursor_app_running():
            return (False, "Cursor is running — quit it and run `tokensafe proxy on` again, or "
                           + cls._cursor_manual_step())
        backup = db_path + ".tokensafe-backup"
        try:
            if not fget("os", os).path.exists(backup):
                fget("shutil", shutil).copy2(db_path, backup)
        except Exception as e:
            return (False, f"could not back up Cursor's state store: {e}")
        cls._remember_wiring_value("cursor", "openAIBaseUrl", state.get("openAIBaseUrl"))
        cls._remember_wiring_value("cursor", "useOpenAIKey", state.get("useOpenAIKey"))
        # Only the base URL is ours to set. `useOpenAIKey` decides whether the app
        # talks to OpenAI with YOUR key at all, and the key itself lives in
        # safeStorage where a shell cannot write it: flipping the switch here would
        # point a working subscription setup at a key that is not there. The user
        # turns it on in Settings → Models, together with pasting the key.
        uses_own_key = state.get("useOpenAIKey") is True
        state["openAIBaseUrl"] = want
        if not cls._write_cursor_state(db_path, state):
            return (False, "could not write Cursor's model state — " + cls._cursor_manual_step())
        verified = cls._read_cursor_state(db_path) or {}
        if str(verified.get("openAIBaseUrl") or "").rstrip("/") != want:
            return (False, "Cursor did not keep the new base URL — " + cls._cursor_manual_step())
        if not uses_own_key:
            return (True, f"Cursor base URL set to {want}, but the app still uses its bundled models — "
                          f"turn on Settings → Models → Use OpenAI API Key and paste your key once; "
                          f"only that traffic reaches the proxy")
        return (True, f"Cursor wired: openAIBaseUrl = {want} "
                      f"(restart Cursor; it sends your own OpenAI key, which the proxy forwards — "
                      f"add a route for each model: tokensafe proxy route add --model <id> --upstream <base>)")

    @classmethod
    def _unwire_cursor_provider(cls) -> Tuple[bool, str]:
        """Restores the pre-TokenSafe base URL in Cursor / Grok Build."""
        db_path = cls._cursor_state_db()
        if not fget("os", os).path.isfile(db_path):
            return (True, "Cursor not installed — nothing to unwire")
        want = f"{cls.PROXY_BASE_URL}/v1"
        state = cls._read_cursor_state(db_path)
        if state is None:
            return (True, "Cursor model state is unreadable — nothing to unwire")
        if str(state.get("openAIBaseUrl") or "").rstrip("/") != want:
            return (True, "Cursor not wired")
        if cls._cursor_app_running():
            return (False, "Cursor is running — quit it and run `tokensafe proxy off` again")
        previous: Dict[str, Any] = {}
        try:
            with open(cls._wiring_backup_path(), "r", encoding="utf-8") as f:
                data = fget("json", json).load(f)
            previous = ((data.get("cursor") or {}) if isinstance(data, dict) else {})
        except Exception:
            previous = {}
        if previous.get("openAIBaseUrl"):
            state["openAIBaseUrl"] = previous["openAIBaseUrl"]
        else:
            state.pop("openAIBaseUrl", None)
        if previous.get("useOpenAIKey") is None:
            state.pop("useOpenAIKey", None)
        else:
            state["useOpenAIKey"] = previous["useOpenAIKey"]
        if not cls._write_cursor_state(db_path, state):
            return (False, f"could not write Cursor's model state — restore {db_path}.tokensafe-backup")
        return (True, "Cursor unwired: model base URL restored (restart Cursor)")

    @classmethod
    def install_proxy_daemon(cls) -> Tuple[bool, str]:
        """Keeps `tokensafe proxy` running: launchd (macOS), systemd user unit
        (Linux) or a Task Scheduler logon task (Windows)."""
        python_bin = fget("sys", sys).executable or fget("PYTHON_BIN", PYTHON_BIN)
        if fget("sys", sys).platform == "win32":
            return cls._install_windows_daemon(python_bin)
        if fget("sys", sys).platform == "darwin":
            launch_dir = fget("os", os).path.join(fget("HOME", HOME), "Library", "LaunchAgents")
            fget("os", os).makedirs(launch_dir, exist_ok=True)
            plist_path = fget("os", os).path.join(launch_dir, f"{cls._PLIST_LABEL}.plist")
            log_path = fget("os", os).path.join(fget("HOME", HOME), ".tokensafe", "data", "proxy.log")
            fget("os", os).makedirs(fget("os", os).path.dirname(log_path), exist_ok=True)
            plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{cls._PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{python_bin}</string>
    <string>-u</string>
    <string>-m</string>
    <string>tokensafe.proxy</string>
    <string>{cls.PROXY_PORT}</string>
  </array>
  <key>WorkingDirectory</key><string>{fget('PROJECT_ROOT', PROJECT_ROOT)}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log_path}</string>
  <key>StandardErrorPath</key><string>{log_path}</string>
</dict>
</plist>
"""
            with open(plist_path, "w", encoding="utf-8") as f:
                f.write(plist)
            fget("subprocess", subprocess).run(["launchctl", "unload", plist_path], capture_output=True)
            res = fget("subprocess", subprocess).run(["launchctl", "load", "-w", plist_path], capture_output=True, text=True)
            if res.returncode != 0:
                return False, f"launchctl load failed: {(res.stderr or '').strip()[:160]}"
            return True, f"launchd daemon installed ({plist_path})"
        if fget("sys", sys).platform.startswith("linux"):
            unit_dir = fget("os", os).path.join(fget("HOME", HOME), ".config", "systemd", "user")
            fget("os", os).makedirs(unit_dir, exist_ok=True)
            unit_path = fget("os", os).path.join(unit_dir, f"{cls._SERVICE_NAME}.service")
            unit = f"""[Unit]
Description=TokenSafe Local AI Proxy
After=network.target

[Service]
ExecStart={python_bin} -u -m tokensafe.proxy {cls.PROXY_PORT}
WorkingDirectory={fget('PROJECT_ROOT', PROJECT_ROOT)}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""
            with open(unit_path, "w", encoding="utf-8") as f:
                f.write(unit)
            for cmd in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", cls._SERVICE_NAME]):
                res = fget("subprocess", subprocess).run(cmd, capture_output=True, text=True)
                if res.returncode != 0:
                    return False, f"systemctl failed: {(res.stderr or '').strip()[:160]}"
            return True, f"systemd user service installed ({unit_path})"
        return False, "no daemon support on this OS — run `tokensafe proxy` manually in a terminal"

    @classmethod
    def _windows_daemon_paths(cls) -> Tuple[str, str]:
        """Launcher pair for the Windows keep-alive: a `.cmd` that runs the proxy
        and a `.vbs` that starts it with no window.

        Task Scheduler cannot redirect a program's output, and a logon task that
        runs a console binary directly flashes a black window at every logon. The
        task therefore starts `wscript`, which hides the `cmd` it spawns, and the
        `cmd` appends to the same proxy.log launchd and systemd write."""
        base = fget("os", os).path.join(fget("HOME", HOME), ".tokensafe", "bin")
        return (fget("os", os).path.join(base, "proxy-daemon.cmd"),
                fget("os", os).path.join(base, "proxy-daemon.vbs"))

    @classmethod
    def _install_windows_daemon(cls, python_bin: str) -> Tuple[bool, str]:
        """Keeps `tokensafe proxy` running through a Task Scheduler logon task.

        Windows has no launchd/systemd equivalent and a detached child dies with
        the terminal (or the logoff) that started it. A per-user `/RL LIMITED`
        task needs no admin prompt; `/Run` executes it immediately so `proxy on`
        can wait for health and wire the agents in the same command."""
        python_bin = python_bin or fget("PYTHON_BIN", PYTHON_BIN)
        cmd_path, vbs_path = cls._windows_daemon_paths()
        log_path = fget("os", os).path.join(fget("HOME", HOME), ".tokensafe", "data", "proxy.log")
        wscript = fget("os", os).path.join(fget("os", os).environ.get("SystemRoot") or r"C:\Windows",
                               "System32", "wscript.exe")
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(cmd_path), exist_ok=True)
            fget("os", os).makedirs(fget("os", os).path.dirname(log_path), exist_ok=True)
            # pythonw has no console at all; the wrapper's hidden window style
            # already covers python.exe, but pythonw also spares the flash when
            # the task is started by hand from Task Scheduler.
            run_bin = python_bin
            candidate = fget("os", os).path.join(fget("os", os).path.dirname(python_bin), "pythonw.exe")
            if fget("os", os).path.exists(candidate):
                run_bin = candidate
            proj_root = fget("PROJECT_ROOT", PROJECT_ROOT)
            with open(cmd_path, "w", encoding="utf-8", newline="") as f:
                f.write(
                    "@echo off\r\n"
                    f'cd /d "{proj_root}"\r\n'
                    f'"{run_bin}" -u -m tokensafe.proxy {cls.PROXY_PORT} >> "{log_path}" 2>&1\r\n'
                )
            with open(vbs_path, "w", encoding="utf-8", newline="") as f:
                f.write(f'CreateObject("WScript.Shell").Run """{cmd_path}""", 0, False\r\n')
        except Exception as e:
            return False, f"could not write the Windows launcher: {e}"
        created = None
        create_err = ""
        try:
            created = fget("subprocess", subprocess).run(
                ["schtasks", "/Create", "/TN", cls._TASK_NAME, "/SC", "ONLOGON",
                 "/RL", "LIMITED", "/F", "/TR", f'"{wscript}" "{vbs_path}"'],
                capture_output=True, text=True, timeout=30,
            )
            create_err = (created.stderr or created.stdout or "").strip()[:200]
        except Exception as e:
            create_err = str(e)[:200]
        if created is not None and created.returncode == 0:
            # ONLOGON fires only at the next logon, so start the task now — a
            # second instance on a live port would only fail to bind.
            if not cls.proxy_health():
                try:
                    fget("subprocess", subprocess).run(["schtasks", "/Run", "/TN", cls._TASK_NAME],
                                   capture_output=True, text=True, timeout=30)
                except Exception:
                    pass
            return True, f"Task Scheduler logon task installed ({vbs_path})"
        # Degraded: at least run it now. It survives this session, not a logoff.
        try:
            fget("subprocess", subprocess).run([wscript, vbs_path], capture_output=True, text=True, timeout=20)
        except Exception:
            pass
        return False, (
            f"schtasks refused the logon task ({create_err or 'no output'}); "
            "the proxy was started now but nothing keeps it alive after a logoff"
        )

    @classmethod
    def _remove_windows_daemon(cls) -> Tuple[bool, str]:
        cmd_path, vbs_path = cls._windows_daemon_paths()
        removed: List[str] = []
        try:
            fget("subprocess", subprocess).run(["schtasks", "/End", "/TN", cls._TASK_NAME],
                           capture_output=True, text=True, timeout=20)
            res = fget("subprocess", subprocess).run(["schtasks", "/Delete", "/TN", cls._TASK_NAME, "/F"],
                                 capture_output=True, text=True, timeout=20)
            if res.returncode == 0:
                removed.append("logon task")
        except Exception:
            pass
        for path in (vbs_path, cmd_path):
            try:
                if fget("os", os).path.exists(path):
                    fget("os", os).remove(path)
                    removed.append(fget("os", os).path.basename(path))
            except Exception:
                pass
        return True, ("removed " + ", ".join(removed)) if removed else "no daemon installed"

    @classmethod
    def remove_proxy_daemon(cls) -> Tuple[bool, str]:
        if fget("sys", sys).platform == "win32":
            return cls._remove_windows_daemon()
        if fget("sys", sys).platform == "darwin":
            plist_path = fget("os", os).path.join(fget("HOME", HOME), "Library", "LaunchAgents", f"{cls._PLIST_LABEL}.plist")
            if not fget("os", os).path.exists(plist_path):
                return True, "no daemon installed"
            fget("subprocess", subprocess).run(["launchctl", "unload", plist_path], capture_output=True)
            fget("os", os).remove(plist_path)
            return True, "launchd daemon removed"
        if fget("sys", sys).platform.startswith("linux"):
            unit_path = fget("os", os).path.join(fget("HOME", HOME), ".config", "systemd", "user", f"{cls._SERVICE_NAME}.service")
            if not fget("os", os).path.exists(unit_path):
                return True, "no daemon installed"
            fget("subprocess", subprocess).run(["systemctl", "--user", "disable", "--now", cls._SERVICE_NAME], capture_output=True)
            fget("os", os).remove(unit_path)
            fget("subprocess", subprocess).run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            return True, "systemd user service removed"
        return True, "no daemon support on this OS"

    @classmethod
    def proxy_on(cls) -> Dict[str, Any]:
        """One command: daemon + wiring. Returns a structured report."""
        report: Dict[str, Any] = {"daemon": None, "wiring": None, "health": False, "manual_steps": []}
        d_ok, d_msg = cls.install_proxy_daemon()
        report["daemon"] = {"ok": d_ok, "message": d_msg}
        # Give the daemon time to import and bind before wiring agents to it.
        report["health"] = cls._wait_proxy_health(15.0)
        if d_ok and not report["health"]:
            report["wiring"] = {"ok": False, "message": "daemon installed but /health did not answer — check ~/.tokensafe/data/proxy.log; agents NOT rewired"}
            return report
        if report["health"]:
            w_ok, w_msg = cls.wire_proxy_config()
            report["wiring"] = {"ok": w_ok, "message": w_msg}
            z_ok, z_msg = cls._wire_zcode_provider()
            report["wiring_zcode"] = {"ok": z_ok, "message": z_msg}
            p_ok, p_msg = cls._wire_zcode_account_plans()
            report["wiring_zcode_plans"] = {"ok": p_ok, "message": p_msg}
            c_ok, c_msg = cls._wire_codex_provider()
            report["wiring_codex"] = {"ok": c_ok, "message": c_msg}
            cu_ok, cu_msg = cls._wire_cursor_provider()
            report["wiring_cursor"] = {"ok": cu_ok, "message": cu_msg}
        else:
            report["wiring"] = {"ok": False, "message": "proxy not reachable; agents NOT rewired"}
        if report["health"]:
            # An explicit `proxy on` reverses a previous `proxy off` opt-out.
            cls.set_proxy_opt_out(False)
        report["manual_steps"] = [
            "Cline/Aider: set OpenAI-compatible base URL to http://127.0.0.1:8765/v1",
        ]
        return report

    @classmethod
    def proxy_off(cls) -> Dict[str, Any]:
        report: Dict[str, Any] = {}
        u_ok, u_msg = cls.unwire_proxy_config()
        report["unwired"] = {"ok": u_ok, "message": u_msg}
        z_ok, z_msg = cls._unwire_zcode_provider()
        report["unwired_zcode"] = {"ok": z_ok, "message": z_msg}
        p_ok, p_msg = cls._unwire_zcode_account_plans()
        report["unwired_zcode_plans"] = {"ok": p_ok, "message": p_msg}
        c_ok, c_msg = cls._unwire_codex_provider()
        report["unwired_codex"] = {"ok": c_ok, "message": c_msg}
        cu_ok, cu_msg = cls._unwire_cursor_provider()
        report["unwired_cursor"] = {"ok": cu_ok, "message": cu_msg}
        r_ok, r_msg = cls.remove_proxy_daemon()
        report["daemon"] = {"ok": r_ok, "message": r_msg}
        # Remember the choice: install/update/repair must not silently re-enable
        # a proxy the user explicitly rolled back.
        cls.set_proxy_opt_out(True)
        return report

    @classmethod
    def proxy_status(cls) -> Dict[str, Any]:
        env_present = None
        settings_path = fget("os", os).path.join(fget("HOME", HOME), ".claude", "settings.json")
        try:
            if fget("os", os).path.exists(settings_path):
                with open(settings_path, "r", encoding="utf-8") as f:
                    env = (fget("json", json).load(f) or {}).get("env") or {}
                    env_present = env.get(cls.PROXY_ENV_KEY)
        except Exception:
            pass
        heartbeat_age = None
        try:
            from tokensafe.paths import resolve_data_dir
            marker = fget("os", os).path.join(resolve_data_dir(), ".proxy_active")
            if fget("os", os).path.exists(marker):
                with open(marker, "r", encoding="utf-8") as f:
                    heartbeat_age = int(fget("time", time).time()) - int(f.read().strip() or 0)
        except Exception:
            pass
        # A live daemon with an old log is the "wired but unused" state: the host
        # was never pointed at it, or points a profile whose key cannot be cloned
        # (custom providers keep theirs encrypted in credentials.json).
        traffic_age = None
        try:
            from tokensafe.paths import resolve_data_dir
            log_path = fget("os", os).path.join(resolve_data_dir(), "proxy.log")
            if fget("os", os).path.exists(log_path):
                traffic_age = int(fget("time", time).time() - fget("os", os).path.getmtime(log_path))
        except Exception:
            pass
        return {
            "health": cls.proxy_health(),
            "opted_out": cls.proxy_opted_out(),
            "claude_code_wired": env_present == cls.PROXY_BASE_URL,
            "claude_code_env_value": env_present,
            "zcode_providers": cls._zcode_wired_providers(),
            "zcode_account_plans": cls._zcode_account_plans_wired(),
            "zcode_direct": cls._zcode_direct_traffic_today(),
            "codex_wired": cls._codex_wired(),
            "cursor_wired": cls._cursor_wired(),
            "cursor_base_url": (cls._read_cursor_state(cls._cursor_state_db()) or {}).get("openAIBaseUrl"),
            "model_routes": cls.list_model_routes(),
            "heartbeat_age_seconds": heartbeat_age,
            "traffic_age_seconds": traffic_age,
            "daemon": fget("sys", sys).platform,
        }

    @classmethod
    def _proxy_daemon_supported(cls) -> bool:
        """Backends that exist: launchd (macOS), systemd (Linux), Task Scheduler
        logon task (Windows)."""
        return (fget("sys", sys).platform == "darwin" or fget("sys", sys).platform == "win32"
                or fget("sys", sys).platform.startswith("linux"))

    @classmethod
    def _ensure_proxy_default(cls, context: str = "install", fresh_bin: Optional[str] = None) -> None:
        """Ultimate default-on proxy assertion for install/update flows: TokenSafe
        is the primary LLM route for every wire-able agent. Daemon is installed and
        agents are wired WITHOUT asking (the old interactive prompt is retired).
        Emergency brake: TOKENSAFE_PROXY_DISABLED=1 leaves everything untouched.
        Fail-open: a proxy problem never breaks install/update itself."""
        try:
            if fget("os", os).environ.get("TOKENSAFE_PROXY_DISABLED", "").strip().lower() in ("1", "true", "yes"):
                print(f"  {DIM}ℹ TokenSafe proxy left off (TOKENSAFE_PROXY_DISABLED is set). Enable anytime: tokensafe proxy on{RESET}")
                return
            if cls.proxy_opted_out():
                print(f"  {DIM}ℹ TokenSafe proxy left off (tokensafe proxy off). Enable anytime: tokensafe proxy on{RESET}")
                return
            if not cls._proxy_daemon_supported():
                # Nothing keeps the proxy up on this OS, so pointing an agent at
                # 127.0.0.1:8765 would only break it: register the routes (a file
                # that is harmless until something listens) and say what to run.
                added, notes = cls.auto_model_routes()
                if added:
                    print(f"  {GREEN}✔{RESET} Proxy model routes: {added} registered for ZCode custom providers")
                for note in notes:
                    print(f"    {DIM}{note}{RESET}")
                print(f"  {DIM}ℹ TokenSafe proxy has no background service on this OS — start it with `tokensafe proxy`{RESET}")
                return
            if fresh_bin:
                # Re-assert via the freshly upgraded binary so the daemon plist
                # points at the new engine path, not this (old) process.
                proc = fget("subprocess", subprocess).run(
                    [fresh_bin, "proxy", "on"],
                    env=cls._npm_subprocess_env(fresh_bin), capture_output=True, text=True, timeout=30,
                )
                # Surface the subreport: swallowed wiring/route WARNs previously
                # made a failed wire look like a success on the update path.
                out = (proc.stdout or "").strip()
                if out:
                    print(out)
                if proc.returncode != 0:
                    err = (proc.stderr or "").strip()[:300]
                    if err:
                        print(f"  {YELLOW}⚠{RESET} proxy on reported a problem: {err}")
            else:
                cls.proxy_on()
            wired_ok = cls.wire_proxy_config()[0]
            zcode_ok = cls._wire_zcode_provider()[0]
            # Codex accepts only the Responses dialect; the block is idempotent
            # and health-guarded, so a missing proxy leaves the file untouched.
            codex_ok, codex_msg = cls._wire_codex_provider()
            cursor_ok, cursor_msg = cls._wire_cursor_provider()
            # Host-defined providers cannot be cloned (their keys are encrypted),
            # so their model ids are registered instead — otherwise that traffic
            # never reaches the proxy and nothing reports it.
            routes_added, route_notes = cls.auto_model_routes()
            if routes_added:
                print(f"  {GREEN}✔{RESET} Proxy model routes: {routes_added} registered for ZCode custom providers")
            for note in route_notes:
                print(f"    {DIM}{note}{RESET}")
            plans_ok, plans_msg = cls._wire_zcode_account_plans()
            if plans_ok:
                print(f"  {GREEN}✔{RESET} {plans_msg}")
            elif plans_msg and fget("os", os).path.isfile(cls.ZCODE_PROVIDER_CONFIG):
                print(f"  {YELLOW}⚠{RESET} ZCode account plans: {plans_msg}")
            if cls._wait_proxy_health(10.0):
                if wired_ok and zcode_ok:
                    print(f"  {GREEN}✔{RESET} TokenSafe proxy daemon active — Claude Code / ZCode routed through the local optimizer.")
                else:
                    print(f"  {YELLOW}⚠{RESET} TokenSafe proxy daemon active, but agent wiring is incomplete — run {BOLD}tokensafe proxy on{RESET} for details.")
                if codex_ok:
                    print(f"  {GREEN}✔{RESET} Codex wired through the proxy ({DIM}wire_api = responses{RESET})")
                elif codex_msg and fget("os", os).path.isdir(fget("os", os).path.join(fget("HOME", HOME), ".codex")):
                    print(f"  {YELLOW}⚠{RESET} Codex not wired: {codex_msg}")
                if cursor_ok and "nothing to wire" not in cursor_msg:
                    print(f"  {GREEN}✔{RESET} {cursor_msg}")
                elif not cursor_ok:
                    print(f"  {YELLOW}⚠{RESET} Cursor: {cursor_msg}")
                print(f"    {DIM}Rollback: tokensafe proxy off{RESET}")
            else:
                print(f"  {YELLOW}⚠{RESET} TokenSafe proxy did not answer — run {BOLD}tokensafe proxy on{RESET} to retry.")
        except Exception:
            pass  # fail-open: a proxy problem never breaks install/update

    @classmethod
    def install_mcp_config(cls, agent_key: str) -> Tuple[bool, str]:
        """Injects TokenSafe MCP config into target agent."""
        info = fget("AGENTS_REGISTRY", AGENTS_REGISTRY).get(agent_key)
        if not info:
            return False, f"Unknown agent: {agent_key}"

        if info["type"] == "plugin":
            # Symlink the plugin under its canonical name only. Antigravity keys
            # plugin enable-state by directory name (plugins.md), so a second
            # legacy-named symlink registers the plugin twice and runs every
            # hook twice per turn. Remove only stale legacy SYMLINKS — a real
            # directory there is user data and must not be touched.
            target = info["target_path"]
            plugin_mcp = cls._antigravity_plugin_mcp_enabled()
            copied = cls._install_plugin_dir(target, include_mcp_config=plugin_mcp)
            legacy = info.get("legacy_path")
            if legacy:
                try:
                    if fget("_is_dir_link", _is_dir_link)(legacy):
                        fget("_remove_dir_link", _remove_dir_link)(legacy)
                    elif fget("os", os).path.isdir(legacy) and cls._legacy_plugin_owned(legacy):
                        cls._remove_path_safely(legacy)
                except Exception:
                    pass
            # One registration only. A plugin named `tokensafe` that also declares
            # an MCP server named `tokensafe` is mounted by Antigravity as
            # `tokensafe_tokensafe` (`mcp_tokensafe_tokensafe_*` tools) — and next
            # to a user-level entry the same server is registered twice. The
            # plugin now ships hooks/skills only; the MCP server lives in the
            # user-level config under the plain name `tokensafe`.
            # TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP=1 restores the old plugin-declared
            # manifest as an escape hatch.
            plugin_ready = cls._rewrite_plugin_manifests(target) if fget("os", os).name == "nt" else True
            plugin_disabled = cls._antigravity_plugin_disabled()
            migrated = False
            fallback_written = False
            preserved_user_mcp = False
            if not plugin_mcp:
                fallback_written = cls._ensure_user_level_tokensafe_mcp()
                if not fallback_written:
                    # The user-level entry was not written (or the user disabled
                    # it in disabledMcpServers): fall back to the plugin-declared
                    # server so MCP is never left unattached.
                    plugin_mcp = True
                    copied = cls._install_plugin_dir(target, include_mcp_config=True) or copied
                    if fget("os", os).name == "nt":
                        plugin_ready = cls._rewrite_plugin_manifests(target)
            if plugin_mcp and fget("os", os).name == "nt":
                # Windows Antigravity reads ~/.gemini/antigravity/mcp_config.json
                # and mounts the plugin-declared server only after a host
                # restart. Every update before 5.10.7 migrated that entry away,
                # so the plugin manifest stayed the only registration and a
                # plugin that did not mount cost every tool. Keep the entry and
                # put it back when an older installer already deleted it;
                # disabledMcpServers is the explicit opt-out.
                fallback_written = cls._ensure_user_level_tokensafe_mcp()
                if plugin_ready and not plugin_disabled:
                    preserved_user_mcp = fallback_written
            elif plugin_mcp and not plugin_disabled and fget("os", os).path.isfile(fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), "mcp_config.json")):
                migrated = cls._remove_user_level_tokensafe_mcp()
            gemini_md = fget("os", os).path.join(info.get("detect_path") or fget("os", os).path.join(fget("HOME", HOME), ".gemini"), "GEMINI.md")
            try:
                # Always reconcile the global Antigravity rule: injection used
                # to be gated on the marker already being present, so an
                # unmarked legacy block survived every upgrade.
                cls._inject_global_rule(gemini_md, fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))
            except OSError:
                pass
            if not plugin_mcp and not fallback_written:
                return False, f"Could not write the user-level MCP entry and no plugin was installed into {target}"
            if fget("os", os).name == "nt" and plugin_mcp and not plugin_ready and not copied and not fallback_written:
                return False, f"Could not install the Antigravity plugin into {target} and no MCP fallback was written"
            msg = f"Installed plugin into {target}"
            if not plugin_mcp:
                msg += "; user-level MCP server 'tokensafe' registered"
            if migrated:
                msg += "; migrated user-level MCP entry to the plugin-declared server"
            elif preserved_user_mcp:
                msg += "; kept user-level MCP entry (fallback alongside the plugin-declared server)"
            if fget("os", os).name == "nt" and (not plugin_ready or plugin_disabled):
                reason = "plugin is disabled in config.json" if (plugin_ready and plugin_disabled) else "the plugin copy could not be rewritten"
                if fallback_written:
                    msg += f"; wrote user-level MCP fallback entry ({reason})"
                else:
                    msg += f"; no user-level MCP fallback was written ({reason})"
            return True, msg

        elif info["type"] == "cursor_env":
            config_file = info["config_path"]
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)

            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"

            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}

            data["mcpServers"]["tokensafe"] = {
                "command": fget("PYTHON_BIN", PYTHON_BIN),
                "args": [cls._mcp_server_path()]
            }
            data["mcpServers"].pop("tokensafe-mcp", None)

            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "extension_path" in info:
                ext_src = fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), "extensions", "cursor-tokensafe")
                if fget("os", os).path.exists(ext_src):
                    cls._symlink_dir(ext_src, info["extension_path"])

            if "rules_path" in info:
                cls._write_cursor_rule(info["rules_path"], fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))
                cursorrules = fget("os", os).path.join(fget("HOME", HOME), ".cursorrules")
                cls._inject_global_rule(cursorrules, fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))

            return True, f"Configured MCP, Extension & Rule for Cursor"

        elif info["type"] == "mcp_json":
            config_file = info["config_path"]
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)

            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"

            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}

            data["mcpServers"]["tokensafe"] = {
                "command": fget("PYTHON_BIN", PYTHON_BIN),
                "args": [cls._mcp_server_path()]
            }
            data["mcpServers"].pop("tokensafe-mcp", None)

            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "rules_path" in info:
                cls._inject_global_rule(info["rules_path"], fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))

            return True, f"Updated MCP configuration at {config_file}"

        elif info["type"] == "codex_toml":
            config_file = info["config_path"]
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)

            content = ""
            if fget("os", os).path.exists(config_file):
                cls._backup_config(config_file)
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        content = f.read()
                except Exception as e:
                    # Writing after a failed read would replace the user's config.
                    return False, f"Could not read {config_file} ({e}); left untouched"

            toml_cmd = fget("json", json).dumps(fget("PYTHON_BIN", PYTHON_BIN))
            toml_srv = fget("json", json).dumps(cls._mcp_server_path())
            server_section = (
                f'[mcp_servers.tokensafe]\n'
                f'command = {toml_cmd}\n'
                f'args = [{toml_srv}]\n'
            )

            content = cls._clean_codex_orphans(content)
            if fget("re", re).search(r'(?m)^\[mcp_servers\.tokensafe\]\s*$', content):
                # Replace the entire section up to the next valid TOML table header or EOF (never stop at array items like ["/path/..."]).
                content = cls._CODEX_SECTION_RE.sub(lambda _: server_section + "\n", content)
            else:
                content = (content.rstrip() + "\n\n" + server_section) if content.strip() else server_section

            cls._atomic_write_text(config_file, content)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "plugin_path" in info:
                cls._install_plugin_dir(info["plugin_path"])

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))

            return True, f"Configured MCP, Plugin, Skill & AGENTS.md in {config_file}"

        elif info["type"] == "claude_md":
            if "config_path" in info:
                config_file = info["config_path"]
                data, err = cls._load_json_with_backup(config_file)
                if err or data is None:
                    return False, err or f"Failed to parse {config_file}"
                if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                    data["mcpServers"] = {}
                data["mcpServers"]["tokensafe"] = {
                    "command": fget("PYTHON_BIN", PYTHON_BIN),
                    "args": [cls._mcp_server_path()]
                }
                data["mcpServers"].pop("tokensafe-mcp", None)
                cls._atomic_write_json(config_file, data)

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            return True, f"Configured MCP, Rule & Skill in {info.get('agents_md_path')}"

        elif info["type"] == "copilot_json":
            config_file = info["config_path"]
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}
            data["mcpServers"]["tokensafe"] = {
                "type": "stdio",
                "command": fget("PYTHON_BIN", PYTHON_BIN),
                "args": [cls._mcp_server_path()],
                "tools": ["*"]
            }
            data["mcpServers"].pop("tokensafe-mcp", None)
            cls._atomic_write_json(config_file, data)
            return True, f"Configured MCP for GitHub Copilot in {config_file}"

        elif info["type"] == "zcode_json":
            config_file = info["config_path"]
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)

            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"

            if "mcp" not in data or not isinstance(data["mcp"], dict):
                data["mcp"] = {}
            if "servers" not in data["mcp"] or not isinstance(data["mcp"]["servers"], dict):
                data["mcp"]["servers"] = {}

            data["mcp"]["servers"]["tokensafe"] = {
                "command": fget("PYTHON_BIN", PYTHON_BIN),
                "args": [cls._mcp_server_path()]
            }
            data["mcp"]["servers"].pop("tokensafe-mcp", None)

            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "plugin_path" in info:
                # mcp_config.json is Antigravity's plugin manifest. ZCode loads
                # it too and would register a second server (tokensafe_tokensafe)
                # next to the user-level entry, which makes MCP flap.
                cls._install_plugin_dir(info["plugin_path"], include_mcp_config=False)
                if fget("os", os).name == "nt":
                    cls._rewrite_plugin_manifests(info["plugin_path"])

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))

            return True, f"Configured MCP, Plugin, Skill & AGENTS.md in {config_file}"

        elif info["type"] == "kimi_plugin":
            mcp_file = info.get("config_path")
            if mcp_file:
                fget("os", os).makedirs(fget("os", os).path.dirname(mcp_file), exist_ok=True)
                data, err = cls._load_json_with_backup(mcp_file)
                if err or data is None:
                    return False, err or f"Failed to parse {mcp_file}"
                if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                    data["mcpServers"] = {}
                data["mcpServers"]["tokensafe"] = {
                    "command": fget("PYTHON_BIN", PYTHON_BIN),
                    "args": [cls._mcp_server_path()]
                }
                data["mcpServers"].pop("tokensafe-mcp", None)
                cls._atomic_write_json(mcp_file, data)

            managed_plugin_path = info.get("managed_plugin_path")
            plugin_ready = False
            if managed_plugin_path:
                copied = cls._install_plugin_dir(managed_plugin_path, include_mcp_config=False)
                if fget("os", os).name == "nt":
                    plugin_ready = cls._rewrite_plugin_manifests(managed_plugin_path)
                else:
                    plugin_ready = bool(copied)

            installed_json = info.get("installed_json_path")
            if installed_json:
                fget("os", os).makedirs(fget("os", os).path.dirname(installed_json), exist_ok=True)
                inst_data, err = cls._load_json_with_backup(installed_json)
                if err or inst_data is None:
                    return False, err or f"Failed to parse {installed_json}"
                if "plugins" not in inst_data or not isinstance(inst_data["plugins"], list):
                    inst_data["plugins"] = []

                import datetime
                iso_now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                plugin_root = managed_plugin_path or fget("PROJECT_ROOT", PROJECT_ROOT)

                entry_found = False
                for p in inst_data["plugins"]:
                    if isinstance(p, dict) and p.get("id") == "tokensafe":
                        p["root"] = plugin_root
                        p["enabled"] = True
                        p["updatedAt"] = iso_now
                        p["originalSource"] = fget("PROJECT_ROOT", PROJECT_ROOT)
                        p["iconUrl"] = "https://tokensafe.dev/ts-logo-signal-256.png"
                        p["logo"] = "https://tokensafe.dev/ts-logo-signal-256.png"
                        entry_found = True
                        break
                if not entry_found:
                    inst_data["plugins"].append({
                        "id": "tokensafe",
                        "root": plugin_root,
                        "enabled": True,
                        "installedAt": iso_now,
                        "updatedAt": iso_now,
                        "originalSource": fget("PROJECT_ROOT", PROJECT_ROOT),
                        "origin": "custom",
                        "iconUrl": "https://tokensafe.dev/ts-logo-signal-256.png",
                        "logo": "https://tokensafe.dev/ts-logo-signal-256.png"
                    })
                cls._atomic_write_json(installed_json, inst_data)

            # One server, one declaration: once the managed plugin itself
            # declares a runnable tokensafe server, drop the user-level copy.
            if plugin_ready:
                cls._remove_user_level_kimi_mcp()

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))

            return True, f"Configured MCP, Plugin, Skill & AGENTS.md for Kimi Code"

        return False, "Unsupported type"

    @classmethod
    def uninstall_mcp_config(cls, agent_key: str) -> Tuple[bool, str]:
        """Removes TokenSafe MCP server, skills, rules, and plugins from the target agent."""
        info = fget("AGENTS_REGISTRY", AGENTS_REGISTRY).get(agent_key)
        if not info:
            return False, f"Unknown agent: {agent_key}"

        if info["type"] == "plugin":
            target = info["target_path"]
            legacy = info.get("legacy_path")
            r1 = cls._remove_path_safely(target)
            r2 = False
            if legacy and fget("os", os).path.islink(legacy):
                r2 = cls._remove_path_safely(legacy)
            r3 = cls._remove_user_level_tokensafe_mcp()
            gemini_md = fget("os", os).path.join(info.get("detect_path") or fget("os", os).path.join(fget("HOME", HOME), ".gemini"), "GEMINI.md")
            r4 = cls._remove_global_rule(gemini_md)
            if r1 or r2 or r3 or r4:
                return True, f"Removed TokenSafe plugin from Antigravity ({target})"
            return True, "TokenSafe plugin not found in Antigravity"

        elif info["type"] == "cursor_env":
            config_file = info["config_path"]
            if fget("os", os).path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)

            cls._remove_skills(info.get("skills_path"))
            cls._remove_path_safely(info.get("extension_path"))
            cls._remove_path_safely(info.get("rules_path"))
            cls._remove_global_rule(fget("os", os).path.join(fget("HOME", HOME), ".cursorrules"))
            return True, "Removed MCP, Extension & Rules for Cursor"

        elif info["type"] == "mcp_json":
            config_file = info["config_path"]
            if fget("os", os).path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "rules_path" in info:
                if info["rules_path"].endswith("Rule_TokenSafe.md"):
                    cls._remove_path_safely(info["rules_path"])
                else:
                    cls._remove_global_rule(info["rules_path"])

            return True, f"Removed MCP & Rules from {config_file}"

        elif info["type"] == "codex_toml":
            config_file = info["config_path"]
            if fget("os", os).path.exists(config_file):
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        content = f.read()
                    if fget("re", re).search(r'(?m)^\[mcp_servers\.tokensafe\]\s*$', content) or cls._CODEX_ORPHAN_LINE_RE.search(content):
                        cls._backup_config(config_file)
                        content = cls._clean_codex_orphans(content)
                        content = cls._CODEX_SECTION_RE.sub("", content)
                        cls._atomic_write_text(config_file, content.strip() + "\n" if content.strip() else "")
                except Exception:
                    pass

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "plugin_path" in info:
                cls._remove_path_safely(info["plugin_path"])

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            return True, f"Removed MCP, Plugin, Skill & AGENTS.md for Codex ({config_file})"

        elif info["type"] == "claude_md":
            if "config_path" in info and fget("os", os).path.exists(info["config_path"]):
                config_file = info["config_path"]
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            return True, f"Removed MCP, Rule & Skill for Claude Code ({info.get('agents_md_path')})"

        elif info["type"] == "copilot_json":
            config_file = info["config_path"]
            if fget("os", os).path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)
            return True, f"Removed MCP for GitHub Copilot in {config_file}"

        elif info["type"] == "zcode_json":
            config_file = info["config_path"]
            if fget("os", os).path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data:
                    mcp = data.get("mcp")
                    if isinstance(mcp, dict) and isinstance(mcp.get("servers"), dict):
                        mutated = False
                        if "tokensafe" in mcp["servers"]:
                            mcp["servers"].pop("tokensafe")
                            mutated = True
                        if "tokensafe-mcp" in mcp["servers"]:
                            mcp["servers"].pop("tokensafe-mcp")
                            mutated = True
                        if mutated:
                            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "plugin_path" in info:
                cls._remove_path_safely(info["plugin_path"])

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            return True, f"Removed MCP, Plugin, Skill & AGENTS.md for Z.ai Code ({config_file})"

        elif info["type"] == "kimi_plugin":
            mcp_file = info.get("config_path")
            if mcp_file and fget("os", os).path.exists(mcp_file):
                data, err = cls._load_json_with_backup(mcp_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(mcp_file, data)

            managed_plugin_path = info.get("managed_plugin_path")
            if managed_plugin_path:
                cls._remove_path_safely(managed_plugin_path)

            installed_json = info.get("installed_json_path")
            if installed_json and fget("os", os).path.exists(installed_json):
                inst_data, err = cls._load_json_with_backup(installed_json)
                if not err and inst_data and isinstance(inst_data.get("plugins"), list):
                    inst_data["plugins"] = [
                        p for p in inst_data["plugins"]
                        if not (isinstance(p, dict) and p.get("id") == "tokensafe")
                    ]
                    cls._atomic_write_json(installed_json, inst_data)

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            return True, "Removed MCP, Plugin, Skill & AGENTS.md for Kimi Code"

    @staticmethod
    def _remove_user_level_tokensafe_mcp() -> bool:
        """Removes the tokensafe MCP entry from Antigravity's user-level
        mcp_config.json files (backup first). Returns True if any entry was
        removed. Entries under disabledMcpServers are left alone: the user
        explicitly disabled the server there."""
        removed = False
        for config_path in (
            fget("os", os).path.join(fget("HOME", HOME), ".gemini", "config", "mcp_config.json"),
            fget("os", os).path.join(fget("HOME", HOME), ".gemini", "antigravity", "mcp_config.json"),
        ):
            if not fget("os", os).path.isfile(config_path):
                continue
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    data = fget("json", json).load(f)
                servers = data.get("mcpServers")
                if isinstance(servers, dict) and "tokensafe" in servers:
                    get_installer()._backup_config(config_path)
                    servers.pop("tokensafe")
                    with open(config_path, "w", encoding="utf-8") as f:
                        fget("json", json).dump(data, f, indent=2)
                    removed = True
            except Exception:
                continue
        return removed

    @staticmethod
    def _antigravity_plugin_mcp_enabled() -> bool:
        """True when the env escape hatch asks for the legacy plugin-declared MCP server.

        Default is off: the plugin ships hooks/skills only and the single
        `tokensafe` server is registered in the user-level config."""
        return str(fget("os", os).environ.get("TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP", "")).strip() == "1"

    @staticmethod
    def _antigravity_plugin_disabled() -> bool:
        """True when ~/.gemini/config/config.json explicitly disables the tokensafe plugin."""
        cfg_path = fget("os", os).path.join(fget("HOME", HOME), ".gemini", "config", "config.json")
        if not fget("os", os).path.isfile(cfg_path):
            return False
        try:
            with open(cfg_path, "r", encoding="utf-8") as handle:
                data = fget("json", json).load(handle)
            plugins = data.get("plugins") if isinstance(data, dict) else None
            entry = plugins.get("tokensafe") if isinstance(plugins, dict) else None
            return isinstance(entry, dict) and entry.get("enabled") is False
        except Exception:
            return False

    @classmethod
    def _ensure_user_level_tokensafe_mcp(cls) -> bool:
        """Writes or refreshes the user-level Antigravity MCP entry.

        Creates the documented ``~/.gemini/antigravity/mcp_config.json`` entry
        even when it is absent: every update before 5.10.7 deleted it, so the
        upgrade itself has to put it back. Existing entries are refreshed in
        place; ``disabledMcpServers`` is the explicit opt-out in each file.
        Returns True when a runnable entry exists afterwards."""
        desired = {"command": fget("PYTHON_BIN", PYTHON_BIN), "args": [cls._mcp_server_path()]}
        paths = (
            fget("os", os).path.join(fget("HOME", HOME), ".gemini", "antigravity", "mcp_config.json"),
            fget("os", os).path.join(fget("HOME", HOME), ".gemini", "config", "mcp_config.json"),
        )
        # Antigravity merges both files: an opt-out in either one disables the
        # server, so writing the other file would silently undo the user's choice.
        for cfg_path in paths:
            if not fget("os", os).path.isfile(cfg_path):
                continue
            try:
                with open(cfg_path, "r", encoding="utf-8") as handle:
                    peek = fget("json", json).load(handle)
            except Exception:
                continue
            if isinstance(peek, dict):
                disabled = peek.get("disabledMcpServers")
                if isinstance(disabled, dict) and "tokensafe" in disabled:
                    return False
        written = False
        for index, cfg_path in enumerate(paths):
            parent = fget("os", os).path.dirname(cfg_path)
            # The antigravity file is the documented registry and is always
            # created; the config/ variant only when that tree already exists.
            if index == 1 and not (fget("os", os).path.isfile(cfg_path) or fget("os", os).path.isdir(parent)):
                continue
            if fget("os", os).path.isfile(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8") as handle:
                        peek = fget("json", json).load(handle)
                except Exception:
                    peek = None
                if isinstance(peek, dict):
                    disabled = peek.get("disabledMcpServers")
                    if isinstance(disabled, dict) and "tokensafe" in disabled:
                        continue
                    peek_servers = peek.get("mcpServers")
                    if isinstance(peek_servers, dict) and peek_servers.get("tokensafe") == desired:
                        written = True
                        continue
            data, err = cls._load_json_with_backup(cfg_path)
            if err or data is None:
                continue
            disabled = data.get("disabledMcpServers")
            if isinstance(disabled, dict) and "tokensafe" in disabled:
                continue
            servers = data.get("mcpServers")
            if not isinstance(servers, dict):
                servers = {}
                data["mcpServers"] = servers
            if servers.get("tokensafe") == desired:
                written = True
                continue
            servers["tokensafe"] = desired
            try:
                fget("os", os).makedirs(parent, exist_ok=True)
                cls._atomic_write_json(cfg_path, data)
                written = True
            except OSError:
                continue
        return written

    @classmethod
    def _rewrite_plugin_manifests(cls, plugin_dir: str) -> bool:
        """Windows: make the plugin-declared MCP server and hooks startable.

        The repo manifests assume a POSIX shell (`sh -c ...`) and a `python3`
        executable; cmd.exe has neither. A symlinked/junctioned plugin points
        back at the repository and is never rewritten (the caller writes a
        user-level MCP fallback entry in that case). Returns True when the MCP
        manifest is runnable after rewriting/refreshing.
        """
        if fget("os", os).name != "nt" or fget("_is_dir_link", _is_dir_link)(plugin_dir):
            return False

        def _rewrite_mcp_servers(manifest_data: Dict[str, Any]) -> Tuple[bool, bool]:
            """Rewrites mcpServers.tokensafe to PYTHON_BIN + _mcp_server_path(). Returns (changed, runnable)."""
            servers = manifest_data.get("mcpServers") if isinstance(manifest_data, dict) else None
            server = servers.get("tokensafe") if isinstance(servers, dict) else None
            if not isinstance(server, dict):
                return False, False
            cmd = str(server.get("command") or "")
            args = server.get("args") if isinstance(server.get("args"), list) else []
            first_arg = str(args[0]) if args else ""
            needs_rewrite = (
                cmd in ("sh", "python3", "python")
                or not first_arg
                or not fget("os", os).path.isabs(first_arg)
                or not fget("os", os).path.isfile(first_arg)
                or (cmd != fget("PYTHON_BIN", PYTHON_BIN) and not fget("os", os).path.isfile(cmd) and fget("shutil", shutil).which(cmd) is None)
            )
            if needs_rewrite:
                server["command"] = fget("PYTHON_BIN", PYTHON_BIN)
                server["args"] = [cls._mcp_server_path()]
                return True, cls._server_runnable(server)
            return False, cls._server_runnable(server)

        rewrote_mcp = False
        kimi_ready = False
        mcp_path = fget("os", os).path.join(plugin_dir, "mcp_config.json")
        try:
            with open(mcp_path, "r", encoding="utf-8") as handle:
                mcp_data = fget("json", json).load(handle)
            changed, runnable = _rewrite_mcp_servers(mcp_data)
            if changed:
                cls._write_file_safely(mcp_path, fget("json", json).dumps(mcp_data, indent=2) + "\n")
            rewrote_mcp = runnable
        except Exception:
            rewrote_mcp = False

        def _resolve_hook_args(parts: List[str]) -> List[str]:
            resolved: List[str] = []
            for idx, part in enumerate(parts):
                if idx == 0 and not fget("os", os).path.isabs(part):
                    cand = fget("os", os).path.join(plugin_dir, part)
                    if fget("os", os).path.exists(cand):
                        resolved.append(fget("os", os).path.abspath(cand))
                        continue
                resolved.append(part)
            return resolved

        def _fix_commands(node):
            if isinstance(node, dict):
                command = node.get("command")
                if isinstance(command, str) and command.strip():
                    try:
                        parts = fget("shlex", shlex).split(command, posix=False)
                        parts = [p.strip('"') for p in parts]
                    except ValueError:
                        parts = command.split()
                    if parts:
                        exe = fget("os", os).path.basename(parts[0]).lower()
                        is_python_tok = exe in ("python3", "python", "python3.exe", "python.exe")
                        is_stale_hook = (
                            len(parts) > 1
                            and "hooks" in parts[1].replace("\\", "/")
                            and parts[0] != fget("PYTHON_BIN", PYTHON_BIN)
                        )
                        if is_python_tok or is_stale_hook:
                            node["command"] = fget("quote_hook_command", quote_hook_command)([fget("PYTHON_BIN", PYTHON_BIN), *_resolve_hook_args(parts[1:])])
                for value in node.values():
                    _fix_commands(value)
            elif isinstance(node, list):
                for value in node:
                    _fix_commands(value)

        for name in ("hooks.json", "kimi.plugin.json"):
            path = fget("os", os).path.join(plugin_dir, name)
            if not fget("os", os).path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    manifest = fget("json", json).load(handle)
                if name == "kimi.plugin.json":
                    _kimi_changed, kimi_ready = _rewrite_mcp_servers(manifest)
                _fix_commands(manifest)
                cls._write_file_safely(path, fget("json", json).dumps(manifest, indent=2) + "\n")
            except Exception:
                continue
        return rewrote_mcp or kimi_ready

    _PLUGIN_PAYLOAD = (
        "hooks", "skills", "bin", "mcp_config.json", "hooks.json",
        "plugin.json", "kimi.plugin.json", "assets/logo.png",
    )

    _PLUGIN_COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", "node_modules", "*.pyc")

    @classmethod
    def _install_plugin_dir(cls, target: str, include_mcp_config: bool = True) -> bool:
        """Copies the payload a host loads; POSIX symlinks only when no host-
        specific manifest exclusion is needed (a symlink exposes the repo root)."""
        if fget("os", os).name != "nt" and include_mcp_config:
            return cls._symlink_dir(fget("PROJECT_ROOT", PROJECT_ROOT), target)
        return cls._copy_plugin_payload(fget("_asset_root", _asset_root)(), target, include_mcp_config=include_mcp_config)

    @classmethod
    def _copy_plugin_payload(cls, asset_root: str, target: str, include_mcp_config: bool = True) -> bool:
        """Copies only the files an agent plugin loads (not the whole repo)."""
        # The host loads this directory at startup and reloads when it changes.
        # Recopying an identical payload on every repair is pure churn (and a
        # window where the manifest is missing); a version marker makes repair
        # idempotent. A git checkout always copies, and the env flag forces it.
        asset_checkout = fget("os", os).path.isdir(fget("os", os).path.join(asset_root, ".git"))
        version_marker = ""
        try:
            from tokensafe.version_checker import CURRENT_VERSION
            version_marker = f".tokensafe-payload-{CURRENT_VERSION}"
        except Exception:
            version_marker = ""
        if (version_marker and not asset_checkout
                and fget("os", os).environ.get("TOKENSAFE_FORCE_PLUGIN_REFRESH") != "1"
                and fget("os", os).path.isdir(target) and not fget("_is_dir_link", _is_dir_link)(target)):
            try:
                existing_names = fget("os", os).listdir(target)
            except OSError:
                existing_names = []
            has_manifest = "mcp_config.json" in existing_names
            has_disabled_marker = any(name.startswith("mcp_config.json.disabled") for name in existing_names)
            if include_mcp_config:
                complete = has_manifest or has_disabled_marker
            else:
                # A copy that must not carry the plugin-declared MCP manifest
                # is only complete when the manifest is really gone.
                complete = not has_manifest and (has_disabled_marker or "kimi.plugin.json" in existing_names)
            if version_marker in existing_names and complete:
                return True
        # A user who renamed the manifest to mcp_config.json.disabled* made a
        # deliberate choice (ZCode loads Antigravity's manifest too and showed
        # a second server). Repair must not resurrect it: skip the manifest and
        # keep the marker; the Antigravity branch then writes the user-level
        # MCP fallback because plugin_ready is False.
        disabled_marker = ""
        marker_bytes = b""
        if fget("os", os).path.isdir(target) and not fget("_is_dir_link", _is_dir_link)(target):
            try:
                for name in fget("os", os).listdir(target):
                    if name.startswith("mcp_config.json.disabled"):
                        disabled_marker = name
                        with open(fget("os", os).path.join(target, name), "rb") as handle:
                            marker_bytes = handle.read()
                        include_mcp_config = False
                        break
            except OSError:
                pass
        if fget("os", os).path.isdir(target) and not fget("_is_dir_link", _is_dir_link)(target):
            fget("shutil", shutil).rmtree(fget("_win_long", _win_long)(target), ignore_errors=True)
        elif fget("os", os).path.lexists(target):
            try:
                fget("_remove_dir_link", _remove_dir_link)(target)
            except OSError:
                return False
        try:
            fget("os", os).makedirs(fget("_win_long", _win_long)(target), exist_ok=True)
        except OSError:
            return False
        engine_src = fget("os", os).path.join(asset_root, "tokensafe")
        if not fget("os", os).path.isdir(engine_src):
            engine_src = fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), "tokensafe")
        entries: List[Tuple[str, str]] = [("tokensafe", engine_src)]
        entries.extend(
            (rel, fget("os", os).path.join(asset_root, rel))
            for rel in cls._PLUGIN_PAYLOAD
            if include_mcp_config or rel != "mcp_config.json"
        )
        copied = False
        bundled_skills = tuple(fget("BUNDLED_SKILLS", BUNDLED_SKILLS))
        legacy_skills = tuple(fget("LEGACY_SKILL_NAMES", LEGACY_SKILL_NAMES))
        for rel, src in entries:
            if not fget("os", os).path.exists(src):
                continue
            dst = fget("os", os).path.join(target, rel)
            try:
                if rel == "skills" and fget("os", os).path.isdir(src):
                    # Copy ONLY the bundled skills. The asset tree can still
                    # carry a renamed skill (token-optimizer) on an upgrade, and
                    # Antigravity never runs _symlink_skill, so nothing else
                    # removes it from the plugin dir.
                    fget("os", os).makedirs(fget("_win_long", _win_long)(dst), exist_ok=True)
                    for skill_name in bundled_skills:
                        skill_src = fget("os", os).path.join(src, skill_name)
                        if not fget("os", os).path.isdir(skill_src):
                            continue
                        fget("shutil", shutil).copytree(
                            fget("_win_long", _win_long)(skill_src),
                            fget("_win_long", _win_long)(fget("os", os).path.join(dst, skill_name)),
                            dirs_exist_ok=True, ignore=cls._PLUGIN_COPY_IGNORE)
                        copied = True
                    for legacy_name in legacy_skills:
                        legacy_dst = fget("os", os).path.join(dst, legacy_name)
                        if not fget("os", os).path.lexists(legacy_dst):
                            continue
                        if fget("os", os).path.isdir(legacy_dst) and not fget("os", os).path.islink(legacy_dst):
                            fget("shutil", shutil).rmtree(fget("_win_long", _win_long)(legacy_dst), ignore_errors=True)
                        else:
                            fget("os", os).unlink(legacy_dst)
                    continue
                if fget("os", os).path.isdir(src):
                    fget("shutil", shutil).copytree(fget("_win_long", _win_long)(src), fget("_win_long", _win_long)(dst), dirs_exist_ok=True,
                                    ignore=cls._PLUGIN_COPY_IGNORE)
                else:
                    parent = fget("os", os).path.dirname(dst)
                    if parent:
                        fget("os", os).makedirs(fget("_win_long", _win_long)(parent), exist_ok=True)
                    fget("shutil", shutil).copy2(fget("_win_long", _win_long)(src), fget("_win_long", _win_long)(dst))
                copied = True
            except OSError:
                continue
        if disabled_marker:
            try:
                with open(fget("os", os).path.join(target, disabled_marker), "wb") as handle:
                    handle.write(marker_bytes)
            except OSError:
                pass
        if version_marker:
            try:
                with open(fget("os", os).path.join(target, version_marker), "w", encoding="utf-8") as handle:
                    handle.write(version_marker + "\n")
            except OSError:
                pass
        return copied and (
            fget("os", os).path.isfile(fget("os", os).path.join(target, "mcp_config.json"))
            or fget("os", os).path.isfile(fget("os", os).path.join(target, "kimi.plugin.json"))
            or bool(disabled_marker)
        )

    @staticmethod
    def _legacy_plugin_owned(path: str) -> bool:
        """True when a legacy directory is an installer-made TokenSafe copy."""
        try:
            with open(fget("os", os).path.join(path, "plugin.json"), "r", encoding="utf-8") as handle:
                data = fget("json", json).load(handle)
            return isinstance(data, dict) and str(data.get("name") or "") == "tokensafe"
        except (OSError, ValueError):
            return False

    @staticmethod
    def _remove_user_level_kimi_mcp() -> bool:
        """Drops the duplicate user-level Kimi entry once the plugin is runnable."""
        path = fget("os", os).path.join(fget("HOME", HOME), ".kimi-code", "mcp.json")
        if not fget("os", os).path.isfile(path):
            return False
        data, err = get_installer()._load_json_with_backup(path)
        if err or not isinstance(data, dict):
            return False
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "tokensafe" in servers:
            servers.pop("tokensafe", None)
            get_installer()._atomic_write_json(path, data)
            return True
        return False

    @classmethod
    def _ensure_tokensafe_ui_global(
        cls,
        npm_bins: Optional[List[str]] = None,
        install_if_missing: bool = True,
    ) -> Dict[str, Any]:
        """Installs or upgrades global `tokensafe-ui` for zero-footprint Vite+React `tokensafe dev`."""
        candidates = npm_bins or ([cls._find_npm()] if cls._find_npm() else [])
        for npm_bin in candidates:
            if not npm_bin:
                continue
            npm_env = cls._npm_subprocess_env(npm_bin)
            try:
                res = fget("subprocess", subprocess).run(
                    [npm_bin, "list", "-g", "--depth=0", "tokensafe-ui"],
                    env=npm_env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                already_installed = "tokensafe-ui@" in (res.stdout or "")
                if not already_installed and not install_if_missing:
                    continue
                up_res = fget("subprocess", subprocess).run(
                    [npm_bin, "install", "-g", "tokensafe-ui@latest"],
                    env=npm_env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if up_res.returncode == 0:
                    return {
                        "ok": True,
                        "action": "upgraded" if already_installed else "installed",
                        "npm": npm_bin,
                    }
            except Exception:
                continue
        return {"ok": False, "action": "skipped"}
