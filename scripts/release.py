#!/usr/bin/env python3
"""
Internal TokenSafe Release Management Utility.
NOT exposed in public CLI or user distribution packages.

Capabilities:
1. bump: Atomically increments version across all config files, source constants, and tests.
2. clean: Recursively purges build artifacts, *.pyc caches, and stale distribution tarballs.
3. build: Performs pre-publish clean, builds sdist & wheel, validates twine check, and tests npm packaging.
4. current: Prints the current canonical project version.
5. verify: Checks every version location carries the canonical version.
6. release: Full pipeline — preflight, bump, tests, build, git tag, GitHub release,
   PyPI (CI OIDC job), npm (the tag workflow owns it, org NPM_TOKEN;
   TOKENSAFE_NPM_PUBLISH=1 for a local publish), MCP Registry (auto DNS re-login),
   public repo sync and rollout verification. Idempotent: re-running resumes past
   completed phases.
"""

import sys
import os
import re
import json
import time
import shutil
import tempfile
import subprocess
from typing import Tuple, List, Optional, Dict

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The pipeline imports the package it is about to release (the context
# continuity gate, the eval harness). Running as `python3 scripts/release.py`
# puts scripts/ on sys.path[0], so without this the import resolves to the
# previously installed release in site-packages instead of this tree.
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Files the bumper owns. Anything else dirty before packaging is a
# concurrent edit and must never be shipped in this release's artifacts.
VERSION_FILES = [
    "package.json", "pyproject.toml", "plugin.json",
    ".codex-plugin/plugin.json", "kimi.plugin.json",
    ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json",
    "tokensafe/version_checker.py", "tokensafe/mcp_server.py",
    "tokensafe/telemetry_sync.py", "server.json",
    "tokensafe/cloud/config.py", "tokensafe/cloud/services.py",
    "tokensafe/cloud/stripe.py", "tests/test_cloud_backend.py",
]


_CACHE_SUFFIXES = (".pyc", ".pyo")


def _is_bytecode_cache(status_line: str) -> bool:
    """A changed/untracked path inside `__pycache__` or a `.pyc`/`.pyo` file.

    Python regenerates these on every import/test run; they are never a source
    edit, so they must not block a release or count as unexpected dirt."""
    line = (status_line or "").rstrip("\n")
    path = line[3:].strip() if len(line) >= 3 else line.strip()
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    path = path.strip('"').replace("\\", "/")
    return "__pycache__" in path.split("/") or path.endswith(_CACHE_SUFFIXES)


def _unexpected_dirty(status_text: str, allowed: List[str]) -> List[str]:
    """Dirty paths the release does not own (build/data outputs excepted)."""
    allowed_set = {os.path.normpath(path) for path in allowed}
    unexpected: List[str] = []
    for line in (status_text or "").splitlines():
        if not line.strip():
            continue
        if _is_bytecode_cache(line):
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        normalized = os.path.normpath(path)
        if line.startswith("??") and (
            normalized.startswith("data")
            or normalized.startswith("dist")
            or normalized.startswith("build")
            or normalized.startswith("tokensafe.egg-info")
        ):
            continue
        if normalized in allowed_set or normalized.startswith("tokensafe.egg-info"):
            continue
        unexpected.append(line)
    return unexpected


def get_current_version() -> str:
    """Reads canonical version from package.json."""
    pkg_path = os.path.join(PROJECT_ROOT, "package.json")
    with open(pkg_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        return data.get("version", "1.0.0")


def parse_semver(v: str) -> Tuple[int, int, int]:
    """Parses semantic version string into (major, minor, patch)."""
    clean = v.lstrip("v").strip()
    parts = clean.split(".")
    major = int(parts[0]) if len(parts) > 0 and parts[0].isdigit() else 0
    minor = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    patch = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    return major, minor, patch


def calculate_next_version(current: str, bump_type: str) -> str:
    """Calculates next semver based on bump type: patch, minor, major, or explicit version."""
    bump_lower = bump_type.lower().strip()
    if re.match(r"^\d+\.\d+\.\d+$", bump_lower):
        return bump_lower

    major, minor, patch = parse_semver(current)
    if bump_lower in ("patch", "p"):
        return f"{major}.{minor}.{patch + 1}"
    elif bump_lower in ("minor", "m"):
        return f"{major}.{minor + 1}.0"
    elif bump_lower in ("major", "maj"):
        return f"{major + 1}.0.0"
    else:
        raise ValueError(f"Unknown bump target: '{bump_type}'. Use 'patch', 'minor', 'major', or explicit 'X.Y.Z'.")


def clean_artifacts() -> int:
    """Recursively removes build artifacts, __pycache__, and temporary files."""
    cleaned_count = 0
    print("🧹 Cleaning build artifacts and caches...")

    # 1. Directories to purge
    dirs_to_remove = ["dist", "build"]
    for d in dirs_to_remove:
        dir_path = os.path.join(PROJECT_ROOT, d)
        if os.path.isdir(dir_path):
            shutil.rmtree(dir_path, ignore_errors=True)
            cleaned_count += 1
            print(f"  ✓ Removed directory: {d}/")

    # 2. Walk project and purge __pycache__, *.egg-info, and *.pyc
    for root, dirs, files in os.walk(PROJECT_ROOT):
        # Skip node_modules and .git
        if "node_modules" in root or ".git" in root:
            continue

        for d in list(dirs):
            if d == "__pycache__" or d.endswith(".egg-info"):
                p = os.path.join(root, d)
                shutil.rmtree(p, ignore_errors=True)
                cleaned_count += 1
                rel = os.path.relpath(p, PROJECT_ROOT)
                print(f"  ✓ Removed cache directory: {rel}/")

        for f in files:
            if f.endswith((".pyc", ".pyo", ".pyd")) or f == ".DS_Store":
                p = os.path.join(root, f)
                try:
                    os.remove(p)
                    cleaned_count += 1
                except OSError:
                    pass

    print(f"✅ Cleanup complete: {cleaned_count} artifacts removed.\n")
    return cleaned_count


def replace_in_file(path: str, pattern: str, replacement: str, optional: bool = False, root_dir: Optional[str] = None) -> bool:
    """Replaces regex pattern in file under `root_dir` (defaults to PROJECT_ROOT), returns True if changed."""
    base_dir = root_dir or PROJECT_ROOT
    full_path = os.path.join(base_dir, path)
    if not os.path.exists(full_path):
        if not optional:
            print(f"  ⚠️ File not found: {path}")
        return False

    with open(full_path, "r", encoding="utf-8") as f:
        content = f.read()

    new_content, count = re.subn(pattern, replacement, content)
    if count == 0:
        if not optional:
            print(f"  ⚠️ Pattern not matched in: {path}")
        return False

    if new_content != content:
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        print(f"  ✓ Updated {path} ({count} match{'es' if count != 1 else ''})")
        return True
    return False


def bump_version(target: str) -> str:
    """Atomically updates version across all registered files."""
    old_version = get_current_version()
    new_version = calculate_next_version(old_version, target)

    print(f"🚀 Bumping TokenSafe version: {old_version} ➜ {new_version}\n")

    # 1. package.json
    replace_in_file(
        "package.json",
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"'
    )

    # 2. pyproject.toml
    replace_in_file(
        "pyproject.toml",
        r'(version\s*=\s*)"[^"]+"',
        rf'\g<1>"{new_version}"'
    )

    # 3. plugin.json
    replace_in_file(
        "plugin.json",
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"'
    )
    replace_in_file(
        ".codex-plugin/plugin.json",
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        optional=True,
    )
    replace_in_file(
        "kimi.plugin.json",
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        optional=True,
    )
    replace_in_file(
        ".claude-plugin/plugin.json",
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        optional=True,
    )
    replace_in_file(
        ".claude-plugin/marketplace.json",
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        optional=True,
    )

    # 4. tokensafe/version_checker.py
    replace_in_file(
        "tokensafe/version_checker.py",
        r'(CURRENT_VERSION\s*=\s*)"[^"]+"',
        rf'\g<1>"{new_version}"'
    )

    # 5. tokensafe/cloud/ package (optional post-split home of the backend version constants)
    replace_in_file(
        "tokensafe/cloud/config.py",
        r'(HARDCODED_VERSION\s*=\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        optional=True,
    )
    replace_in_file(
        "tokensafe/cloud/services.py",
        r'TokenSafe-Backend/[0-9]+\.[0-9]+\.[0-9]+',
        f'TokenSafe-Backend/{new_version}',
        optional=True,
    )
    replace_in_file(
        "tokensafe/cloud/stripe.py",
        r'TokenSafe-Backend/[0-9]+\.[0-9]+\.[0-9]+',
        f'TokenSafe-Backend/{new_version}',
        optional=True,
    )

    # tokensafe/mcp_server.py has no version literal: SERVER_INFO in
    # tokensafe/mcp/_shared.py derives it from CURRENT_VERSION above.

    # 7. tokensafe/telemetry_sync.py
    replace_in_file(
        "tokensafe/telemetry_sync.py",
        r'TokenSafe-Sync/[0-9]+\.[0-9]+\.[0-9]+',
        f'TokenSafe-Sync/{new_version}'
    )

    # 8. tests/test_cloud_backend.py (optional post-split)
    replace_in_file(
        "tests/test_cloud_backend.py",
        re.escape(f'client_version="{old_version}"'),
        f'client_version="{new_version}"',
        optional=True,
    )
    replace_in_file(
        "tests/test_cloud_backend.py",
        re.escape(f'seats_after[0]["client_version"], "{old_version}"'),
        f'seats_after[0]["client_version"], "{new_version}"',
        optional=True,
    )

    # 9. server.json (Official MCP Registry manifest)
    server_json_path = os.path.join(PROJECT_ROOT, "server.json")
    if os.path.exists(server_json_path):
        with open(server_json_path, "r", encoding="utf-8") as f:
            server_data = json.load(f)
        server_data["version"] = new_version
        for pkg in server_data.get("packages", []):
            if isinstance(pkg, dict) and "version" in pkg:
                pkg["version"] = new_version
        with open(server_json_path, "w", encoding="utf-8") as f:
            json.dump(server_data, f, indent=2)
            f.write("\n")
        print("  ✓ Updated server.json (root & package versions)")

    print(f"\n✅ All files successfully bumped to {new_version}!")
    return new_version


def build_packages() -> bool:
    """Cleans artifacts and builds Python distribution & validates npm package."""
    clean_artifacts()

    print("📦 Building Python distribution (sdist + wheel)...")
    res = subprocess.run([sys.executable, "-m", "build"], cwd=PROJECT_ROOT)
    if res.returncode != 0:
        print("❌ Python build failed.")
        return False

    print("\n🔍 Validating Python package with twine...")
    twine_res = subprocess.run([sys.executable, "-m", "twine", "check", "dist/*"], cwd=PROJECT_ROOT)
    if twine_res.returncode != 0:
        print("❌ Twine verification failed.")
        return False

    print("\n📦 Testing npm packaging dry-run...")
    npm_res = subprocess.run(["npm", "pack", "--dry-run"], cwd=PROJECT_ROOT)
    if npm_res.returncode != 0:
        print("❌ npm pack dry-run failed.")
        return False

    print("\n✅ Build and packaging verification complete! Ready for release.")
    return True


def verify_package_completeness(root: Optional[str] = None) -> Tuple[bool, List[str]]:
    """Every .py file under tokensafe/ must actually ship in the wheel/sdist.

    `[tool.setuptools.packages.find] include = ["tokensafe*"]` only picks up
    directories with `__init__.py`, and a subpackage directory that loses its
    `__init__.py` (or is new and not yet committed) is silently dropped from
    the build: 5.16.x shipped without `tokensafe.format_parsers.compiler_errors`
    and every user hit `No module named 'tokensafe.format_parsers.compiler_errors'`
    at runtime while the dev tree looked fine. This check fails the release
    instead of the user's machine.
    """
    root = root or PROJECT_ROOT
    pkg_root = os.path.join(root, "tokensafe")
    problems: List[str] = []
    if not os.path.isdir(pkg_root):
        return False, ["tokensafe/ package directory missing"]
    for dirpath, dirnames, filenames in os.walk(pkg_root):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", "_bundle")]
        py_files = [f for f in filenames if f.endswith(".py")]
        if not py_files:
            continue
        rel = os.path.relpath(dirpath, root)
        if rel != "tokensafe" and "__init__.py" not in filenames:
            problems.append(f"{rel}: {len(py_files)} module(s) without __init__.py — setuptools will drop the whole directory")
            continue
        for name in py_files:
            if name == "__init__.py":
                continue
            mod_path = os.path.join(dirpath, name)
            if not os.access(mod_path, os.R_OK):
                problems.append(f"{rel}/{name}: not readable, cannot be packaged")
    return (len(problems) == 0), problems


def verify_version_consistency(expected: Optional[str] = None) -> Tuple[bool, List[str]]:
    """Checks that every file the bumper touches actually carries `expected`
    (defaults to package.json version). Returns (ok, problems).

    Server-side files (tokensafe/cloud/*, cloud tests) are OPTIONAL: they live in
    the private tokensafe-cloud repository, and this orchestrator runs from
    the public client checkout. Missing optional files are skipped
    silently; a missing required file is drift."""
    version = expected or get_current_version()
    problems: List[str] = []
    optional_files = {
        ".codex-plugin/plugin.json",
        "kimi.plugin.json",
        ".claude-plugin/plugin.json",
        ".claude-plugin/marketplace.json",
        "tokensafe/cloud/config.py",
        "tokensafe/cloud/services.py",
        "tokensafe/cloud/stripe.py",
        "tests/test_cloud_backend.py",
    }

    def check(path: str, snippet: str, label: str):
        try:
            with open(os.path.join(PROJECT_ROOT, path), "r", encoding="utf-8") as f:
                content = f.read()
            if snippet not in content:
                problems.append(f"{path}: expected '{snippet}' ({label})")
        except FileNotFoundError:
            if path not in optional_files:
                problems.append(f"{path}: file missing ({label})")

    check("package.json", f'"version": "{version}"', "npm version")
    check("pyproject.toml", f'version = "{version}"', "python version")
    check("plugin.json", f'"version": "{version}"', "plugin version")
    check(".codex-plugin/plugin.json", f'"version": "{version}"', "codex plugin version")
    check("kimi.plugin.json", f'"version": "{version}"', "kimi plugin version")
    check(".claude-plugin/plugin.json", f'"version": "{version}"', "claude plugin version")
    check(".claude-plugin/marketplace.json", f'"version": "{version}"', "claude marketplace version")
    check("tokensafe/version_checker.py", f'CURRENT_VERSION = "{version}"', "client version")
    check("tokensafe/cloud/config.py", f'HARDCODED_VERSION = "{version}"', "backend version")
    check("tokensafe/cloud/services.py", "HARDCODED_VERSION", "services UA constant")
    check("tokensafe/cloud/stripe.py", "HARDCODED_VERSION", "stripe UA constant")
    check("tokensafe/mcp/_shared.py", 'getattr(tokensafe, "__version__"', "mcp server version")
    # A version literal in the MCP handshake files is drift waiting to happen:
    # the literal in _shared.py stayed at 5.16.10 for two releases while the
    # facade in mcp_server.py was bumped and the check only watched the facade.
    for mcp_file in ("tokensafe/mcp/_shared.py", "tokensafe/mcp_server.py"):
        try:
            with open(os.path.join(PROJECT_ROOT, mcp_file), "r", encoding="utf-8") as f:
                mcp_src = f.read()
        except FileNotFoundError:
            continue
        if re.search(r'"version"\s*:\s*"\d+\.\d+\.\d+"', mcp_src):
            problems.append(
                f"{mcp_file}: hardcoded server version literal ('version': 'X.Y.Z'); "
                "derive it from tokensafe.__version__ instead"
            )
    check("tokensafe/telemetry_sync.py", f"TokenSafe-Sync/{version}", "sync UA")
    check("tests/test_cloud_backend.py", "LATEST_VERSION", "tests client_version constant")

    try:
        with open(os.path.join(PROJECT_ROOT, "server.json"), "r", encoding="utf-8") as f:
            server = json.load(f)
        if server.get("version") != version:
            problems.append(f"server.json: root version {server.get('version')} != {version}")
        for pkg in server.get("packages", []):
            if pkg.get("version") != version:
                problems.append(f"server.json: package {pkg.get('registryType')} version {pkg.get('version')} != {version}")
    except FileNotFoundError:
        problems.append("server.json: file missing")

    return (len(problems) == 0), problems


def generate_release_notes(new_version: str) -> str:
    """Drafts release notes from conventional commits since the previous release tag."""
    current_tag = f"v{new_version}"
    tags_res = subprocess.run(
        ["git", "tag", "--sort=-v:refname"],
        capture_output=True, text=True, cwd=PROJECT_ROOT, timeout=10
    )
    prev_tags = [t.strip() for t in tags_res.stdout.splitlines() if t.strip() and t.strip() != current_tag]
    last_tag = prev_tags[0] if prev_tags else ""
    if not last_tag:
        last_tag = subprocess.run(
            ["git", "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, timeout=10
        ).stdout.strip().split("\n")[0]
    res = subprocess.run(
        ["git", "log", f"{last_tag}..HEAD", "--pretty=%s"],
        capture_output=True, text=True, cwd=PROJECT_ROOT, timeout=10
    )
    subjects = [
        s.strip() for s in res.stdout.split("\n")
        if s.strip() and not s.strip().startswith("chore(release): bump version")
    ]
    buckets: Dict[str, List[str]] = {}
    for s in reversed(subjects):  # chronological
        parts = s.split(":", 1)
        kind = parts[0].split("(")[0].strip() if len(parts) == 2 else "chore"
        buckets.setdefault(kind, []).append(s)
    labels = {"feat": "Features", "fix": "Fixes", "docs": "Docs",
              "perf": "Performance", "refactor": "Refactoring", "ci": "CI"}
    lines = [f"### Changes in v{new_version}", ""]
    for kind in ("feat", "fix", "perf", "refactor", "docs", "ci"):
        if kind in buckets:
            lines.append(f"**{labels.get(kind, kind)}**")
            lines.extend(f"- {s}" for s in buckets[kind])
            lines.append("")
    other = [s for k, items in buckets.items() if k not in ("feat", "fix", "perf", "refactor", "docs", "ci") for s in items]
    if other:
        lines.append("**Other**")
        lines.extend(f"- {s}" for s in other)
    lines.append("")
    lines.append("_Full methodology for any metrics referenced: [METRICS.md](https://github.com/tokensafe-dev/tokensafe/blob/main/METRICS.md)._")
    return "\n".join(lines)


def _sh(args: List[str], timeout: int = 120, cwd: Optional[str] = None) -> Tuple[int, str]:
    # A hung network call (`npm view` against a slow registry) must read as a
    # failed probe the pipeline can retry, not crash the whole release run.
    try:
        res = subprocess.run(args, cwd=cwd or PROJECT_ROOT, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        return 124, f"{partial}\n[timeout after {timeout}s: {' '.join(args)}]"
    except OSError as exc:
        return 127, f"[failed to run {args[0]}: {exc}]"
    return res.returncode, (res.stdout or "") + (res.stderr or "")


def resolve_npm_token() -> str:
    """Resolves npm granular/publish token from env or untracked .env files (no hardcoded fallbacks)."""
    for key in ("NODE_AUTH_TOKEN", "NPM_TOKEN"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    for fname in (".env", ".env.local", ".env.release"):
        env_path = os.path.join(PROJECT_ROOT, fname)
        if not os.path.exists(env_path):
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() in ("NODE_AUTH_TOKEN", "NPM_TOKEN"):
                        cleaned = v.strip().strip("'\"")
                        if cleaned:
                            return cleaned
        except OSError:
            pass
    return ""


def npm_publish_with_auth(otp: Optional[str] = None) -> Tuple[int, str, str]:
    """Publishes to npm using explicit OTP, ephemeral token userconfig, or local npmrc.
    Returns (returncode, output, auth_mode)."""
    if otp:
        code, out = _sh(["npm", "publish", "--otp", otp], timeout=180)
        return code, out, "otp"

    token = resolve_npm_token()
    if token:
        fd, tmp_npmrc = tempfile.mkstemp(prefix=".tokensafe_npmrc_", text=True)
        try:
            os.chmod(tmp_npmrc, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"//registry.npmjs.org/:_authToken={token}\n")
            code, out = _sh(["npm", "publish", "--userconfig", tmp_npmrc], timeout=180)
            return code, out, "token"
        finally:
            try:
                os.unlink(tmp_npmrc)
            except OSError:
                pass

    code, out = _sh(["npm", "publish"], timeout=180)
    return code, out, "local"


def resolve_api_repo() -> Optional[str]:
    """Locates the sibling tokensafe-api checkout for automatic post-release sync."""
    candidates = [
        os.environ.get("TOKENSAFE_API_DIR", "").strip(),
        os.path.join(os.path.dirname(PROJECT_ROOT), "tokensafe-api"),
    ]
    for path in candidates:
        if path and os.path.isdir(os.path.join(path, ".git")) and os.path.exists(os.path.join(path, "pkg", "config", "config.go")):
            return os.path.abspath(path)
    return None


def update_api_repo_version(api_root: str, next_v: str) -> None:
    """Updates HardcodedVersion in tokensafe-api/pkg/config/config.go to `next_v`."""
    replace_in_file(
        "pkg/config/config.go",
        r'(HardcodedVersion\s*=\s*)"[^"]+"',
        rf'\g<1>"{next_v}"',
        root_dir=api_root,
    )


def update_cloud_repo_version(cloud_root: str, next_v: str) -> None:
    """Legacy helper: updates all version pins & manifests inside tokensafe-cloud to `next_v`."""
    replace_in_file(
        "src/cloud/config.py",
        r'(HARDCODED_VERSION\s*=\s*)"[^"]+"',
        rf'\g<1>"{next_v}"',
        root_dir=cloud_root,
        optional=True,
    )
    _client_upper = int(next_v.split(".")[0]) + 1
    replace_in_file(
        "Dockerfile.cloud",
        r'tokensafe>=[0-9]+\.[0-9]+\.[0-9]+,<\d+',
        f"tokensafe>={next_v},<{_client_upper}",
        root_dir=cloud_root,
        optional=True,
    )
    replace_in_file(
        ".github/workflows/test.yml",
        r'tokensafe>=[0-9]+\.[0-9]+\.[0-9]+,<\d+',
        f"tokensafe>={next_v},<{_client_upper}",
        root_dir=cloud_root,
        optional=True,
    )
    replace_in_file("package.json", r'("version"\s*:\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file("plugin.json", r'("version"\s*:\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file(".codex-plugin/plugin.json", r'("version"\s*:\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file("kimi.plugin.json", r'("version"\s*:\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file("pyproject.toml", r'(version\s*=\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file("src/version_checker.py", r'(CURRENT_VERSION\s*=\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file("src/mcp_server.py", r'("name"\s*:\s*"tokensafe-mcp",\s*"version"\s*:\s*)"[^"]+"', rf'\g<1>"{next_v}"', root_dir=cloud_root, optional=True)
    replace_in_file("src/telemetry_sync.py", r'TokenSafe-Sync/[0-9]+\.[0-9]+\.[0-9]+', f'TokenSafe-Sync/{next_v}', root_dir=cloud_root, optional=True)

    server_json_path = os.path.join(cloud_root, "server.json")
    if os.path.exists(server_json_path):
        with open(server_json_path, "r", encoding="utf-8") as f:
            server_data = json.load(f)
        changed = server_data.get("version") != next_v
        server_data["version"] = next_v
        for pkg in server_data.get("packages", []):
            if isinstance(pkg, dict) and "version" in pkg:
                if pkg["version"] != next_v:
                    changed = True
                pkg["version"] = next_v
        if changed:
            with open(server_json_path, "w", encoding="utf-8") as f:
                json.dump(server_data, f, indent=2)
                f.write("\n")


def sync_and_push_api_repo(api_root: str, next_v: str) -> Tuple[bool, str, Optional[str]]:
    """Aligns tokensafe-api to `next_v`, runs Go tests, commits, and pushes."""
    update_api_repo_version(api_root, next_v)
    code, status_out = _sh(["git", "status", "--porcelain"], cwd=api_root)
    dirty = [line for line in status_out.splitlines() if line.strip()]
    if not dirty:
        sha = _sh(["git", "rev-parse", "HEAD"], cwd=api_root)[1].strip()
        return True, "already synced", sha

    # Verify tests pass with new version constant
    t_code, t_out = _sh(["go", "test", "./..."], timeout=120, cwd=api_root)
    if t_code != 0:
        print(t_out[-1500:])
        return False, "tokensafe-api tests failed", None

    _sh(["git", "add", "pkg/config/config.go"], cwd=api_root)
    c_code, c_out = _sh(["git", "commit", "-m", f"chore(release): bump API backend version to v{next_v}"], cwd=api_root)
    if c_code != 0:
        return False, f"commit failed: {c_out[-300:]}", None
    p_code, p_out = _sh(["git", "push", "origin", "main"], cwd=api_root)
    if p_code != 0:
        return False, f"push failed: {p_out[-300:]}", None

    sha = _sh(["git", "rev-parse", "HEAD"], cwd=api_root)[1].strip()
    return True, "pushed", sha


def pypi_version_published(version: str) -> bool:
    try:
        res = subprocess.run(
            [sys.executable, "-c",
             f"import urllib.request;urllib.request.urlopen('https://pypi.org/pypi/tokensafe/{version}/json', timeout=10)"],
            capture_output=True, timeout=20)
        return res.returncode == 0
    except Exception:
        return False


def wait_for_pypi(version: str, attempts: int = 12, delay: int = 15) -> bool:
    """Waits for the tag CI job to publish `version` via Trusted Publishing."""
    for _ in range(attempts):
        if pypi_version_published(version):
            return True
        time.sleep(delay)
    return False


def npm_version_published(version: str) -> bool:
    code, out = _sh(["npm", "view", f"tokensafe@{version}", "version"], timeout=30)
    return code == 0 and version in out


def release_workflow_status(tag: str) -> Tuple[str, str, str]:
    """(status, conclusion, url) of the tag-triggered Release workflow run.

    npm belongs to that workflow (org NPM_TOKEN), so the script's job in Phase 6
    is to observe it, not to publish alongside it."""
    code, out = _sh(["gh", "run", "list", "--workflow", "release.yml", "--limit", "10",
                     "--json", "status,conclusion,headBranch,url"], timeout=30)
    if code != 0:
        return "", "", ""
    try:
        runs = json.loads(out)
    except Exception:
        return "", "", ""
    for run in runs if isinstance(runs, list) else []:
        if str(run.get("headBranch") or "") == tag:
            return (str(run.get("status") or ""), str(run.get("conclusion") or ""),
                    str(run.get("url") or ""))
    return "", "", ""


def wait_for_npm(version: str, attempts: int = 24, delay: int = 10) -> bool:
    """Waits for the npm registry to serve `version` (bounded ~4 min). The MCP
    Registry refuses packages npm does not list yet, so a CDN lag right after
    publish used to break Phase 7 and force a manual resume."""
    for _ in range(attempts):
        if npm_version_published(version):
            return True
        time.sleep(delay)
    return False


def registry_version_published(version: str) -> bool:
    try:
        import urllib.request
        url = f"https://registry.modelcontextprotocol.io/v0.1/servers/dev.tokensafe%2Ftokensafe/versions/{version}"
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.load(r)
        meta = data.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {})
        return meta.get("status") == "active"
    except Exception:
        return False


def windows_installer_published(version: str) -> bool:
    code, out = _sh(["gh", "release", "view", f"v{version}", "--json", "assets"], timeout=30)
    if code != 0:
        return False
    try:
        assets = json.loads(out).get("assets", [])
    except Exception:
        return False
    return any(a.get("name") == f"TokenSafe-Setup-{version}.exe" for a in assets)


def sync_site_server_card(version: str) -> Tuple[bool, str]:
    """Syncs tokensafe-site's MCP server-card.json & agent/openapi.json version
    and commits/pushes only those two files (leaving unrelated WIP untouched)."""
    site_root = os.path.join(os.path.dirname(PROJECT_ROOT), "tokensafe-site")
    if not os.path.isdir(site_root):
        return False, "tokensafe-site checkout not found"
    targets = [
        ("public/.well-known/mcp/server-card.json", ("version",)),
        ("agent/openapi.json", ("info", "version")),
    ]
    updated = []
    for rel, keys in targets:
        fp = os.path.join(site_root, rel)
        if not os.path.isfile(fp):
            continue
        with open(fp, "r", encoding="utf-8") as fh:
            text = fh.read()
        data = json.loads(text)
        old = data[keys[0]] if len(keys) == 1 else data[keys[0]][keys[1]]
        if old == version:
            continue
        needle = f'"version": "{old}"'
        if text.count(needle) != 1:
            return False, f"ambiguous version match in {rel}"
        text = text.replace(needle, f'"version": "{version}"', 1)
        with open(fp, "w", encoding="utf-8") as fh:
            fh.write(text)
        updated.append(rel)
    if not updated:
        return True, f"already at {version}"
    code, out = _sh(["git", "-C", site_root, "add", *updated], timeout=30)
    if code != 0:
        return False, f"git add failed: {out.strip()[:120]}"
    code, out = _sh(
        ["git", "-C", site_root, "commit", "-m",
         f"chore(release): sync MCP server card and openapi snapshot to {version}"],
        timeout=30,
    )
    if code != 0:
        return False, f"git commit failed: {out.strip()[:120]}"
    code, out = _sh(["git", "-C", site_root, "push", "origin", "main"], timeout=60)
    if code != 0:
        return False, f"git push failed: {out.strip()[:120]}"
    return True, f"synced {', '.join(updated)} to {version} and pushed"


def site_server_card_version() -> str:
    path = os.path.join(
        os.path.dirname(PROJECT_ROOT), "tokensafe-site", "public",
        ".well-known", "mcp", "server-card.json",
    )
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return str(json.load(handle).get("version") or "")
    except Exception:
        return ""


def mcp_registry_login() -> Tuple[bool, str]:
    """Re-authenticates with the MCP Registry via the DNS method.
    The Ed25519 private key never leaves this process unprinted."""
    key_path = os.path.expanduser("~/.ssh/mcp_tokensafe.pem")
    if not os.path.exists(key_path):
        return False, f"private key not found at {key_path}"
    try:
        code = (
            "from cryptography.hazmat.primitives.serialization import load_pem_private_key;"
            "import sys;"
            "k = load_pem_private_key(open(sys.argv[1],'rb').read(), password=None);"
            "sys.stdout.write(k.private_bytes_raw().hex())"
        )
        res = subprocess.run([sys.executable, "-c", code, key_path],
                             capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            return False, "failed to read private key (cryptography package?)"
        priv = res.stdout.strip()
        code, out = _sh([os.path.expanduser("~/.local/bin/mcp-publisher"),
                         "login", "dns", "--domain", "tokensafe.dev",
                         "--private-key", priv], timeout=60)
        if code != 0:
            return False, out.strip()[:200]
        return True, "logged in"
    finally:
        priv = None


def check_api_critic_key() -> Optional[bool]:
    """Presence check for the review critic's provider key (None = no admin key).

    Reads /api/admin/overview with X-Admin-Key and returns whether the
    deepseek_api_key ops entry reports configured=true. It never returns the key
    and never blocks a release: a missing key only degrades the critic to
    'unavailable'.
    """
    key = (os.environ.get("TOKENSAFE_ADMIN_KEY") or os.environ.get("ADMIN_SECRET_KEY") or "").strip()
    if not key:
        return None
    import urllib.request
    req = urllib.request.Request(
        "https://api.tokensafe.dev/api/admin/overview",
        headers={"X-Admin-Key": key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return False
    entries = ((data.get("ops") or {}).get("entries") or [])
    for entry in entries:
        if isinstance(entry, dict) and entry.get("key") == "deepseek_api_key":
            return bool(entry.get("configured"))
    return False


def wait_for_prod_version(version: str, attempts: int = 12, delay: int = 15) -> bool:
    """Polls the production /health until it reports the released version."""
    for _ in range(attempts):
        try:
            import urllib.request
            with urllib.request.urlopen("https://api.tokensafe.dev/health", timeout=10) as r:
                data = json.load(r)
            if data.get("version") == version:
                return True
        except Exception:
            pass
        time.sleep(delay)
    return False


def run_context_continuity_gate() -> bool:
    """Offline release gate: active request, recall checklist, full digest."""
    print('── Phase 1a: context continuity gate')
    from tokensafe.context_gate import run_context_continuity_gate as run_gate

    report = run_gate()
    for check in report.get('checks') or []:
        print(f"  {'✔' if check.get('ok') else '✘'} {check.get('name')}")
    if not report.get('ok'):
        print('❌ Context continuity gate failed. Aborting.')
        return False
    print('  ✔ context continuity gate ran\n')
    return True


def run_eval_gate() -> bool:
    """The measured eval as a release step; False stops the release.

    The harness owns the rule (`eval_harness.gate_verdict`): a measurement that
    cannot be trusted blocks, anything else is printed for the person running
    the release. A report without a verdict did not come from the harness, so
    it blocks too: an empty parse used to read as a pass.
    """
    print('── Phase 1a: measured eval gate')
    if not os.environ.get('DEEPSEEK_API_KEY', '').strip():
        print('  ⚠ eval gate skipped (no DEEPSEEK_API_KEY)')
        return True
    gate_cmd = [
        sys.executable, '-m', 'tokensafe.cli', 'eval',
        '--tasks', 'docs/eval-tasks.example.json',
        '--repo', PROJECT_ROOT, '--arms', 'plain,default',
        '--runs', '2', '--budget', '0.10', '--json',
    ]
    code, out = _sh(gate_cmd, timeout=900)
    # stdout is the report, stderr the verdict lines; parse the first JSON
    # document and let the rest be.
    try:
        gate_report, _ = json.JSONDecoder().raw_decode(out[out.index('{'):])
    except Exception:
        gate_report = {}
    verdict = gate_report.get('verdict')
    if not isinstance(verdict, dict):
        print(out[-1500:])
        print('❌ Eval gate produced no verdict. Aborting.')
        return False
    for line in verdict.get('blocking') or []:
        print(f'  ✘ {line}')
    for line in verdict.get('warnings') or []:
        print(f'  ⚠ {line}')
    if code != 0 or verdict.get('blocking'):
        print('❌ Eval gate failed. Aborting.')
        return False
    print('  ✔ eval gate ran\n')
    return True


def run_suite(timeout: int = 1800) -> Tuple[int, str]:
    """The serial suite in a child process, loaded exactly as unittest
    discovers it. Serial on purpose: it is the only local gate for state that
    leaks between modules in one process, which CI would report only after
    PyPI has published."""
    return _sh([sys.executable, "-m", "unittest", "discover", "tests"], timeout=timeout)


def revert_bump(previous: str) -> None:
    """Writes ``previous`` back into the version-owned files: the exact inverse
    of bump_version(), so an edit someone else made in those files survives."""
    import contextlib
    import io

    with contextlib.redirect_stdout(io.StringIO()):
        bump_version(previous)


def bump_and_test(current: str, target: str, suite_timeout: int = 1800) -> bool:
    """Phase 1: bump, then one serial run on the tree that will be tagged.

    The suite used to run twice, before and after the bump, which added 6-18
    min per release to re-test code whose only change was the version literal.
    A red run leaves no bump behind. False stops the release.
    """
    bumped = current != target
    if bumped:
        bump_version(target)
    else:
        print(f"  ℹ version already {target} — skipping bump (resume run)")
    code, out = run_suite(suite_timeout)
    if code == 0:
        return True
    print(out[-1500:])
    if bumped:
        revert_bump(current)
        print("❌ Test suite failed on the bumped tree. Bump reverted. Aborting.")
    else:
        print("❌ Test suite failed. Aborting.")
    return False


def run_release(target: str, otp: Optional[str] = None, no_bump: bool = False, skip_cloud: bool = False):
    """Full release pipeline. Every phase is idempotent: re-running after a
    failure or an interactive gate (npm OTP) resumes where it stopped."""
    import glob as _glob

    v = get_current_version()
    # Resume semantics: if the current version is already tagged AND published
    # somewhere, this run finishes THAT version instead of bumping again —
    # 'release minor' after an npm-OTP pause must not silently create 1.(n+1).0.
    tag_sha = _sh(["git", "rev-parse", f"v{v}"])[1].strip() if _sh(["git", "rev-parse", f"v{v}"])[0] == 0 else ""
    head_sha = _sh(["git", "rev-parse", "HEAD"])[1].strip()
    tag_at_head = bool(tag_sha and tag_sha == head_sha)
    tag_exists = bool(tag_sha)
    gh_release_exists = _sh(["gh", "release", "view", f"v{v}"])[0] == 0
    fully_shipped = (
        tag_exists and gh_release_exists
        and pypi_version_published(v) and npm_version_published(v)
        and registry_version_published(v)
    )
    if no_bump:
        next_v = v
        print(f"🚀 Release pipeline: FINISH-ONLY v{next_v} (--no-bump: complete pending channels, no version bump)\n")
    elif tag_at_head and not fully_shipped:
        # In-flight release (e.g. paused on npm 2FA at this commit): finish THIS version.
        next_v = v
        print(f"🚀 Release pipeline: RESUME v{next_v} (tagged at HEAD, channels incomplete — completing)\n")
    elif fully_shipped or (tag_exists and not tag_at_head):
        next_v = calculate_next_version(v, target)
        if not fully_shipped and tag_exists and not tag_at_head:
            print(f"ℹ  Current commit is ahead of tag v{v} — advancing to NEW release v{next_v}.\n")
        else:
            print(f"⚠  v{v} is already fully shipped everywhere — a NEW release v{next_v} will be created.")
            print(f"   If you only wanted to finish pending channels, abort NOW and use --no-bump. Continuing in 5s...")
            time.sleep(5)
            print(f"🚀 Release pipeline: {v} ➜ {next_v}\n")
    else:
        next_v = calculate_next_version(v, target)
        print(f"🚀 Release pipeline: {v} ➜ {next_v}\n")
    tag = f"v{next_v}"
    pending: List[str] = []

    # Phase 0: preflight -------------------------------------------------
    print("── Phase 0: preflight")
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                            cwd=PROJECT_ROOT, capture_output=True, text=True).stdout.strip()
    if branch != "main":
        print("❌ Must be on main. Aborting.")
        sys.exit(1)
    status = subprocess.run(["git", "status", "--porcelain"],
                            cwd=PROJECT_ROOT, capture_output=True, text=True).stdout.strip()
    # data/ runtime artifacts don't block
    blocking = [l for l in status.split("\n") if l.strip() and not l.startswith("?? data/") and not _is_bytecode_cache(l)]
    if blocking:
        print("❌ Working tree has uncommitted changes (commit first):")
        for l in blocking[:10]:
            print(f"   {l}")
        sys.exit(1)
    ok, problems = verify_version_consistency(v)
    if not ok:
        print("❌ Current version files are inconsistent (run 'bump' or fix):")
        for p in problems:
            print(f"   {p}")
        sys.exit(1)

    pkg_ok, pkg_problems = verify_package_completeness()
    if not pkg_ok:
        print("❌ Package tree has modules that would be dropped from the build:")
        for p in pkg_problems[:10]:
            print(f"   {p}")
        sys.exit(1)

    api_root = None if skip_cloud else resolve_api_repo()
    if api_root:
        a_branch = _sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=api_root)[1].strip()
        if a_branch != "main":
            print(f"❌ Sibling tokensafe-api must be on main (currently {a_branch}). Pass --skip-cloud to bypass.")
            sys.exit(1)
        a_status = _sh(["git", "status", "--porcelain"], cwd=api_root)[1].strip()
        a_blocking = [l for l in a_status.splitlines() if l.strip() and not _is_bytecode_cache(l)]
        if a_blocking:
            print("❌ Sibling tokensafe-api has uncommitted changes (commit/stash or pass --skip-cloud):")
            for l in a_blocking[:10]:
                print(f"   {l}")
            sys.exit(1)
    print(f"  ✔ main, clean tree, v{v} consistent" + (" (API backend sync enabled)\n" if api_root else "\n"))

    # Phase 1: bump, tests, verify -----------------------------------------
    print("── Phase 1: bump, tests")
    # The serial suite is ~4.5 min on a quiet machine and the old 300 s budget
    # left 13 % of headroom: a loaded box (a second session, an indexer) killed
    # the run mid-suite and the release read that as a test failure.
    suite_timeout = 1800
    bumped = v != next_v
    if not bump_and_test(v, next_v, suite_timeout):
        sys.exit(1)
    ok, problems = verify_version_consistency(next_v)
    if not ok:
        for p in problems:
            print(f"   {p}")
        if bumped:
            revert_bump(v)
        print("❌ Version inconsistency after bump. Aborting.")
        sys.exit(1)
    print("  ✔ tests green, v{0} consistent across all files\n".format(next_v))

    # Phase 1a: measured eval gate (opt-in). It costs real API spend, so it runs
    # only when asked for; without a key the step says so instead of failing.
    if not run_context_continuity_gate():
        sys.exit(1)
    if os.environ.get('TOKENSAFE_EVAL_GATE', '').strip() in ('1', 'true', 'yes'):
        if not run_eval_gate():
            sys.exit(1)


    # Phase 1b: only version-owned files may be dirty. build_packages()
    # packages the WORKING TREE, so an edit made while Phase 1 ran would ship
    # in the artifacts but not in the tag (observed 2026-12-05: 5.9.2 built
    # with uncommitted updater code and shipped without its .exe).
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=PROJECT_ROOT,
                           capture_output=True, text=True).stdout
    unexpected = _unexpected_dirty(dirty, VERSION_FILES)
    if unexpected:
        print("❌ Working tree has changes the release does not own; refusing to package them:")
        for line in unexpected[:10]:
            print(f"   {line}")
        if bumped:
            revert_bump(v)
            print("   The version bump made by this run was reverted.")
        print("   Commit or stash them, then re-run.")
        sys.exit(1)

    # Phase 2: build -------------------------------------------------------
    print("── Phase 2: build packages")
    if not build_packages():
        print("❌ Build failed. Aborting.")
        sys.exit(1)

    # Phase 3: commit, push, tag ------------------------------------------
    print("── Phase 3: commit bump, push, tag")
    if subprocess.run(["git", "status", "--porcelain"], cwd=PROJECT_ROOT,
                      capture_output=True, text=True).stdout.strip():
        # Stage only the files the bumper owns. A bare `git add -A`/`-u` sweeps
        # a concurrent session's untracked or in-flight edits into the release
        # commit (observed 2026-12-01: `.claude-flow/` and two unrelated modules).
        staged_paths = [
            path for path in VERSION_FILES
            if os.path.exists(os.path.join(PROJECT_ROOT, path))
        ]
        subprocess.run(["git", "add", "--", *staged_paths], cwd=PROJECT_ROOT, check=True)
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=PROJECT_ROOT, capture_output=True, text=True,
        ).stdout.strip()
        if staged:
            subprocess.run(["git", "commit", "-m", f"chore(release): bump version to {next_v}"],
                           cwd=PROJECT_ROOT, check=True)
            print("  ✔ bump committed")
        else:
            print("  ℹ no version-owned changes to commit")
    else:
        print("  ℹ nothing to commit (resume run)")
    code, out = _sh(["git", "push", "origin", "main"])
    if code != 0:
        print(out[-500:]); print("❌ push failed."); sys.exit(1)
    code, _ = _sh(["git", "rev-parse", tag])
    if code == 0:
        print(f"  ℹ tag {tag} already exists")
    else:
        subprocess.run(["git", "tag", tag], cwd=PROJECT_ROOT, check=True)
        print(f"  ✔ tag {tag} created")
    code, out = _sh(["git", "push", "origin", tag])
    if code != 0 and "already exists" not in out:
        print(out[-500:]); print("❌ tag push failed."); sys.exit(1)
    print("  ✔ pushed\n")

    # Phase 4: GitHub release ----------------------------------------------
    print("── Phase 4: GitHub release")
    code, _ = _sh(["gh", "release", "view", tag])
    if code == 0:
        print(f"  ℹ {tag} release already exists")
    else:
        notes = generate_release_notes(next_v)
        gh_args = ["gh", "release", "create", tag, "--title",
                   f"v{next_v}: {next_v} release", "--notes", notes]
        code, out = _sh(gh_args, timeout=60)
        if code != 0:
            print(out[-400:]); pending.append(f"gh release create {tag}")
        else:
            print(f"  ✔ {tag} published")

    # Phase 5: PyPI ---------------------------------------------------------
    print("── Phase 5: PyPI")
    if pypi_version_published(next_v):
        print(f"  ℹ {next_v} already on PyPI")
    elif os.environ.get("TOKENSAFE_ALLOW_TOKEN_UPLOAD") == "1":
        # Explicit opt-in only. The tag-triggered CI job owns PyPI through Trusted
        # Publishing (OIDC); uploading with an API token next to it makes PyPI
        # email "a token belonging to user X was used although a Trusted Publisher
        # is configured" and re-introduces the credential this repo moved away
        # from. Keep the path for emergencies, never as the default.
        dists = sorted(_glob.glob(os.path.join(PROJECT_ROOT, "dist", f"*{next_v}*")))
        if not dists:
            print("❌ dist artifacts missing."); sys.exit(1)
        code, out = _sh([sys.executable, "-m", "twine", "upload", "--non-interactive", *dists], timeout=300)
        if code != 0:
            print(out[-400:]); pending.append("twine upload")
        else:
            print("  ✔ PyPI uploaded (explicit token upload)")
    else:
        print("  ⏳ Trusted Publishing owns PyPI — waiting for the tag CI job")
        if wait_for_pypi(next_v):
            print("  ✔ PyPI published by CI (OIDC)")
        else:
            print("  ℹ CI has not published yet; do NOT run twine — re-run --resume later")
            pending.append("PyPI upload (CI OIDC job)")

    # Phase 6: npm ------------------------------------------------------------
    # npm belongs to the tag-triggered Release workflow (secrets.NPM_TOKEN from
    # the org). A local `npm publish` with a 2FA user token only creates a staged
    # entry that competes with that job and makes diagnostics ambiguous, so the
    # default here is to observe CI. TOKENSAFE_NPM_PUBLISH=1 (or --otp) keeps a
    # local publish available when the workflow itself is broken.
    print("── Phase 6: npm (the tag workflow owns the publish)")
    if npm_version_published(next_v):
        print(f"  ℹ {next_v} already on npm")
    elif otp or os.environ.get("TOKENSAFE_NPM_PUBLISH") == "1":
        code, out, mode = npm_publish_with_auth(otp=otp)
        if code == 0 and ("staged" in out.lower() or "waiting for" in out.lower()):
            print("  ⏳ npm staged (waiting for 2FA/publish confirmation in browser or email)")
            pending.append("npm publish staged — approve in npmjs.com, then re-run --resume")
        elif code == 0:
            print(f"  ✔ npm published ({mode})")
            # Give the npm registry a bounded window to list the version before
            # Phase 7 (the MCP Registry needs it) — avoids the CDN-lag pending.
            if not wait_for_npm(next_v):
                print("  ⚠ npm registry did not list the version yet — Phase 7 may need a resume")
        elif "previously staged version" in out or "E409" in out:
            print("  ⏳ npm version is already STAGED and waiting for your 2FA confirmation on npmjs.com (or email link).")
            print("     Approve the staged publish on npmjs.com, then re-run: python3 scripts/release.py release --resume")
            pending.append("npm publish (staged — approve 2FA on npmjs.com)")
        elif "EOTP" in out:
            import re as _re
            m = _re.search(r"(https://www\.npmjs\.com/auth/cli/\S+)", out)
            print("  ⚠ npm requires 2FA. Complete auth (or set NPM_TOKEN with Bypass 2FA), then re-run:")
            if m:
                print(f"      {m.group(1)}")
            print("      python3 scripts/release.py release --resume  (or: npm publish)")
            pending.append("npm publish (waiting for your 2FA)")
        else:
            print(out[-400:]); pending.append(f"npm publish ({mode})")
    else:
        status, conclusion, url = release_workflow_status(tag)
        label = f"{status or 'not found'}{('/' + conclusion) if conclusion else ''}"
        print(f"  ⏳ the Release workflow publishes npm with the org token (status: {label})")
        if wait_for_npm(next_v):
            print("  ✔ npm published by the Release workflow")
        elif status in ("queued", "in_progress", "waiting", "pending"):
            print("     npm's validation queue is still running inside that workflow.")
            if url:
                print(f"     {url}")
            print("     Re-run with --resume once the run finishes.")
            pending.append("npm publish (Release workflow still validating)")
        else:
            print("  ⚠ the version is not on npm and the Release workflow is not running")
            print("     Inspect the run, or publish locally: TOKENSAFE_NPM_PUBLISH=1 python3 scripts/release.py release --resume")
            pending.append("npm publish (Release workflow missing or failed)")

    # Phase 7: MCP Registry -----------------------------------------------------
    print("── Phase 7: MCP Registry")
    if registry_version_published(next_v):
        print(f"  ℹ {next_v} already active in the registry")
    else:
        publisher = os.path.expanduser("~/.local/bin/mcp-publisher")
        code, out = _sh([publisher, "publish", "server.json"], timeout=120)
        if code == 0:
            print("  ✔ registry published")
        elif "token is expired" in out or "Unauthorized" in out:
            print("  ℹ registry JWT expired — re-authenticating via DNS key...")
            ok, msg = mcp_registry_login()
            if not ok:
                print(f"  ⚠ login failed: {msg}")
                pending.append("mcp-publisher publish (login failed)")
            else:
                code, out = _sh([publisher, "publish", "server.json"], timeout=120)
                if code == 0:
                    print("  ✔ registry published after re-login")
                else:
                    print(out[-300:]); pending.append("mcp-publisher publish")
        else:
            # Packages must exist on npm/PyPI before the registry accepts them.
            print(out[-300:])
            published_now = False
            if not npm_version_published(next_v):
                print("  ⏳ npm CDN lag — waiting for the version to appear, then retrying the registry...")
                if wait_for_npm(next_v):
                    code_r, out_r = _sh([publisher, "publish", "server.json"], timeout=120)
                    if code_r == 0:
                        print("  ✔ registry published after npm CDN catch-up")
                        published_now = True
                    else:
                        print(out_r[-300:])
            if not published_now and not registry_version_published(next_v):
                pending.append("mcp-publisher publish")

    # Phase 8: tokensafe-api sync & auto-deploy ------------------------------
    api_head_sha: Optional[str] = None
    cloud_head_sha: Optional[str] = None
    if api_root:
        print("── Phase 8: tokensafe-api sync & deploy")
        ok_a, msg_a, api_head_sha = sync_and_push_api_repo(api_root, next_v)
        if ok_a:
            print(f"  ✔ tokensafe-api {msg_a} ({(api_head_sha or '')[:7]})")
            # Trigger API deploy workflow in tokensafe-api (Go backend on Bunny Magic Containers)
            print("  🚀 Dispatching Go backend deploy workflow in tokensafe-api...")
            wf_code, wf_out = _sh(["gh", "workflow", "run", "deploy.yml",
                                   "--repo", "tokensafe-dev/tokensafe-api"], timeout=30)
            if wf_code == 0:
                print("  ✔ tokensafe-api deploy workflow dispatched (deploy.yml)")
            else:
                print(f"  ⚠ could not dispatch tokensafe-api deploy.yml: {wf_out.strip()[:100]}")
                print("    Run manually: gh workflow run deploy.yml --repo tokensafe-dev/tokensafe-api")
            print("  ℹ Frontend deploy reminder: if tokensafe-site copy/landing changed, run: cd ../tokensafe-site && bun run deploy")
        else:
            print(f"  ⚠ tokensafe-api sync failed: {msg_a}")
            pending.append("tokensafe-api sync & push")

    # Phase 8b: tokensafe-site MCP server card & openapi snapshot -----------
    if site_server_card_version() and site_server_card_version() != next_v:
        print("── Phase 8b: tokensafe-site server card sync")
        ok_s, msg_s = sync_site_server_card(next_v)
        print(f"  {'✔' if ok_s else '⚠'} tokensafe-site: {msg_s}")
        if not ok_s:
            pending.append(f"tokensafe-site sync failed ({msg_s})")

    # Phase 9: rollout verification --------------------------------------------------
    print("── Phase 9: rollout verification")
    health_attempts, health_delay = (8, 15) if api_head_sha else (2, 2)
    health_ok = wait_for_prod_version(next_v, attempts=health_attempts, delay=health_delay)
    print(f"  {'✔' if health_ok else '⚠' if api_head_sha else 'ℹ'} prod /health: "
          f"{'v' + next_v if health_ok else 'still rolling — check https://api.tokensafe.dev/health'}")
    critic_key = check_api_critic_key()
    if critic_key is None:
        print("  ℹ critic DEEPSEEK_API_KEY: skipped (set TOKENSAFE_ADMIN_KEY to check)")
    else:
        print(f"  {'✔' if critic_key else '⚠'} critic DEEPSEEK_API_KEY: "
              f"{'configured' if critic_key else 'missing — review critic answers unavailable'}")
        if not critic_key:
            pending.append("critic DEEPSEEK_API_KEY missing on the API container")
    print(f"  {'✔' if pypi_version_published(next_v) else '⚠'} PyPI {next_v}")
    print(f"  {'✔' if npm_version_published(next_v) else '⚠'} npm {next_v}")
    print(f"  {'✔' if registry_version_published(next_v) else '⚠'} MCP Registry {next_v} active")
    installer_ok = windows_installer_published(next_v)
    print(f"  {'✔' if installer_ok else '⚠'} Windows installer {next_v}")
    if not installer_ok:
        pending.append(f"Windows installer {next_v} missing from the GitHub release")
    site_version = site_server_card_version()
    if site_version:
        print(f"  {'✔' if site_version == next_v else '⚠'} site server card {site_version}")
        if site_version != next_v:
            pending.append(f"site server card is {site_version} (expected {next_v}); commit + bun run deploy")

    def _watch_ci(repo_slug: str, sha: str, workflow: str) -> Tuple[bool, str]:
        concl_res = "pending"
        for _ in range(6):
            code_r, out_r = _sh(["gh", "run", "list", "-R", repo_slug,
                                 "--limit", "10", "--json", "conclusion,workflowName,headSha,status"], timeout=30)
            if code_r == 0 and out_r.strip():
                try:
                    runs = json.loads(out_r)
                    matched = [r for r in runs if r.get("workflowName") == workflow and r.get("headSha") == sha]
                    if matched:
                        concl_res = matched[0].get("conclusion") or matched[0].get("status") or "pending"
                        if concl_res in ("success", "failure", "cancelled"):
                            return (concl_res == "success"), concl_res
                except Exception:
                    pass
            time.sleep(20)
        return False, concl_res

    # Watch the bump commit, not whatever HEAD is at verification time: a
    # follow-up merge pushed to main while npm's validation queue ran (5.9.11
    # took ~30 min) made this check watch an unrelated SHA and report "pending".
    head_sha = _sh(["git", "rev-parse", tag])[1].strip()
    if not head_sha:
        head_sha = _sh(["git", "rev-parse", "HEAD"])[1].strip()
    public_ci_ok, concl = _watch_ci("tokensafe-dev/tokensafe", head_sha, "Tests & Lint")
    print(f"  {'✔' if public_ci_ok else '⚠'} public repo CI ({head_sha[:7]}): {concl}")
    if concl in ("failure", "cancelled"):
        pending.append("public repo CI failed — inspect gh run logs (tokensafe-dev/tokensafe)")

    if cloud_head_sha:
        cloud_ci_ok, cloud_concl = _watch_ci("tokensafe-dev/tokensafe-cloud", cloud_head_sha, "Tests & Lint")
        print(f"  {'✔' if cloud_ci_ok else '⚠'} cloud repo CI ({cloud_head_sha[:7]}): {cloud_concl}")
        if cloud_concl in ("failure", "cancelled"):
            pending.append("cloud repo CI failed — inspect gh run logs (tokensafe-dev/tokensafe-cloud)")

    print("\n════════════════════════════════════════")
    if pending:
        print(f"⏳ Pending ({len(pending)}) — resolve, then re-run the same command to continue:")
        for p in pending:
            print(f"   • {p}")
    else:
        print(f"🎉 Release {tag} shipped everywhere.")
    print("════════════════════════════════════════")


def parse_release_args(args: List[str]) -> Tuple[str, Optional[str], bool, bool]:
    """Parses `release` subcommand args: `[target] [--otp=CODE|--otp CODE] [--no-bump|--resume] [--skip-cloud]`."""
    otp: Optional[str] = None
    no_bump = False
    skip_cloud = False
    positional: List[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--otp="):
            otp = arg.split("=", 1)[1].strip() or None
        elif arg == "--otp" and i + 1 < len(args):
            i += 1
            otp = args[i].strip() or None
        elif arg in ("--no-bump", "--resume"):
            no_bump = True
        elif arg == "--skip-cloud":
            skip_cloud = True
        elif not arg.startswith("-"):
            positional.append(arg)
        i += 1
    target = positional[0] if positional else "patch"
    return target, otp, no_bump, skip_cloud


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        print(f"Current version: {get_current_version()}")
        print("\nUsage:")
        print("  python3 scripts/release.py current")
        print("  python3 scripts/release.py clean")
        print("  python3 scripts/release.py bump [patch|minor|major|X.Y.Z]")
        print("  python3 scripts/release.py build")
        print("  python3 scripts/release.py verify [X.Y.Z]        # version consistency across files")
        print("  python3 scripts/release.py release [patch|minor|major|X.Y.Z] [--otp=CODE] [--no-bump|--resume] [--skip-cloud]")
        sys.exit(0)

    cmd = sys.argv[1].lower().strip()
    if cmd == "current":
        print(get_current_version())
    elif cmd == "clean":
        clean_artifacts()
    elif cmd == "bump":
        target = sys.argv[2] if len(sys.argv) > 2 else "patch"
        bump_version(target)
    elif cmd == "build":
        ok = build_packages()
        sys.exit(0 if ok else 1)
    elif cmd == "verify":
        expected = sys.argv[2] if len(sys.argv) > 2 else None
        ok, problems = verify_version_consistency(expected)
        if ok:
            print(f"✅ All version locations consistent at {expected or get_current_version()}")
        else:
            for p in problems:
                print(f"❌ {p}")
            sys.exit(1)
    elif cmd == "release":
        target, otp, no_bump, skip_cloud = parse_release_args(sys.argv[2:])
        run_release(target, otp=otp, no_bump=no_bump, skip_cloud=skip_cloud)
    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()
