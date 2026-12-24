"""Per-workspace routing brief injected into the agent's context.

The brief is the single source of truth for "what do I work through here?":

* OUMV-supported stacks (React/Vue + Vite, FastAPI, Go/Gin|Chi) get the exact
  activation command and the ``oumv`` tool verbs to use;
* unsupported stacks (Node/Express, Django, ...) are named so the agent falls back
  to the TokenSafe tools instead of wasting turns probing ``oumv``;
* everything is delivered through hooks / MCP instructions — nothing is written
  into the repository.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import time
from typing import Any, Dict, List, Optional, Sequence

from tokensafe.backend_release import BACKEND_NPM_VERSION, BACKEND_RELEASE_TAG

MAX_BRIEF_CHARS = 1200

# Canonical first call on an OUMV-ready root, shared by every surface (rules,
# SessionStart directives, this brief, the read advisory, MCP tool description):
# `brief` for a named file/symbol, `status` when unsure about the root, and
# `observe` L1+ only for live UI/runtime state.
FIRST_CALL = "the oumv tool (action='brief', target='<file|symbol>')"
_FIRST_CALL_HINT = f"Call {FIRST_CALL} before reading a file (observe L1+ for live UI state)"

_FRONTEND_LINES = {
    "react": (
        "frontend {provider}/{framework}: OUMV live via `tokensafe dev` "
        "(zero repo footprint, L0-L4, OCC edits). " + _FIRST_CALL_HINT + "; "
        "run `tokensafe dev` if no runtime is live."
    ),
    "solid": (
        "frontend solid/{framework}: OUMV live via `tokensafe dev --framework solid` "
        "(zero repo footprint, L0-L4, OCC edits; certified L3 in a browser). " + _FIRST_CALL_HINT + "."
    ),
    "angular": (
        "frontend angular/{framework}: OUMV live via `tokensafe dev --framework angular` "
        "on the Vite/Analog dev server (window.ng discovery, L0-L4, OCC edits; certified "
        "L3 in a browser). " + _FIRST_CALL_HINT + "."
    ),
    "vue": (
        "frontend {provider}/{framework}: OUMV live via `tokensafe dev --framework vue` "
        "(zero repo footprint, L0-L4, OCC edits; certified L3 in a browser). " + _FIRST_CALL_HINT + "; "
        "run `tokensafe dev --framework vue` if no runtime is live."
    ),
    "nextjs": (
        "frontend {provider}/{framework}: OUMV via `tokensafe inject` (App Router handler + browser "
        "bridge, three generated files) or `tokensafe dev` for live browser RPC. " + _FIRST_CALL_HINT + "."
    ),
}

_NODE_MOUNT_LINE = (
    "backend {provider}/{framework}: install `tokensafe-backend-node` and mount it "
    "(`mountTokensafe(app)` for Express, `registerTokensafe(app)` for Fastify); "
    "then use the oumv tool: action='brief' for a known file/symbol first; action='status' "
    "only when the root/stack is unknown; verify (Solo+) for live checks."
)

# Keyed by FRAMEWORK, not provider: the provider says which package ships the
# adapter; the framework says how it mounts. Flask/Django are WSGI and need an
# explicit mount (certified, but `tokensafe inject` cannot patch a WSGI host).
_BACKEND_LINES = {
    "fastapi": (
        "backend fastapi/fastapi: OUMV auto-mounts when the dev server runs through "
        "`tokensafe run-backend uvicorn <module:app> --reload` (RPC at /__oumv/rpc). "
        "Prefer the oumv tool over grep/curl: action='brief' for a file/symbol, 'understand'/'verify' for endpoints."
    ),
    "starlette": (
        "backend {provider}/{framework}: OUMV auto-mounts via `tokensafe run-backend uvicorn "
        "<module:app> --reload` (the same mount_tokensafe detects a plain-ASGI host; "
        "mount_tokensafe_starlette is the explicit alias). Prefer the oumv tool over grep/curl."
    ),
    "flask": (
        "backend {provider}/{framework} (WSGI, manual): mount explicitly in the app factory — "
        "`from tokensafe_python.adapters.flask import mount_tokensafe; mount_tokensafe(app)` "
        "(wraps app.wsgi_app); `tokensafe inject` cannot patch a WSGI host. Then use "
        "the oumv tool for endpoints/impact (verify needs Solo+)."
    ),
    "django": (
        "backend {provider}/{framework} (WSGI, manual): mount explicitly in wsgi.py — "
        "`from tokensafe_python.adapters.django import mount_tokensafe; "
        "application = mount_tokensafe(application)`; `tokensafe inject` cannot patch a WSGI "
        "host. Then use the oumv tool for endpoints/impact (verify needs Solo+)."
    ),
    "express": _NODE_MOUNT_LINE,
    "fastify": _NODE_MOUNT_LINE,
    "elysia": (
        "backend elysia/{framework} (Bun): install `tokensafe-backend-node` and add "
        "`app.use(require('tokensafe-backend-node/elysia').oumv())` before `app.listen()`; "
        "then use the oumv tool: action='brief' for a known file/symbol first; action='status' "
        "only when the root/stack is unknown; verify (Solo+) for live checks."
    ),
    "gin": (
        "backend {provider}/{framework}: OUMV mounts with one AutoMount line "
        "(`tokensafe inject`, reversible; discovery included). Use the oumv tool for "
        "endpoints/source/impact; verify (Solo+) for in-process checks."
    ),
    "chi": (
        "backend {provider}/{framework}: OUMV mounts with one AutoMount line "
        "(`tokensafe inject`, reversible; discovery included). Use the oumv tool for "
        "endpoints/source/impact; verify (Solo+) for in-process checks."
    ),
    "net/http": (
        "backend {provider}/{framework} (manual): replace `http.NewServeMux()` with "
        "`rt := oumv.NewRuntime(...)` + `mux := oumvstdhttp.NewServeMux(rt)` + "
        "`mux.Mount(\"/__oumv/rpc\")`; `tokensafe inject --status` prints the exact recipe. "
        "Then use the oumv tool (verify needs Solo+)."
    ),
    "spring": (
        "backend {provider}/{framework} (Java): `tokensafe inject` caches the single-file "
        "OumvSpring sidecar (nothing in the repo); run it via `tokensafe run-backend "
        "--app-url <url>`; then use the oumv tool (verify needs Solo+)."
    ),
    "laravel": (
        "backend {provider}/{framework} (PHP): `tokensafe inject` caches the content-addressed "
        "`oumv-php` sidecar (nothing in the repo); run it via `tokensafe run-backend "
        "--app-url <url>`; then use the oumv tool (verify needs Solo+)."
    ),
    "symfony": (
        "backend {provider}/{framework} (PHP): `tokensafe inject` caches the content-addressed "
        "`oumv-php` sidecar (nothing in the repo); run it via `tokensafe run-backend "
        "--app-url <url>`; then use the oumv tool (verify needs Solo+)."
    ),
    "aspnetcore": (
        "backend {provider}/{framework}: `tokensafe inject` adds one reversible "
        "`AddTokensafe()`/`UseTokensafe()` pair plus the TokenSafe.Oumv.AspNetCore "
        "PackageReference; then use the oumv tool (verify needs Solo+)."
    ),
}


def _read_permissions(workspace: str) -> Dict[str, Any]:
    path = os.path.join(workspace, ".tokensafe", "oumv.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("permissions", {}) or {}
    except Exception:
        return {}


_PAYLOAD_ROOT_KEYS = (
    "workspacePaths",      # ZCode / Antigravity: every open folder, not just the first
    "workspace_roots",
    "workspaceRoots",
    "workspace_dirs",
    "additionalDirectories",
    "additional_directories",
    "roots",
)


def workspace_roots_from_payload(payload: Any) -> List[str]:
    """Every workspace root the host reported, primary first.

    Hosts that support several open folders (ZCode sends ``workspacePaths``)
    were previously reduced to ``workspacePaths[0]``; the remaining repos then
    looked like they did not exist, and the brief's single-root verdict read as
    a global "OUMV is unavailable here"."""
    roots: List[str] = []
    if not isinstance(payload, dict):
        return roots
    for key in _PAYLOAD_ROOT_KEYS:
        value = payload.get(key)
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            if isinstance(item, str) and item.strip():
                roots.append(item.strip())
    return roots


def workspace_roots_from_env(env: Optional[Dict[str, str]] = None) -> List[str]:
    """Explicit extra roots for hosts that expose no multi-root payload."""
    raw = str((env or os.environ).get("TOKENSAFE_WORKSPACES") or "").strip()
    if not raw:
        return []
    return [p.strip() for p in raw.replace("\n", os.pathsep).split(os.pathsep) if p.strip()]


def _profile_supported(kind: str, entry: Dict[str, Any]) -> bool:
    """Adapter availability for one detected profile.

    ``detect_project_stack`` ships the authoritative boolean (``oumv_supported``);
    the template tables only cover a few providers and the Vue template is itself
    a negative line, so template presence alone must not imply "ready"."""
    flag = entry.get("oumv_supported")
    if isinstance(flag, bool):
        return flag
    table = _FRONTEND_LINES if kind == "frontend" else _BACKEND_LINES
    template = table.get(str(entry.get("framework") or entry.get("provider") or ""))
    return bool(template) and "no OUMV adapter" not in template


def _routing_line(kind: str, entry: Dict[str, Any]) -> str:
    """One brief line for a detected profile — template, generic ready, or honest planned."""
    provider = str(entry.get("provider") or "")
    framework = str(entry.get("framework") or provider)
    supported = _profile_supported(kind, entry)
    table = _FRONTEND_LINES if kind == "frontend" else _BACKEND_LINES
    template = table.get(framework) if supported else None
    if template:
        return "- " + template.format(provider=provider, framework=framework)
    if supported:
        adapter = str(entry.get("adapter") or "")
        via = f" via {adapter}" if adapter else ""
        live = "; start live bridge via `tokensafe dev`" if entry.get("vite") else ""
        return (
            f"- {kind} {provider}/{framework}: OUMV ready{via}{live}; call "
            f"{FIRST_CALL} before reading a file."
        )
    return (
        f"- {provider}/{framework}: OUMV has no adapter yet — use "
        "tokensafe:repo_map / scoped_search / smart_read_file instead of oumv."
    )


def _stack_labels(stack: Dict[str, Any]) -> List[tuple]:
    """(kind, provider, framework, supported, adapter) per detected profile.

    The detector's ``oumv_supported`` flag is authoritative; a routing template
    only decides the wording, never whether a stack is supported (a template for
    ``python`` must not turn Flask or Django into "ready")."""
    labels: List[tuple] = []
    for kind in ("frontend", "backend"):
        entry = stack.get(kind) or {}
        provider = str(entry.get("provider") or "")
        if not provider:
            continue
        framework = str(entry.get("framework") or provider)
        supported = _profile_supported(kind, entry)
        labels.append((kind, provider, framework, supported, str(entry.get("adapter") or "")))
    return labels


def _is_root(path: str) -> bool:
    try:
        from tokensafe.paths import is_project_root
        return bool(is_project_root(path))
    except Exception:
        return False


def _extra_root_lines(roots: List[str], seen: set) -> List[str]:
    """One compact line per non-primary root: ready → exact call, else fallback."""
    try:
        from tokensafe.retrofit import detect_project_stack
    except Exception:
        return []
    lines: List[str] = []
    for raw in roots:
        if not raw:
            continue
        path = os.path.abspath(str(raw))
        if not os.path.isdir(path):
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        if not _is_root(path):
            continue
        try:
            stack = detect_project_stack(path)
        except Exception as _ts_exc:
            _ts_record_swallowed('session_brief', _ts_exc)
            continue
        for kind, provider, framework, supported, adapter in _stack_labels(stack):
            if supported:
                lines.append(
                    f"- {path}: {kind} {provider}/{framework} — OUMV ready; call "
                    f"the oumv tool (action='brief', target='<file|symbol>', workspace_dir='{path}')."
                )
            else:
                lines.append(
                    f"- {path}: {kind} {provider}/{framework} — no OUMV adapter; "
                    f"repo_map/scoped_search with project_path='{path}'."
                )
    return lines


def _activation(workspace: str, stack: Dict[str, Any]) -> List[str]:
    """Exact next command(s) when an adapter is missing — no guessing."""
    hints: List[str] = []
    try:
        from tokensafe.retrofit import run_doctor
        doctor = run_doctor(workspace)
    except Exception:
        return hints

    readiness = doctor.get("adapter_readiness") or {}
    for slot, item in readiness.items():
        # The entry's own profile: Next.js fills the frontend slot but runs on the
        # Node backend adapter, so `tokensafe dev` is the wrong hint for it.
        profile = item.get("profile") or slot
        if item.get("stale"):
            hints.append(
                f"{profile} runtime descriptor is stale ({item.get('runtime_reason') or 'no live handshake'}); "
                "restart the dev server or `tokensafe oumv doctor --prune`"
            )
        if item.get("ready"):
            continue
        framework = str(item.get("framework") or "")
        if not item.get("supported", True):
            # The routing line already says "no adapter yet"; repeating it here
            # only burns brief budget.
            continue
        if item.get("status") == "manual":
            # The routing line carries the exact mount recipe; add only the
            # missing install step (net/http needs the go get, not a patch).
            if framework in ("flask", "django"):
                hints.append(
                    'activate backend (manual WSGI): `pip install "tokensafe-backend-python @ '
                    'git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"`'
                )
            elif framework == "net/http":
                hints.append(
                    f"activate backend: `go get github.com/tokensafe-dev/tokensafe-backend/go@{BACKEND_RELEASE_TAG}` "
                    "then `tokensafe inject --status` prints the mux recipe (no auto-patch)"
                )
            continue
        if profile == "frontend":
            hints.append("activate frontend: run `tokensafe dev` (installs nothing into the repo)")
        elif framework in ("fastapi", "starlette"):
            hints.append('activate backend: `pip install "tokensafe-backend-python @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"` then run the server via `tokensafe run-backend ...`')
        elif item.get("provider") in ("node", "elysia", "bun"):
            pms = set((stack or {}).get("package_managers") or [])
            if "bun" in pms or item.get("provider") in ("elysia", "bun"):
                install_cmd = f"bun add -d tokensafe-backend-node@{BACKEND_NPM_VERSION}"
            elif "pnpm" in pms:
                install_cmd = f"pnpm add -D tokensafe-backend-node@{BACKEND_NPM_VERSION}"
            else:
                install_cmd = f"npm install -D tokensafe-backend-node@{BACKEND_NPM_VERSION}"
            hints.append(f"activate {profile}: `{install_cmd}` then `tokensafe inject` (reversible)")
        elif item.get("provider") == "dotnet":
            hints.append("activate backend: `tokensafe inject` (adds the TokenSafe.Oumv.AspNetCore package and one reversible block)")
        elif item.get("provider") == "go":
            hints.append(
                f"activate backend: `go get github.com/tokensafe-dev/tokensafe-backend/go@{BACKEND_RELEASE_TAG}` "
                "then `tokensafe inject` (one line, reversible)"
            )
    if not hints and not readiness:
        hints.append("run `tokensafe inject --status` for the exact wiring plan")
    return hints


def _truncate_by_rank(entries: List[tuple], max_chars: int) -> str:
    """Join brief lines, dropping the least important first until they fit.

    The old tail-cut could remove the backend verdict (or a whole extra-root
    line) because it only knew string order. Rank order keeps the title and the
    backend/frontend verdicts whenever the limit allows them at all.
    """
    if not entries:
        return ""
    total = sum(len(line) + 1 for _, line in entries) - 1
    if total <= max_chars:
        return "\n".join(line for _, line in entries)
    keep = [True] * len(entries)
    dropped = False
    # Drop the highest rank first; among equals, the later line goes first.
    for idx in sorted(range(len(entries)), key=lambda i: (entries[i][0], i), reverse=True):
        if total <= max_chars - 2:
            break
        keep[idx] = False
        dropped = True
        total -= len(entries[idx][1]) + 1
    brief = "\n".join(line for idx, (_, line) in enumerate(entries) if keep[idx])
    if dropped:
        brief += "\n…"
    if len(brief) > max_chars:
        brief = brief[: max_chars - 1].rstrip() + "…"
    return brief


MAX_CONTAINER_CHILDREN = 12
_CONTAINER_SCAN_LIMIT = 256       # depth-1 entries examined before giving up
_CONTAINER_TIME_BUDGET = 2.0      # seconds for discovery + per-child classification
_CONTAINER_SKIP_DIRS = frozenset({
    "node_modules", "vendor", "venv", "env", "__pycache__", "site-packages",
    "dist", "build", "out", "target", "coverage", "Library", "Applications",
})


def _container_eligible(path: str) -> bool:
    """A folder may be treated as a container of repos (never home/system/plugin)."""
    try:
        from tokensafe.paths import is_plugin_or_system_dir
        if is_plugin_or_system_dir(path):
            return False
        real = os.path.realpath(path)
        home = os.path.realpath(os.path.expanduser("~"))
        if real == home or real.startswith(home + os.sep + "."):
            return False
        return os.path.dirname(real) != real
    except Exception:
        return False


def container_child_roots(
    path: Optional[str],
    max_children: int = MAX_CONTAINER_CHILDREN,
    deadline: Optional[float] = None,
) -> List[str]:
    """Immediate child project roots of a folder that holds several repos.

    Opening a parent folder (``~/code/app`` with ``frontend/``, ``backend/``, …
    each its own repo) used to yield no brief at all. Discovery is depth 1 only,
    sorted, skips hidden and vendor/build dirs, stops at ``max_children + 1``
    hits (the extra one only signals "more") and at ``deadline``. The home dir,
    hidden home subdirs, plugin/system dirs and the filesystem root never count
    as containers, so plain chats stay brief-free.
    """
    if not path or not os.path.isdir(path) or not _container_eligible(path):
        return []
    if deadline is None:
        deadline = time.monotonic() + _CONTAINER_TIME_BUDGET
    names: List[str] = []
    try:
        with os.scandir(path) as it:
            for idx, entry in enumerate(it):
                if idx >= _CONTAINER_SCAN_LIMIT:
                    break
                name = entry.name
                if name.startswith(".") or name in _CONTAINER_SKIP_DIRS:
                    continue
                try:
                    if entry.is_dir():
                        names.append(name)
                except OSError:
                    continue
    except OSError:
        return []
    base = os.path.abspath(path)
    roots: List[str] = []
    for name in sorted(names, key=lambda n: (n.lower(), n)):
        if len(roots) > max_children or time.monotonic() > deadline:
            break
        child = os.path.join(base, name)
        if _is_root(child):
            roots.append(child)
    return roots


def _child_verdict(container: str, child: str, deadline: float) -> tuple:
    """(rank, line): one compact verdict per child repo of a container folder."""
    name = os.path.relpath(child, container) + "/"
    if time.monotonic() > deadline:
        return (6, f"- {name}: not classified (time budget) → oumv(action='status', workspace_dir='<repo>')")
    try:
        from tokensafe.retrofit import detect_project_stack_cached
        stack = detect_project_stack_cached(child)
    except Exception:
        stack = {}
    labels = _stack_labels(stack or {})
    if not labels:
        return (5, f"- {name}: no frontend/backend stack detected → repo_map/scoped_search(project_path='<repo>')")
    ready = any(label[3] for label in labels)
    parts = ", ".join(
        f"{kind} {provider}/{framework} ({'OUMV ready' if supported else 'no adapter'})"
        for kind, provider, framework, supported, _adapter in labels
    )
    tail = (
        "oumv(action='brief', target='<file|symbol>', workspace_dir='<repo>')"
        if ready
        else "repo_map/smart_read_file(project_path='<repo>')"
    )
    return (2 if ready else 4, f"- {name}: {parts} → {tail}")


def _pending_line(root: str, max_chars: int = 150) -> str:
    """One confirmable candidate; the id is enough to accept or drop it."""
    try:
        from tokensafe.project_memory import ProjectMemory

        pending = ProjectMemory(root).pending()
    except Exception:
        return ""
    if not pending:
        return ""
    item = pending[0]
    entry_id = str(item.get("id") or "")
    text = " ".join(str(item.get("text") or "").split())[:70]
    more = f" (+{len(pending) - 1} more)" if len(pending) > 1 else ""
    line = f"memory pending: {entry_id} \"{text}\"{more} — tokensafe memory confirm {entry_id}"
    if len(line) > max_chars:
        line = f"memory pending: {entry_id} — tokensafe memory confirm {entry_id}"
    return line[:max_chars]


def _memory_and_handoff_lines(primary: str, roots: Sequence[str]) -> List[str]:
    """Compact memory + latest handoff lines without creating files on disk."""
    lines: List[str] = []
    seen_mem: set = set()
    for root in roots:
        if not root or root in seen_mem:
            continue
        seen_mem.add(root)
        try:
            from tokensafe.project_memory import memory_summary
            mem_line = memory_summary(root, max_chars=240)
            if mem_line:
                prefix = "" if root == primary else f"[{os.path.basename(root)}] "
                lines.append(f"- {prefix}{mem_line}")
                pending_line = _pending_line(root)
                if pending_line:
                    lines.append(f"- {prefix}{pending_line}")
                break
        except Exception as _ts_exc:
            _ts_record_swallowed('session_brief', _ts_exc)
    seen_ho: set = set()
    for root in roots:
        if not root or root in seen_ho:
            continue
        seen_ho.add(root)
        try:
            from tokensafe.session_handoff import handoff_summary
            ho_line = handoff_summary(root, max_chars=280)
            if ho_line:
                prefix = "" if root == primary else f"[{os.path.basename(root)}] "
                lines.append(f"- {prefix}{ho_line}")
                break
        except Exception as _ts_exc:
            _ts_record_swallowed('session_brief', _ts_exc)
    return lines

def _container_brief(
    container: str,
    children: List[str],
    max_chars: int,
    extra_workspaces: Optional[List[str]],
    deadline: float,
) -> str:
    """Routing brief for a folder of repos: one verdict line per child root."""
    if len(children) > MAX_CONTAINER_CHILDREN:
        def _recent_activity(repo_dir: str) -> float:
            best = 0.0
            for rel in (os.path.join(".git", "index"), os.path.join(".git", "HEAD"), "."):
                try:
                    best = max(best, os.path.getmtime(os.path.join(repo_dir, rel)))
                except OSError:
                    continue
            return best

        ranked = sorted(children, key=lambda c: (-_recent_activity(c), os.path.basename(c).lower()))
        shown = sorted(ranked[:MAX_CONTAINER_CHILDREN], key=lambda c: (os.path.basename(c).lower(), c))
    else:
        shown = children[:MAX_CONTAINER_CHILDREN]
    base = os.path.abspath(container)
    entries: List[tuple] = [(0, "[TokenSafe OUMV routing brief]")]
    entries.append((
        1,
        f"- scope: {base} is a folder of {len(shown)}{'+' if len(children) > len(shown) else ''} repos, "
        f"not a project; verdicts are per repo (<repo> = {base}/<name>). Pass root='<repo>' to explore, "
        "workspace_dir='<repo>' to oumv, project_path='<repo>' to repo_map/scoped_search (or repo='<id>' "
        "for remote team graphs); oumv(action='status', workspace_dir='<repo>') when unsure.",
    ))
    for child in shown:
        entries.append(_child_verdict(base, child, deadline))
    if len(children) > len(shown):
        entries.append((3, f"- more repos under {base}: oumv(action='status', workspace_dir='<repo>')"))
    seen = {os.path.realpath(base)} | {os.path.realpath(c) for c in shown}
    extra_lines = _extra_root_lines(extra_workspaces or [], seen)
    if extra_lines:
        entries.append((5, "- other workspace roots:"))
        entries.extend((6, line) for line in extra_lines)
    for line in _memory_and_handoff_lines(base, [base] + shown):
        entries.append((4, line))
    return _truncate_by_rank(entries, max_chars)


def build_workspace_brief(
    workspace: Optional[str] = None,
    include_live: bool = False,
    max_chars: int = MAX_BRIEF_CHARS,
    extra_workspaces: Optional[List[str]] = None,
) -> str:
    """Builds the compact routing brief. Returns "" for non-project directories.

    ``extra_workspaces`` covers the other roots an agent can edit in the same
    session (ZCode ``workspacePaths[1:]``, ``TOKENSAFE_WORKSPACES``). Every root
    is classified on its own: the primary verdict must never be read as a
    statement about another repository, so the brief always states its scope.

    A folder that is not a project itself but holds project roots one level down
    (a "container" of repos) gets one verdict line per child repo instead of
    nothing; this is the single entry point every hook and MCP ``initialize``
    calls, so all hosts behave the same.
    """
    if not workspace or not os.path.isdir(workspace):
        return ""
    if not _is_root(workspace):
        deadline = time.monotonic() + _CONTAINER_TIME_BUDGET
        children = container_child_roots(workspace, deadline=deadline)
        if not children:
            return ""
        return _container_brief(workspace, children, max_chars, extra_workspaces, deadline)

    try:
        from tokensafe.retrofit import detect_project_stack_cached
        stack = detect_project_stack_cached(workspace)
    except Exception:
        return ""

    frontend = stack.get("frontend") or {}
    backend = stack.get("backend") or {}
    if not frontend and not backend:
        return ""

    seen = {os.path.realpath(workspace)}
    extra_lines = _extra_root_lines(extra_workspaces or [], seen)

    # (rank, line) — lower rank is more important. Truncation drops the least
    # important lines first, so the backend verdict can never be cut away while
    entries: List[tuple] = [(0, "[TokenSafe OUMV routing brief]")]
    entries.append((2, "- explore: call `explore(query=...)` first for architecture/flow questions (Read-equivalent line-numbered source + call paths)."))
    try:
        from tokensafe.worktree import detect_worktree_mismatch
        from tokensafe.paths import safe_getcwd
        _wt = detect_worktree_mismatch(safe_getcwd(), workspace)
        if _wt is not None:
            entries.append((1, "- " + _wt.notice))
    except Exception as _ts_exc:
        _ts_record_swallowed('session_brief', _ts_exc)
        entries.append((
            2,
            "- scope: per-root verdicts below; for any unlisted repo call "
            "the oumv tool (action='status', workspace_dir='<repo>').",
        ))
    else:
        entries.append((
            2,
            "- scope: this verdict covers this root only; before editing another repo call "
            "the oumv tool (action='status', workspace_dir='<repo>').",
        ))
    for kind, entry in (("frontend", frontend), ("backend", backend)):
        if entry:
            entries.append((1 if kind == "backend" else 3, _routing_line(kind, entry)))

    packages = stack.get("packages") or []
    if len(packages) > 1:
        pkg_bits: List[str] = []
        seen_pkg = set()
        for pkg in packages[:8]:
            loc = f"({pkg['path']})" if pkg.get("path") and pkg.get("path") != "." else ""
            label = f"{pkg.get('provider')}/{pkg.get('framework')}{loc}"
            if label in seen_pkg:
                continue
            seen_pkg.add(label)
            status_tag = "OUMV" if pkg.get("oumvSupported") else "static"
            pkg_bits.append(f"{label}[{status_tag}]")
        if pkg_bits:
            entries.append((4, "- packages: " + ", ".join(pkg_bits)))

    if extra_lines:
        entries.append((5, "- other workspace roots:"))
        entries.extend((6, line) for line in extra_lines)

    permissions = _read_permissions(workspace)
    if permissions:
        mutate = permissions.get("mutate", True)
        entries.append((
            4,
            "- mutations: "
            + ("enabled with guardrails (OCC version, path jail, syntax pre-flight, backups)"
               if mutate else "disabled by .tokensafe/oumv.json (permissions.mutate=false)"),
        ))

    # Machine-local project memory + last session handoff.
    # Capped, non-creating, and only emitted when memory/handoffs exist.
    for line in _memory_and_handoff_lines(workspace, [workspace]):
        entries.append((5, line))

    if include_live:
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            status = OUMVGateway.status(workspace_dir=workspace, warm_graph=False, mark_used=False)
            live = []
            for profile in ("frontend", "backend"):
                item = status.get(profile) or {}
                if item.get("url") or item.get("status") in ("OK", "LIVE"):
                    live.append(f"{profile}={item.get('url') or item.get('name', 'live')}")
            if live:
                entries.append((2, "- runtime: LIVE " + ", ".join(live)
                                + " — use oumv observe/understand/verify first; smart_read_file delegates on supported files"))
            elif status.get("status") in ("STATIC_READY", "STATIC_ONLY"):
                entries.append((2, "- runtime: STATIC — run `tokensafe dev --detach` to start the OUMV bridge for live observe/verify"))
        except Exception as _ts_exc:
            _ts_record_swallowed('session_brief', _ts_exc)

    hints = _activation(workspace, stack)
    if hints:
        entries.append((8, "- " + "; ".join(hints)))

    # String catalogs: only mention `dict` where a catalog actually exists, so
    # projects without i18n never pay for the line.
    try:
        from tokensafe.i18n_catalog import resolve_messages_dir
        if resolve_messages_dir(workspace):
            entries.append((
                9,
                "- string catalogs: review and patch via `tokensafe dict lint --locale <l>` then "
                "`dict apply` — never read whole messages/*/*.ts files (smart_read_file returns a digest)",
            ))
    except Exception as _ts_exc:
        _ts_record_swallowed('session_brief', _ts_exc)

    return _truncate_by_rank(entries, max_chars)
