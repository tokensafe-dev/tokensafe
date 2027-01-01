"""Project-declared build/test commands — one resolver for engine and adapters.

The rule this module exists for: TokenSafe never picks a runner the project did
not declare. It answers "what did THIS project declare?" in a fixed order and
returns ``argv=None`` when the answer is "nothing"; the caller then reports an
honest skip instead of inventing ``pytest``/``vitest``/``php -l``.

Sources, in order:
1. ``.tokensafe/oumv.json`` ``commands.<kind>`` (repo copy, authoritative copy
   outside the repo winning per key); legacy ``build.command`` is still read.
2. ``.tokensafe/verify.json`` ``command`` (test only, the pre-existing override).
3. The project's own declaration: ``package.json`` scripts (run through the
   lockfile's package manager so flags/env/``pretest`` survive), a ``Makefile``
   target, ``composer.json`` scripts, ``pom.xml``/``build.gradle`` wrappers,
   tox/nox/hatch/poetry/uv and the project venv, ``go.mod``, ``Cargo.toml``,
   or a .NET solution/project.

The returned command is executed as the project itself would run it: the
package manager, not the runner binary, unless the declared script is literally
``<runner> run``.
"""

from __future__ import annotations

import glob
import json
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence

TEST = "test"
BUILD = "build"
KINDS = (TEST, BUILD)

_MODULE_PROBE_CACHE: Dict[tuple, bool] = {}

# Script bodies that name nothing but the runner itself; only these may be run
# as the local binary (the pnpm-with-root-owned-store fix must keep working).
_BARE_RUNNER_SCRIPTS = {
    "vitest": ("vitest",),
    "vitest run": ("vitest", "run"),
    "jest": ("jest",),
    "mocha": ("mocha",),
    "ava": ("ava",),
}
_LOCAL_RUNNERS = ("vitest", "jest", "mocha", "ava")


@dataclass(frozen=True)
class ResolvedCommand:
    """``argv=None`` means "the project declared nothing usable"."""

    argv: Optional[List[str]]
    source: str  # policy | project | override | none
    note: str = ""

    @property
    def display(self) -> str:
        return shlex.join(self.argv) if self.argv else ""

    def __bool__(self) -> bool:
        return bool(self.argv)


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _argv_of(value: Any) -> Optional[List[str]]:
    if isinstance(value, list):
        argv = [str(item) for item in value if str(item).strip()]
        return argv or None
    if isinstance(value, str) and value.strip():
        try:
            argv = shlex.split(value)
        except ValueError:
            return None
        return argv or None
    return None


def _policy_commands(workspace: str) -> Dict[str, Any]:
    try:
        from tokensafe.oumv_home import read_policy

        policy = read_policy(workspace)
    except Exception:
        return {}
    commands = policy.get("commands")
    return commands if isinstance(commands, dict) else {}


def _policy_command(workspace: str, kind: str) -> Optional[List[str]]:
    """``commands.<kind>`` from the merged policy; legacy ``build.command`` too."""
    try:
        from tokensafe.oumv_home import read_policy

        policy = read_policy(workspace)
    except Exception:
        return None
    commands = policy.get("commands")
    if isinstance(commands, dict):
        argv = _argv_of(commands.get(kind))
        if argv:
            return argv
        if kind == TEST:
            # `commands.verify` is the natural name for "what runs after an edit".
            argv = _argv_of(commands.get("verify"))
            if argv:
                return argv
    if kind == BUILD:
        build = policy.get("build")
        if isinstance(build, dict):
            return _argv_of(build.get("command"))
    return None


def _verify_json_command(workspace: str) -> Optional[List[str]]:
    path = os.path.join(workspace, ".tokensafe", "verify.json")
    if not os.path.isfile(path):
        return None
    return _argv_of(_read_json(path).get("command"))


def _make_targets(workspace: str) -> List[str]:
    path = os.path.join(workspace, "Makefile")
    if not os.path.isfile(path):
        path = os.path.join(workspace, "makefile")
    if not os.path.isfile(path):
        return []
    targets: List[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith(("\t", "#")) or ":" not in line:
                    continue
                name = line.split(":", 1)[0].strip()
                if name and not name.startswith(".") and "=" not in name and " " not in name:
                    targets.append(name)
    except OSError:
        return []
    return targets


def _make_command(workspace: str, kind: str) -> Optional[List[str]]:
    if kind in _make_targets(workspace) and shutil.which("make"):
        return ["make", kind]
    return None


def _js_manager(workspace: str) -> str:
    """Detect the JS package manager, walking up monorepo parents to `.git`."""
    cur = os.path.abspath(workspace)
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        for marker, manager in (
            ("bun.lock", "bun"),
            ("bun.lockb", "bun"),
            ("pnpm-lock.yaml", "pnpm"),
            ("yarn.lock", "yarn"),
            ("package-lock.json", "npm"),
            ("npm-shrinkwrap.json", "npm"),
        ):
            if os.path.isfile(os.path.join(cur, marker)):
                return manager
        if os.path.exists(os.path.join(cur, ".git")):
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return "npm"


def _js_manager_argv(manager: str, kind: str) -> List[str]:
    if kind == TEST:
        if manager == "npm":
            return ["npm", "test", "--silent"]
        if manager in ("pnpm", "yarn"):
            # `pnpm test`/`yarn test` are the project's own aliases; `run` is
            # only needed for a non-default script name.
            return [manager, "test"]
        return [manager, "run", "test"]
    return [manager, "run", "build"]


def _local_runner(workspace: str, script: str) -> Optional[List[str]]:
    rest = _BARE_RUNNER_SCRIPTS.get(script.strip())
    if not rest:
        return None
    runner = rest[0]
    candidate = os.path.join(workspace, "node_modules", ".bin", runner)
    if not os.path.isfile(candidate):
        return None
    return [candidate, *rest[1:]]


def _js_command(workspace: str, kind: str, script: str) -> ResolvedCommand:
    local = _local_runner(workspace, script)
    if local:
        return ResolvedCommand(local, "project", f"package.json scripts.{kind}")
    manager = _js_manager(workspace)
    if not shutil.which(manager):
        return ResolvedCommand(
            None,
            "project",
            f"package.json declares scripts.{kind}, but the package manager '{manager}' is not on PATH",
        )
    return ResolvedCommand(_js_manager_argv(manager, kind), "project", f"package.json scripts.{kind}")


def _python_interpreter(workspace: str) -> str:
    for rel in (
        os.path.join(".venv", "bin", "python"),
        os.path.join("venv", "bin", "python"),
        os.path.join(".venv", "Scripts", "python.exe"),
        os.path.join("venv", "Scripts", "python.exe"),
    ):
        candidate = os.path.join(workspace, rel)
        if os.path.isfile(candidate):
            return candidate
    return "python3"


def _dir_has_python_file(root: str, limit: int = 500) -> bool:
    """Whether a test directory holds a Python test file, not just `__pycache__`."""
    seen = 0
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "node_modules", ".git", ".venv", "venv")]
        for name in names:
            if name.endswith(".py") and name != "__init__.py":
                return True
            seen += 1
            if seen >= limit:
                return False
    return False


def _python_declared(workspace: str) -> bool:
    for marker in ("pytest.ini", "tox.ini", "pyproject.toml", "setup.cfg", "conftest.py", "setup.py"):
        if os.path.exists(os.path.join(workspace, marker)):
            return True
    # A `tests/` directory alone is not a declaration: a folder of repos can
    # hold a `tests/` with only `__pycache__` in it. The suite is declared when
    # that directory actually contains Python test files.
    for test_dir in ("tests", "test"):
        root = os.path.join(workspace, test_dir)
        if os.path.isdir(root) and _dir_has_python_file(root):
            return True
    return False


def _pyproject_text(workspace: str) -> str:
    try:
        with open(os.path.join(workspace, "pyproject.toml"), "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(400_000)
    except OSError:
        return ""


def _python_module_available(interpreter: str, module: str) -> bool:
    """Whether `interpreter -c 'import <module>'` succeeds (cached)."""
    key = (interpreter, module)
    if key in _MODULE_PROBE_CACHE:
        return _MODULE_PROBE_CACHE[key]
    try:
        completed = subprocess.run(
            [interpreter, "-c", f"import {module}"],
            capture_output=True, timeout=3,
        )
        available = completed.returncode == 0
    except Exception:
        available = False
    _MODULE_PROBE_CACHE[key] = available
    return available


def _pytest_declared(workspace: str, text: str) -> bool:
    if os.path.isfile(os.path.join(workspace, "pytest.ini")):
        return True
    if os.path.isfile(os.path.join(workspace, "conftest.py")):
        return True
    if "[tool.pytest" in text or "[pytest]" in text:
        return True
    lowered = text.lower()
    return "pytest" in lowered and ("dependencies" in lowered or "requirements" in lowered)


def _python_tests_use_unittest(workspace: str) -> bool:
    """Any `tests/*.py` importing unittest — the project's declared framework."""
    tests_dir = os.path.join(workspace, "tests")
    if not os.path.isdir(tests_dir):
        return False
    seen = 0
    try:
        for name in sorted(os.listdir(tests_dir)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(tests_dir, name)
            if not os.path.isfile(path):
                continue
            seen += 1
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    body = handle.read(120_000)
            except OSError:
                continue
            if "import unittest" in body or "from unittest" in body:
                return True
            if seen >= 24:
                break
    except OSError:
        return False
    return False


def _python_test(workspace: str) -> Optional[ResolvedCommand]:
    if not _python_declared(workspace):
        return None
    text = _pyproject_text(workspace)
    if os.path.isfile(os.path.join(workspace, "tox.ini")) and shutil.which("tox"):
        return ResolvedCommand(["tox"], "project", "tox.ini")
    if os.path.isfile(os.path.join(workspace, "noxfile.py")) and shutil.which("nox"):
        return ResolvedCommand(["nox"], "project", "noxfile.py")
    if "[tool.hatch" in text and shutil.which("hatch"):
        return ResolvedCommand(["hatch", "run", "test"], "project", "pyproject.toml [tool.hatch]")
    poetry_declared = os.path.isfile(os.path.join(workspace, "poetry.lock")) or "[tool.poetry]" in text
    if poetry_declared and shutil.which("poetry"):
        return ResolvedCommand(["poetry", "run", "pytest", "-q"], "project", "pyproject.toml [tool.poetry]")
    if os.path.isfile(os.path.join(workspace, "uv.lock")) and shutil.which("uv"):
        return ResolvedCommand(["uv", "run", "pytest", "-q"], "project", "uv.lock")
    interpreter = _python_interpreter(workspace)
    declares_pytest = _pytest_declared(workspace, text)
    if declares_pytest:
        if _python_module_available(interpreter, "pytest"):
            return ResolvedCommand([interpreter, "-m", "pytest", "-q"], "project", interpreter)
        if not _python_tests_use_unittest(workspace):
            return ResolvedCommand(
                None, "project",
                "pytest is declared but not installed for the project interpreter",
            )
    if _python_tests_use_unittest(workspace):
        # The project's own CI runs unittest; do not silently switch it to a
        # pytest that may not even be installed (the 5.10.11 resolver did).
        if os.path.isdir(os.path.join(workspace, "tests")):
            # Keep the project root as top-level so `tests.*` imports resolve;
            # bare `discover tests` makes the test dir the top-level.
            argv = [interpreter, "-m", "unittest", "discover", "-q", "-s", "tests", "-t", "."]
        else:
            argv = [interpreter, "-m", "unittest", "discover"]
        return ResolvedCommand(
            argv,
            "project",
            "tests/ import unittest",
        )
    if _python_module_available(interpreter, "pytest"):
        return ResolvedCommand([interpreter, "-m", "pytest", "-q"], "project", interpreter)
    return ResolvedCommand(
        None, "project",
        "Python tests found, but neither pytest nor a unittest suite is declared",
    )


def _go_test_packages(workspace: str, files: Optional[Sequence[str]]) -> List[str]:
    packages: List[str] = []
    for rel in files or []:
        abs_path = os.path.abspath(os.path.join(workspace, rel))
        relative = os.path.relpath(abs_path, workspace).replace("\\", "/")
        if relative.startswith(".."):
            continue
        # A package is a directory with Go files: `go test ./docs` fails without any,
        # and so does the directory whose last Go file this edit deleted.
        folder = os.path.dirname(abs_path)
        if not relative.endswith(".go") or (
                os.path.isdir(folder) and not glob.glob(os.path.join(glob.escape(folder), "*.go"))):
            continue
        package = os.path.dirname(relative) or "."
        package = "." if package == "." else "./" + package
        if package not in packages:
            packages.append(package)
    return packages


_JS_TEST_SUFFIXES = (
    ".test.js", ".test.jsx", ".test.ts", ".test.tsx", ".test.mjs", ".test.cjs", ".test.mts", ".test.cts",
    ".spec.js", ".spec.jsx", ".spec.ts", ".spec.tsx", ".spec.mjs", ".spec.cjs", ".spec.mts", ".spec.cts",
)
_TEST_DIR_PARTS = ("__tests__", "tests", "test", "spec", "specs")
_IMPACT_NODE_LIMIT = 500


def _is_test_path(rel: str) -> bool:
    """Whether a repo-relative path is a test file by name or directory."""
    rel = str(rel or "").replace("\\", "/")
    name = os.path.basename(rel)
    if name.endswith(_JS_TEST_SUFFIXES):
        return True
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    if not name.endswith((".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".go", ".rs", ".java", ".kt", ".php", ".cs", ".rb", ".swift")):
        return False
    parts = rel.split("/")[:-1]
    return any(part in _TEST_DIR_PARTS for part in parts)

def _rel_under(workspace: str, path: str) -> Optional[str]:
    abs_path = os.path.abspath(os.path.join(workspace, str(path)))
    rel = os.path.relpath(abs_path, workspace).replace("\\", "/")
    return None if rel.startswith("..") else rel


def select_impact_tests(
    workspace: str, files: Optional[Sequence[str]]
) -> "tuple[List[str], str]":
    """Test files that reach an edited file through the cached import graph.

    Walks importers breadth-first (``src/a.py`` <- ``src/b.py`` <-
    ``tests/test_b.py`` counts) and keeps the ones that are tests; an edited
    test file is kept as-is. Returns ``(targets, note)`` where ``note`` is
    ``graph-cold`` when no warm graph/index exists, ``no-impact-tests`` when the
    graph answered with nothing, or ``""``.

    An empty answer is never a licence to run fewer tests: the caller falls back
    to its own mapping, so a cold or thin graph costs accuracy, not coverage.
    """
    ws = os.path.abspath(workspace or ".")
    edited: List[str] = []
    for f in files or []:
        rel = _rel_under(ws, f)
        if rel and rel not in edited:
            edited.append(rel)
    if not edited:
        return [], "no-files"
    try:
        from tokensafe.graph_engine import GraphEngine

        graph = GraphEngine.get_cached(ws)
    except Exception:
        graph = None
    if graph is None:
        return [], "graph-cold"
    rev_edges = getattr(graph, "rev_edges", {}) or {}
    targets: List[str] = []
    visited: set = set()
    queue: List[str] = list(edited)
    while queue and len(visited) < _IMPACT_NODE_LIMIT:
        rel = queue.pop(0)
        if rel in visited:
            continue
        visited.add(rel)
        if _is_test_path(rel):
            if rel not in targets:
                targets.append(rel)
            continue
        for node in rev_edges.get(f"file:{rel}", set()) or set():
            node = str(node)
            if not node.startswith("file:"):
                continue
            importer = node[5:]
            if importer and importer not in visited:
                queue.append(importer)
    return targets, ("" if targets else "no-impact-tests")


def _composer_command(workspace: str, kind: str) -> Optional[ResolvedCommand]:
    path = os.path.join(workspace, "composer.json")
    if not os.path.isfile(path):
        return None
    scripts = _read_json(path).get("scripts")
    if not isinstance(scripts, dict) or kind not in scripts:
        return None
    if not shutil.which("composer"):
        return ResolvedCommand(None, "project", f"composer.json declares scripts.{kind}, but 'composer' is not on PATH")
    return ResolvedCommand(["composer", "run-script", kind], "project", f"composer.json scripts.{kind}")


def _java_command(workspace: str, kind: str) -> Optional[ResolvedCommand]:
    task = "test" if kind == TEST else "package"
    if os.path.isfile(os.path.join(workspace, "pom.xml")):
        wrapper = os.path.join(workspace, "mvnw")
        if os.path.isfile(wrapper) and os.access(wrapper, os.X_OK):
            return ResolvedCommand([wrapper, "-q", task], "project", "pom.xml + mvnw")
        if shutil.which("mvn"):
            return ResolvedCommand(["mvn", "-q", task], "project", "pom.xml")
        return ResolvedCommand(None, "project", "pom.xml exists, but neither ./mvnw nor 'mvn' is available")
    for name in ("build.gradle", "build.gradle.kts"):
        if os.path.isfile(os.path.join(workspace, name)):
            wrapper = os.path.join(workspace, "gradlew")
            if os.path.isfile(wrapper) and os.access(wrapper, os.X_OK):
                return ResolvedCommand([wrapper, task], "project", f"{name} + gradlew")
            if shutil.which("gradle"):
                return ResolvedCommand(["gradle", task], "project", name)
            return ResolvedCommand(None, "project", f"{name} exists, but neither ./gradlew nor 'gradle' is available")
    return None


def _dotnet_command(workspace: str, kind: str) -> Optional[ResolvedCommand]:
    solutions = sorted(glob.glob(os.path.join(workspace, "*.sln")))
    projects = sorted(glob.glob(os.path.join(workspace, "*.csproj"))) or sorted(
        glob.glob(os.path.join(workspace, "*", "*.csproj"))
    )
    if not solutions and not projects:
        return None
    if not shutil.which("dotnet"):
        return ResolvedCommand(None, "project", "a .NET solution/project exists, but 'dotnet' is not on PATH")
    return ResolvedCommand(["dotnet", kind], "project", "*.sln/*.csproj")


_PROJECT_MARKERS = (
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini",
    "noxfile.py", "conftest.py", "go.mod", "Cargo.toml", "composer.json", "pom.xml",
    "build.gradle", "build.gradle.kts", "Makefile", "makefile", "uv.lock", "poetry.lock",
    "project.godot",
)


def _has_project_marker(directory: str) -> bool:
    for marker in _PROJECT_MARKERS:
        if os.path.isfile(os.path.join(directory, marker)):
            return True
    try:
        return any(
            name.endswith((".sln", ".csproj")) and os.path.isfile(os.path.join(directory, name))
            for name in os.listdir(directory)
        )
    except OSError:
        return False


def _nearest_project_root(workspace: str, abs_path: str) -> Optional[str]:
    """The closest strict descendant of ``workspace`` holding a project manifest."""
    ws_norm = os.path.normcase(workspace)
    current = os.path.dirname(abs_path)
    while True:
        if os.path.normcase(current) != ws_norm and not current.startswith(workspace + os.sep):
            return None
        if os.path.normcase(current) == ws_norm:
            return None
        if _has_project_marker(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def project_roots(workspace: str, files: Optional[Sequence[str]] = None) -> List[str]:
    """Distinct sub-projects the edited files belong to (each file's nearest manifest dir).

    Empty when every file lies in the workspace root's own project (or under no
    manifest at all); more than one when the edit spans projects.
    """
    ws = os.path.abspath(workspace or ".")
    roots: List[str] = []
    for f in files or []:
        if not str(f).strip():
            continue
        abs_path = os.path.abspath(os.path.join(ws, str(f)))
        rel = os.path.relpath(abs_path, ws)
        if rel.startswith(".."):
            continue
        root = _nearest_project_root(ws, abs_path)
        if root and root not in roots:
            roots.append(root)
    return roots


def _files_relative_to(workspace: str, target_dir: str, files: Optional[Sequence[str]]) -> List[str]:
    out: List[str] = []
    for f in files or []:
        abs_path = os.path.abspath(os.path.join(workspace, str(f)))
        rel = os.path.relpath(abs_path, target_dir).replace("\\", "/")
        out.append(rel if not rel.startswith("..") else str(f))
    return out


def resolve_for_files(
    workspace: str, kind: str = TEST, files: Optional[Sequence[str]] = None
) -> 'tuple[ResolvedCommand, str, List[str]]':
    """``resolve()`` scoped to the project the edited files belong to.

    A workspace can be a folder of repos or a monorepo. Resolving only at its
    root ran one project's suite for an edit in another project (a Python root
    collected every repo's tests for a `site/scripts/*.mjs` edit). Policy and
    `.tokensafe/verify.json` at the workspace root still win — they are an
    explicit workspace decision — and the edited files' own project (nearest
    ancestor with a manifest, walking up to the workspace for a monorepo root
    that declares the suite) supplies the rest. Returns
    ``(resolved, scope_dir, files_relative_to_scope_dir)``; ``scope_dir`` is
    both where tests map from and where the command must run.
    """
    ws = os.path.abspath(workspace or ".")
    originals = [str(f) for f in (files or [])]
    ws_resolved = resolve(ws, kind, files=files)
    if ws_resolved.argv is not None and ws_resolved.source in ("policy", "override"):
        return ws_resolved, ws, originals
    roots = project_roots(ws, files)
    if len(roots) != 1:
        # No sub-project (the workspace root is the project), or the edit spans
        # several projects: only a workspace-level declaration covers it all.
        return ws_resolved, ws, originals
    chain: List[str] = []
    current = roots[0]
    while True:
        chain.append(current)
        if os.path.normcase(current) == os.path.normcase(ws):
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    first: Optional['tuple[ResolvedCommand, str, List[str]]'] = None
    for cand in chain:
        if os.path.normcase(cand) == os.path.normcase(ws):
            resolved, rel_files = ws_resolved, originals
        else:
            rel_files = _files_relative_to(ws, cand, files)
            resolved = resolve(cand, kind, files=rel_files)
        if first is None:
            first = (resolved, cand, rel_files)
        if resolved.argv is not None:
            return resolved, cand, rel_files
    assert first is not None
    return first


_VERIFY_SCRIPT_WORDS = ("check", "lint", "typecheck", "type-check", "verify", "validate", "test")


def package_verify_candidates(workspace: str, limit: int = 6) -> List[str]:
    """package.json scripts that look like checks, when no `test` script exists.

    A site with `i18n:check`, `design:check` and `build` but no `test` script is
    not a project without verification: the resolver used to answer only "no
    declared test command found; set commands.test", hiding the scripts the
    project does declare. Names are matched on their words, `test`/`check`
    first, so the hint stays short.
    """
    package = _read_json(os.path.join(workspace, "package.json"))
    scripts = package.get("scripts")
    if not isinstance(scripts, dict):
        return []
    names = [
        str(name) for name, body in scripts.items()
        if isinstance(name, str) and isinstance(body, str) and body.strip()
        and "no test specified" not in body
    ]
    ranked: List[str] = []
    for word in _VERIFY_SCRIPT_WORDS:
        for name in names:
            words = name.lower().replace(":", " ").replace("-", " ").replace("_", " ").split()
            if name not in ranked and any(w == word or w.startswith(word) for w in words):
                ranked.append(name)
            if len(ranked) >= limit:
                return ranked
    return ranked


def resolve(workspace: str, kind: str = TEST, files: Optional[Sequence[str]] = None) -> ResolvedCommand:
    """The project's declared command for ``kind``, or an honest "nothing declared"."""
    if kind not in KINDS:
        raise ValueError(f"unknown command kind '{kind}'")
    ws = os.path.abspath(workspace or ".")

    argv = _policy_command(ws, kind)
    if argv:
        _key = kind if _argv_of((_policy_commands(ws) or {}).get(kind)) else "verify"
        return ResolvedCommand(argv, "policy", f".tokensafe/oumv.json commands.{_key}")

    if kind == TEST:
        argv = _verify_json_command(ws)
        if argv:
            return ResolvedCommand(argv, "override", ".tokensafe/verify.json")

    package = _read_json(os.path.join(ws, "package.json"))
    scripts = package.get("scripts")
    if isinstance(scripts, dict):
        script = scripts.get(kind)
        # `npm init` writes a `test` that only fails: nobody declared a suite.
        if isinstance(script, str) and script.strip() and "no test specified" not in script:
            resolved = _js_command(ws, kind, script)
            if resolved.argv or resolved.note:
                if kind == TEST and files and resolved.argv:
                    targets, _graph_note = select_impact_tests(ws, files)
                    _prefix = (resolved.note + "; ") if resolved.note else ""
                    if targets:
                        # `npm test`/`pnpm test` only forward args after `--`;
                        # yarn, bun and a local runner take them directly.
                        _head = os.path.basename(resolved.argv[0])
                        _extra = (["--"] + targets) if _head in ("npm", "pnpm") else list(targets)
                        return ResolvedCommand(
                            list(resolved.argv) + _extra,
                            resolved.source,
                            _prefix + "tests selected by the import graph",
                        )
                    return ResolvedCommand(
                        resolved.argv,
                        resolved.source,
                        _prefix + "no-impact-tests",
                    )
                return resolved

    make = _make_command(ws, kind)
    if make:
        return ResolvedCommand(make, "project", f"Makefile target '{kind}'")

    composer = _composer_command(ws, kind)
    if composer:
        return composer

    java = _java_command(ws, kind)
    if java:
        return java

    if kind == TEST:
        python = _python_test(ws)
        if python is not None:
            return python

    if os.path.isfile(os.path.join(ws, "go.mod")):
        if not shutil.which("go"):
            return ResolvedCommand(None, "project", "go.mod exists, but 'go' is not on PATH")
        if kind == TEST:
            return ResolvedCommand(["go", "test"] + (_go_test_packages(ws, files) or ["./..."]), "project", "go.mod")
        return ResolvedCommand(["go", "build", "./..."], "project", "go.mod")

    if os.path.isfile(os.path.join(ws, "Cargo.toml")):
        if not shutil.which("cargo"):
            return ResolvedCommand(None, "project", "Cargo.toml exists, but 'cargo' is not on PATH")
        if kind == TEST:
            return ResolvedCommand(["cargo", "test", "--quiet"], "project", "Cargo.toml")
        return ResolvedCommand(["cargo", "build", "--quiet"], "project", "Cargo.toml")

    dotnet = _dotnet_command(ws, kind)
    if dotnet:
        return dotnet

    if kind == TEST and os.path.isfile(os.path.join(ws, "project.godot")):
        godot_bin = shutil.which("godot") or shutil.which("godot4")
        if not godot_bin:
            return ResolvedCommand(None, "project", "project.godot exists, but 'godot' is not on PATH")
        return ResolvedCommand(
            [os.path.basename(godot_bin), "--headless", "--path", ".", "--quit"],
            "project",
            "project.godot",
        )

    note = f"no declared test command found; set commands.{kind} in .tokensafe/oumv.json"
    if kind == TEST:
        candidates = package_verify_candidates(ws)
        if candidates:
            manager = _js_manager(ws)
            note += (
                f". package.json declares no 'test' script, but has check scripts: "
                + ", ".join(candidates)
                + f" (e.g. verify='{manager} run {candidates[0]}')"
            )
    return ResolvedCommand(None, "none", note)
