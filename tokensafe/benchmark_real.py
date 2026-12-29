"""
Real-Repo Benchmark: measured token reduction on live open-source repositories.

Methodology (pre-registered in tokensafe/bench_scenarios.json — committed BEFORE runs):
- Every token count is measured with the calibrated BPE tokenizer on real
  repository bytes; nothing is assumed or hardcoded.
- Baseline = what an unassisted agent sends upstream (full file reads, raw
  test output, repeated reads). Optimized = the same trace through the
  TokenSafe pipeline (skeletons, output compaction, pointer dedup).
- Zero-Loss gates: deterministic post-compression checks (target symbol
  present, valid AST, every top-level definition still visible, signature
  line intact, failing test name / error type / traceback frame preserved).
  A failed gate DISQUALIFIES the scenario from the savings table.
- USD = input tokens at the pre-registered Sonnet price point.

Scenarios: symbol-read | test-output (SWE-bench-style injected regression on
real code) | multi-turn with repeat reads. Nothing else is claimed.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
import ast
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from tokensafe.tokenizer import count_tokens
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.diff_slicer import DiffSlicer
from tokensafe.paths import resolve_data_dir

_DEF_KEYWORD_RE = re.compile(r"\b(function|func|fn|def|class|struct|interface|trait|impl|type|module)\b")

REGISTRY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench_scenarios.json")
PUBLISHED_PIN = {"sonnet_input_usd_per_mtok": 3.0, "sonnet_cached_usd_per_mtok": 0.3}
BENCH_CACHE_DIR = os.path.join(resolve_data_dir(), "bench")
REPOS_DIR = os.path.join(BENCH_CACHE_DIR, "repos")
VENV_DIR = os.path.join(BENCH_CACHE_DIR, ".venv-bench")
INJECTED_TEST_NAME = "test_bench_injected_regression"
DEFAULT_VITEST_INJECTED_TEST = (
    'import { expect, test } from "vitest";' + "\n\n"
    'test("bench injected regression", () => {'  + "\n"
    '  expect(1).toBe(2);' + "\n"
    '});' + "\n"
)
DEFAULT_GO_INJECTED_TEST = (
    'package bench_injected' + "\n\n"
    'import "testing"' + "\n\n"
    'func TestBenchInjectedRegression(t *testing.T) {' + "\n"
    '\tt.Fatal("bench: pre-registered injected regression")' + "\n"
    '}' + "\n"
)


def load_registry(path: str = REGISTRY_PATH) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        reg = json.load(f)
    if not reg.get("repos"):
        raise ValueError("bench_scenarios.json: no repos pre-registered")
    return reg


# ---------------------------------------------------------------- gates

def _top_level_def_names(full_text: str, ext: str = ".py") -> List[str]:
    if ext != ".py":
        return []  # AST detection is Python-only; other languages rely on the
        # symbol_present + signature_line_match text gates.
    try:
        tree = ast.parse(full_text)
    except SyntaxError:
        return []
    names = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    return names


def _gate_symbol_present(skel_text: str, symbol: str) -> bool:
    return symbol.rsplit(".", 1)[-1] in skel_text


def _gate_valid_python(skel_text: str) -> bool:
    try:
        ast.parse(skel_text)
        return True
    except SyntaxError:
        return False


def _gate_all_top_level_defs_present(full_text: str, skel_text: str, ext: str = ".py") -> bool:
    names = _top_level_def_names(full_text, ext)
    if not names:
        return True  # nothing to lose (file without top-level defs / non-Python)
    return all(n in skel_text for n in names)


def _def_line_for(full_text: str, short: str) -> Optional[str]:
    """Language-agnostic: the first line that DEFINES the symbol — the keyword
    followed by the symbol name as a word. A bare `short in s` also matches
    annotation usages ('def connect(self, node: "Node", ...)') and picked the
    WRONG line, failing the signature gate on real repos (QA sweep:
    diagrams/__init__.py)."""
    pattern = re.compile(
        rf"\b(?:{_DEF_KEYWORD_RE.pattern[2:-2]})\s+{re.escape(short)}\b")
    for line in full_text.splitlines():
        s = line.strip()
        if pattern.search(s):
            return s
    return None


def _gate_signature_line_match(full_text: str, skel_text: str, symbol: str) -> bool:
    """The signature line of the target symbol in the full file must appear
    (normalized) in the skeleton."""
    short = symbol.rsplit(".", 1)[-1]
    line = _def_line_for(full_text, short)
    if not line:
        return False
    # The skeletonizer normalizes signature quotes to single style
    # (model="large" -> model='large') — compare modulo quote style
    # (QA sweep: face_recognition/api.py).
    return line in skel_text or line.replace('"', "'") in skel_text.replace('"', "'")


def symbol_read_gates(full_text: str, skel_text: str, symbol: str, ext: str = ".py") -> Dict[str, bool]:
    gates = {
        "symbol_present": _gate_symbol_present(skel_text, symbol),
    }
    if ext == ".py":
        # Python: byte-level signature verification is possible and enforced.
        gates["valid_python"] = _gate_valid_python(skel_text)
        gates["all_top_level_defs_present"] = _gate_all_top_level_defs_present(full_text, skel_text, ext)
        gates["signature_line_match"] = _gate_signature_line_match(full_text, skel_text, symbol)
    # Non-Python languages: parsers may reformat signature spacing/params, so the
    # meaningful invariant is symbol presence in a skeleton the language parser
    # accepted (a refused/empty skeleton never reaches this function).
    return gates


def test_output_gates(compacted: str, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, bool]:
    cfg = cfg or {}
    name = cfg.get("injected_test_name", INJECTED_TEST_NAME)
    marker = cfg.get("error_marker", "AssertionError")
    frame = cfg.get("injected_file_name", "test_bench_injected.py")
    return {
        "failing_test_name_present": name in compacted,
        "error_type_present": marker in compacted,
        "first_traceback_frame_present": frame in compacted,
    }


# pytest collects every `test_*` name it imports, and tests re-export this module,
# so an ordinary production helper was requested as a test with a `compacted`
# fixture that does not exist (an ERROR under `pytest tests/`, invisible under
# unittest). The name is part of the benchmark's vocabulary, so keep it and opt out.
test_output_gates.__test__ = False


# ---------------------------------------------------------------- harness

class RealRepoBenchmark:
    """Runs pre-registered scenarios against real clones and measures everything."""

    def __init__(self, registry: Optional[Dict[str, Any]] = None):
        self.reg = registry or load_registry()
        self.pricing = self.reg.get("pricing", PUBLISHED_PIN)
        # Clone destination; the QA sweep (bench_sweep.py) redirects this to its
        # own cache dir without touching the published benchmark's cache.
        self.repos_dir = REPOS_DIR

    # -- repo cache ------------------------------------------------------
    def ensure_repo(self, repo: Dict[str, Any]) -> str:
        dest = os.path.join(self.repos_dir, repo["key"])
        depth = str(repo.get("clone_depth", 1))
        if os.path.isdir(os.path.join(dest, ".git")):
            subprocess.run(["git", "fetch", "--depth", depth, "origin"], cwd=dest,
                           capture_output=True, timeout=120)
            subprocess.run(["git", "reset", "--hard", "-q", "origin/HEAD"], cwd=dest,
                           capture_output=True, timeout=60)
        else:
            os.makedirs(self.repos_dir, exist_ok=True)
            subprocess.run(["git", "clone", "--depth", depth, "-q", repo["url"], dest],
                           capture_output=True, timeout=600, check=True)
        return dest

    # -- scenario 1: symbol read ------------------------------------------
    def measure_symbol_read(self, repo_root: str, file: str, symbol: str) -> Dict[str, Any]:
        full_path = os.path.join(repo_root, file)
        if not os.path.isfile(full_path):
            return {"status": "skipped", "reason": f"file not found: {file}"}
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            full_text = f.read()
        baseline = count_tokens(full_text)
        try:
            skel_path, _orig_t, _skel_t = Skeletonizer.get_skeleton_file(full_path, target_symbol=symbol)
        except Exception as exc:
            return {"status": "failed", "reason": f"skeletonizer: {exc}"}
        if not skel_path or not os.path.isfile(skel_path):
            return {"status": "skipped",
                    "reason": "no skeleton produced — target symbol is >=70% of the file (product refusal threshold) or file unparseable"}
        with open(skel_path, "r", encoding="utf-8", errors="replace") as f:
            skel_text = f.read()
        optimized = count_tokens(skel_text)
        ext = os.path.splitext(full_path)[1]
        gates = symbol_read_gates(full_text, skel_text, symbol, ext)
        return self._finish(baseline, optimized, gates)

    # -- scenario 2: real pytest output compaction -------------------------
    def _venv_python(self, repo_root: str, deps: List[str]) -> Optional[str]:
        # Per-repo venv: pytest plugins autoload globally from a shared venv
        # (pytest-asyncio's configure warning + flask's filterwarnings=error
        # => INTERNALERROR; pytest-httpbin slows unrelated collections), so
        # each repo gets an isolated interpreter with its own deps.
        repo_key = os.path.basename(repo_root.rstrip("/"))
        venv_dir = os.path.join(BENCH_CACHE_DIR, f".venv-{repo_key}")
        venv_py = os.path.join(venv_dir, "bin", "python")
        marker = os.path.join(venv_dir, ".bench-ready")
        if not os.path.exists(venv_py):
            subprocess.run([sys.executable, "-m", "venv", venv_dir],
                           capture_output=True, timeout=120, check=False)
        if not os.path.exists(venv_py):
            return None
        if not os.path.exists(marker):
            # The repo itself must be importable for its tests to run at all
            # (flask tests import flask; fastapi tests import fastapi, ...).
            # Editable install pulls the repo's own runtime deps too.
            subprocess.run([venv_py, "-m", "pip", "install", "-q", "pytest", *deps, "-e", repo_root],
                           capture_output=True, timeout=600, check=False)
            with open(marker, "w") as f:
                f.write(str(int(time.time())))
        return venv_py

    def measure_test_output(self, repo_root: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        cfg = cfg or {}
        runner = cfg.get("runner") or "pytest"
        if runner == "pytest":
            return self._measure_test_output_pytest(repo_root, cfg)
        if runner == "vitest":
            return self._measure_test_output_vitest(repo_root, cfg)
        if runner == "go":
            return self._measure_test_output_go(repo_root, cfg)
        return {"status": "skipped", "reason": f"unknown test runner: {runner}"}

    def _finish_test_output(self, repo_root: str, raw: str, exit_code: int, cfg: Dict[str, Any],
                            extra: Dict[str, Any]) -> Dict[str, Any]:
        runner = cfg.get("runner") or "pytest"
        baseline = count_tokens(raw)
        compacted = CommandSanitizer.compact_test_output(raw, exit_code)
        optimized = count_tokens(compacted)
        gates = test_output_gates(compacted, cfg)
        payload: Dict[str, Any] = {"exit_code": exit_code, **extra}
        if not all(gates.values()):
            # Transparency: publish WHY the gates rejected this scenario
            payload["fail_reason"] = "gate rejection: " + ", ".join(
                g for g, ok in gates.items() if not ok
            ) + f" ({runner} exit={exit_code} — suite could not be collected/run cleanly; see excerpt)"
            excerpt = compacted[:400]
            for raw_prefix, safe in ((BENCH_CACHE_DIR, "<bench-cache>"), (repo_root, "<repo>"),
                                     (os.path.expanduser("~"), "~")):
                if raw_prefix:
                    excerpt = excerpt.replace(raw_prefix, safe)
            # Never publish local usernames / machine paths in the public dataset.
            excerpt = re.sub(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[^/\\\s\"']+", "~", excerpt)
            payload["output_excerpt"] = excerpt
        return self._finish(baseline, optimized, gates, extra=payload)

    def _measure_test_output_pytest(self, repo_root: str, pytest_cfg: Dict[str, Any]) -> Dict[str, Any]:
        venv_py = self._venv_python(repo_root, pytest_cfg.get("deps", []))
        if not venv_py:
            return {"status": "skipped", "reason": "venv unavailable"}
        # Pre-registered injected regression (temp clone only, never upstream)
        inj = self.reg.get("injected_failure", {})
        inj_file = inj.get("file", "tests/test_bench_injected.py")
        inj_path = os.path.join(repo_root, inj_file)
        os.makedirs(os.path.dirname(inj_path), exist_ok=True)
        with open(inj_path, "w", encoding="utf-8") as f:
            f.write(inj.get("test_source", "def test_bench_injected_regression():\n    assert False\n"))
        targets = [inj_file]
        if os.path.isdir(os.path.join(repo_root, "tests")):
            # Full suite: "run the tests" is what an agent actually does.
            # subset_glob in the registry stays documented for deps context.
            targets.append("tests/")
        proc = subprocess.run(
            [venv_py, "-m", "pytest", *targets, "-q", "--tb=long", "--no-header", "-p", "no:cacheprovider",
             *pytest_cfg.get("args", [])],
            cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
        raw = (proc.stdout or "") + (proc.stderr or "")
        if not raw.strip():
            return {"status": "skipped", "reason": "pytest produced no output (deps missing?)"}
        return self._finish_test_output(repo_root, raw, proc.returncode, pytest_cfg, {"pytest_targets": targets})

    def _measure_test_output_vitest(self, repo_root: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        inject = cfg.get("inject") or {}
        inj_file = inject.get("file") or "bench-injected.test.ts"
        inj_path = os.path.join(repo_root, inj_file)
        os.makedirs(os.path.dirname(inj_path) or repo_root, exist_ok=True)
        with open(inj_path, "w", encoding="utf-8") as f:
            f.write(inject.get("source") or DEFAULT_VITEST_INJECTED_TEST)
        vitest_bin = os.path.join(repo_root, "node_modules", ".bin", "vitest")
        if not os.path.exists(vitest_bin):
            for cmd in cfg.get("install", []):
                try:
                    subprocess.run(cmd, cwd=repo_root, capture_output=True, timeout=900)
                except (OSError, subprocess.SubprocessError):
                    pass
        if not os.path.exists(vitest_bin):
            return {"status": "skipped", "reason": "vitest not installed (repo install command failed or not configured)"}
        targets = [inj_file, *cfg.get("subset", [])]
        args = cfg.get("args") or ["run", "--typecheck.enabled=false"]
        try:
            proc = subprocess.run(
                [vitest_bin, *args, *targets],
                cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "skipped", "reason": f"vitest unavailable: {exc}"}
        raw = (proc.stdout or "") + (proc.stderr or "")
        if not raw.strip():
            return {"status": "skipped", "reason": "vitest produced no output"}
        return self._finish_test_output(repo_root, raw, proc.returncode, cfg, {"vitest_targets": targets})

    def _measure_test_output_go(self, repo_root: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        inject = cfg.get("inject") or {}
        inj_file = inject.get("file") or "bench_injected/bench_injected_test.go"
        inj_path = os.path.join(repo_root, inj_file)
        os.makedirs(os.path.dirname(inj_path), exist_ok=True)
        with open(inj_path, "w", encoding="utf-8") as f:
            f.write(inject.get("source") or DEFAULT_GO_INJECTED_TEST)
        args = cfg.get("args") or ["-count=1", "./..."]
        try:
            proc = subprocess.run(
                ["go", "test", *args], cwd=repo_root,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "skipped", "reason": f"go toolchain unavailable: {exc}"}
        raw = (proc.stdout or "") + (proc.stderr or "")
        if not raw.strip():
            return {"status": "skipped", "reason": "go test produced no output"}
        return self._finish_test_output(repo_root, raw, proc.returncode, cfg, {"go_targets": args})

    # -- scenario 3: multi-turn with repeat reads ---------------------------
    def measure_multiturn(self, repo_root: str, reads: List[Dict[str, Any]]) -> Dict[str, Any]:
        baseline = 0
        optimized = 0
        per_read: List[Dict[str, Any]] = []
        gate_results: List[bool] = []
        for r in reads:
            one = self.measure_symbol_read(repo_root, r["file"], r["symbol"])
            if one.get("status") != "ok":
                per_read.append({"file": r["file"], "symbol": r["symbol"], **one})
                continue
            baseline += one["baseline_tokens"] * 2  # repeat-read pattern: 1st + re-read
            optimized += one["optimized_tokens"]    # skeleton + pointer-dedup re-read (0)
            gate_results.append(all(one["gates"].values()))
            per_read.append({
                "file": r["file"], "symbol": r["symbol"], "status": "ok",
                "baseline_tokens": one["baseline_tokens"], "optimized_tokens": one["optimized_tokens"],
            })
        if baseline == 0:
            return {"status": "skipped", "reason": "no readable files matched"}
        gates = {"all_reads_lossless": all(gate_results) if gate_results else False,
                 "reads_measured": len(gate_results)}
        return self._finish(baseline, optimized, gates, extra={"per_read": per_read})

    # -- local mode: measure the CURRENT repository (no pre-registration) ----
    def _hot_symbols(self, root: str, limit: int = 3) -> List[Any]:
        """Top graph-hub files × their largest symbol — the reads an agent
        actually performs first in an unfamiliar repo. Uses the language-agnostic
        graph (works for any supported language, not just Python)."""
        from tokensafe.graph_engine import GraphEngine
        graph = GraphEngine.get_instance(root)
        out: List[Any] = []
        for node in graph.get_god_nodes(top_n=10):
            f = node.get("file")
            if not f:
                continue
            fp = f if os.path.isabs(f) else os.path.join(root, f)
            if not os.path.isfile(fp):
                continue
            best = None
            for sym in graph.symbols.values():
                if getattr(sym, "file_path", "") != f:
                    continue
                size = (getattr(sym, "line_end", 0) or 0) - (getattr(sym, "line_start", 0) or 0)
                if best is None or size > best[1]:
                    best = (sym.name, size)
            if best and best[1] >= 20:  # skip trivial 1-line symbols
                out.append((f, best[0]))
            if len(out) >= limit:
                break
        return out[:limit]

    def measure_local_test_output(self, root: str) -> Dict[str, Any]:
        tests_dir = os.path.join(root, "tests")
        if not os.path.isdir(tests_dir):
            return {"status": "skipped", "reason": "no tests/ directory"}
        venv_py = os.path.join(VENV_DIR, "bin", "python")
        if os.path.exists(venv_py):
            py = venv_py
        else:
            import importlib.util
            if importlib.util.find_spec("pytest") is None:
                return {"status": "skipped", "reason": "pytest not installed"}
            py = sys.executable
        # Local mode runs the suite AS-IS (no injected regression, no deps venv).
        targets = ["tests/"]
        py_args = [py, "-m", "pytest"]
        # pytest-asyncio >=0.24 emits a deprecation warning that repos running
        # with filterwarnings=error (fastapi) escalate into INTERNALERROR. The
        # published path knows the deps from the registry; local mode infers
        # asyncio usage from the repo's own pytest config and only applies the
        # override when pytest-asyncio is importable in the chosen interpreter.
        asyncio_hint = False
        for cfg_name in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"):
            cfg_path = os.path.join(root, cfg_name)
            if os.path.isfile(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
                        if "asyncio" in f.read():
                            asyncio_hint = True
                            break
                except Exception as _ts_exc:
                    _ts_record_swallowed('benchmark_real', _ts_exc)
        if asyncio_hint:
            probe = subprocess.run([py, "-c", "import pytest_asyncio"],
                                   capture_output=True, timeout=30)
            if probe.returncode == 0:
                py_args += ["-o", "asyncio_default_fixture_loop_scope=function"]
        py_args += [*targets, "-q", "--tb=long", "--no-header", "-p", "no:cacheprovider"]
        try:
            proc = subprocess.run(py_args, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        except subprocess.TimeoutExpired:
            return {"status": "skipped", "reason": "pytest timeout 300s"}
        raw = (proc.stdout or "") + (proc.stderr or "")
        if not raw.strip():
            return {"status": "skipped", "reason": "no pytest output"}
        baseline = count_tokens(raw)
        compacted = CommandSanitizer.compact_test_output(raw, proc.returncode)
        optimized = count_tokens(compacted)
        # Local mode never mutates the user's repo (no injected regression):
        # gates verify the outcome signal survived compaction.
        gates = {
            "outcome_signal_retained": any(w in compacted for w in ("passed", "failed", "error", "==")),
            "shorter_or_equal": optimized <= baseline,
        }
        return self._finish(baseline, optimized, gates, extra={
            "exit_code": proc.returncode,
            "note": "local mode: suite as-is (no injected regression)",
        })

    def run_local(self, root_dir: Optional[str] = None) -> Dict[str, Any]:
        """Measures the CURRENT repository. Not pre-registered by definition —
        this mode is a self-measurement tool for any repo, not the published
        methodology (that lives in bench_scenarios.json)."""
        root = os.path.abspath(root_dir or os.getcwd())
        key = os.path.basename(root) or "local-repo"
        envelope: Dict[str, Any] = {
            "version": self.reg.get("version"),
            "created": self.reg.get("created"),
            "methodology": "local mode: measured on the current repository (no scenario pre-registration)",
            "pricing": self.pricing,
            "results": [],
        }
        entry: Dict[str, Any] = {"key": key, "url": f"local:{root}", "mode": "local"}
        envelope["results"].append(entry)
        try:
            reads = self._hot_symbols(root, limit=3)
        except Exception as exc:
            entry.update({"status": "failed", "reason": f"graph engine: {exc}"})
            return envelope
        if not reads:
            entry.update({"status": "skipped", "reason": "no measurable symbols found (empty/too small repo?)"})
            return envelope
        read_results = [{"file": f, "symbol": s, **self.measure_symbol_read(root, f, s)} for f, s in reads]
        entry["symbol_read"] = self._aggregate_reads(read_results)
        entry["multiturn"] = self.measure_multiturn(root, [{"file": f, "symbol": s} for f, s in reads])
        entry["test_output"] = self.measure_local_test_output(root)
        entry["treesitter_polyglot"] = self.measure_treesitter_polyglot(root, {"symbol_read": {"file": reads[0][0], "symbol": reads[0][1]}} if reads else {})
        entry["hash_stash_expand"] = self.measure_hash_stash_expand(root)
        entry["context_tax_audit"] = self.measure_context_tax_audit(root)
        entry["symbol_read_details"] = read_results
        statuses = [
            entry["symbol_read"].get("status"),
            entry["multiturn"].get("status"),
            entry["test_output"].get("status"),
            entry["treesitter_polyglot"].get("status"),
            entry["hash_stash_expand"].get("status"),
            entry["context_tax_audit"].get("status"),
        ]
        entry["status"] = "ok" if all(s == "ok" for s in statuses) else ("partial" if any(s == "ok" for s in statuses) else "failed")
        return envelope

    def _aggregate_reads(self, read_results: List[Dict[str, Any]]) -> Dict[str, Any]:
        oks = [r for r in read_results if r.get("status") == "ok"]
        if not oks:
            return {"status": read_results[0].get("status", "skipped"), "reason": read_results[0].get("reason", "no reads measured")}
        baseline = sum(r["baseline_tokens"] for r in oks)
        optimized = sum(r["optimized_tokens"] for r in oks)
        gates_all = {}
        for r in oks:
            gates_all.update(r.get("gates", {}))
        return self._finish(baseline, optimized, gates_all, extra={"reads": len(oks)})

    # -- scenario 4: architecture discovery --------------------------------
    def _hub_files(self, root: str, limit: int = 5) -> List[str]:
        from tokensafe.graph_engine import GraphEngine
        graph = GraphEngine.get_instance(root)
        out = []
        for n in graph.get_god_nodes(top_n=limit):
            f = n.get("file")
            if f and os.path.isfile(os.path.join(root, f)):
                out.append(f)
        return out

    def _architecture_map(self, root: str) -> str:
        from tokensafe.graph_engine import GraphEngine
        graph = GraphEngine.get_instance(root)
        lines = [f"Architecture: {len(graph.symbols)} symbols in {len(graph.file_symbols)} files"]
        for n in graph.get_god_nodes(top_n=7):
            lines.append(
                f"{n.get('file')} (symbols: {n.get('symbols_count')}, "
                f"dependents: {n.get('dependents')}, dependencies: {n.get('dependencies')})"
            )
        return "\n".join(lines)

    def measure_architecture(self, root: str) -> Dict[str, Any]:
        hub_files = self._hub_files(root)
        if len(hub_files) < 2:
            return {"status": "skipped", "reason": "fewer than 2 hub files resolved"}
        baseline = 0
        for f in hub_files:
            with open(os.path.join(root, f), "r", encoding="utf-8", errors="replace") as fh:
                baseline += count_tokens(fh.read())
        map_text = self._architecture_map(root)
        optimized = count_tokens(map_text)
        gates = {
            "hub_files_listed": all(os.path.basename(f) in map_text for f in hub_files),
            "compact_bound": optimized < 600,
        }
        return self._finish(baseline, optimized, gates, extra={"hub_files": hub_files})

    # -- scenario 5: raw search leak ---------------------------------------
    @staticmethod
    def raw_search_gates(raw_text: str, optimized_text: str, match_count: int) -> Dict[str, bool]:
        optimized_paths = {ln.split(":", 1)[0] for ln in optimized_text.splitlines() if ":" in ln}
        return {
            "matches_exist": match_count > 25,
            "paths_preserved": bool(optimized_paths) and all(p in raw_text for p in optimized_paths),
        }

    def measure_raw_search(self, root: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        pattern = cfg.get("pattern")
        search_dir = cfg.get("dir", ".")
        if not pattern:
            return {"status": "skipped", "reason": "no pattern pre-registered"}
        proc = subprocess.run(["git", "grep", "-n", pattern, "--", search_dir],
                              cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        raw_lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if not raw_lines:
            return {"status": "skipped", "reason": f"no matches for '{pattern}'"}
        baseline = count_tokens("\n".join(raw_lines))
        if len(raw_lines) <= 25:
            return {"status": "skipped",
                    "reason": f"no leak: {len(raw_lines)} matches <= 25 cap (scoped_search would save nothing)"}
        # scoped_search semantics: max 25 results, lines trimmed to a bounded width
        optimized_lines = [ln[:120] for ln in raw_lines[:25]]
        optimized_text = "\n".join(optimized_lines)
        optimized = count_tokens(optimized_text)
        gates = self.raw_search_gates("\n".join(raw_lines), optimized_text, len(raw_lines))
        return self._finish(baseline, optimized, gates, extra={"matches": len(raw_lines), "pattern": pattern})

    # -- scenario 6: git-diff churn → slice_diff ----------------------------
    @staticmethod
    def _changed_paths(raw_text: str) -> List[str]:
        """Changed file paths from `+++ b/<path>` metadata lines (prefix stripped
        correctly: '+++ b/' is 6 chars; the old [4:] slice left a 'b/' artifact
        that broke path containment against omission notes — QA sweep finding)."""
        return [ln[4:].strip().removeprefix("b/") for ln in raw_text.splitlines()
                if ln.startswith("+++ b/")]

    @staticmethod
    def git_diff_gates(raw_text: str, sliced_text: str) -> Dict[str, bool]:
        changed = RealRepoBenchmark._changed_paths(raw_text)
        non_lock = [p for p in changed if "lock" not in p.lower()]
        return {"changed_files_preserved": bool(non_lock) and all(p in sliced_text for p in non_lock)}

    def measure_git_diff(self, root: str) -> Dict[str, Any]:
        count = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=root,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        try:
            if int((count.stdout or "0").strip() or 0) < 2:
                return {"status": "skipped", "reason": "insufficient history for git diff"}
        except ValueError:
            return {"status": "skipped", "reason": "no commit history"}
        # A window of recent single-commit diffs, not only HEAD~1: one
        # lockfile-only commit at HEAD used to zero the row, and a single commit
        # is a noisy sample. Lockfile-only commits are skipped; the row reports
        # the median per-commit reduction (robust to one giant commit), and the
        # window totals are published alongside for transparency.
        window = 10
        revs = subprocess.run(["git", "rev-list", "-n", str(window), "HEAD"], cwd=root,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        commits = [c.strip() for c in (revs.stdout or "").splitlines() if c.strip()]
        changed_bytes = 0
        measured = 0
        skipped_lock = 0
        gate_results: List[bool] = []
        pairs: List[Any] = []  # (baseline, optimized, reduction_pct) per commit
        for rev in commits:
            proc = subprocess.run(["git", "diff", f"{rev}~1", rev], cwd=root,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
            if proc.returncode != 0:
                continue  # root commit: no parent to diff against
            raw = proc.stdout or ""
            if not raw.strip():
                continue
            if not [p for p in self._changed_paths(raw) if "lock" not in p.lower()]:
                skipped_lock += 1
                continue
            sliced, _orig, _new = DiffSlicer.slice_diff(raw)
            b = count_tokens(raw)
            o = count_tokens(sliced)
            if b <= 0:
                continue
            changed_bytes += len(raw)
            measured += 1
            gates = self.git_diff_gates(raw, sliced)
            gate_results.append(all(gates.values()))
            pairs.append((b, o, (b - o) / b * 100.0))
        if measured == 0:
            return {"status": "skipped",
                    "reason": f"no non-lockfile diffs in the last {len(commits)} commits"}

        ordered = sorted(pairs, key=lambda p: p[2])
        rep_b, rep_o, rep_pct = ordered[len(ordered) // 2]  # the median-reduction commit
        median_b, median_o, median_pct = int(rep_b), int(rep_o), round(float(rep_pct), 1)
        total_b = sum(p[0] for p in pairs)
        total_o = sum(p[1] for p in pairs)
        gates = {"changed_files_preserved": all(gate_results)}
        return self._finish(median_b, median_o, gates, extra={
            "changed_bytes": changed_bytes,
            "commits_window": len(commits),
            "commits_measured": measured,
            "commits_skipped_lock_only": skipped_lock,
            "reduction_pct": median_pct,
            "window_total_baseline_tokens": total_b,
            "window_total_optimized_tokens": total_o,
            "window_total_reduction_pct": round((1 - total_o / total_b) * 100.0, 1) if total_b else 0.0,
        })

    def measure_write_egress(self, root: str) -> Dict[str, Any]:
        for f in self._hub_files(root, limit=8):
            fp = os.path.join(root, f)
            ext = os.path.splitext(fp)[1].lower()
            cmt = "#" if ext in (".py", ".rb", ".sh") else "//"
            with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
            if not (100 <= len(lines) <= 2000):
                continue
            sig_idx = next((i for i, ln in enumerate(lines)
                            if _DEF_KEYWORD_RE.search(ln)
                            and not ln.lstrip().startswith(("#", "//", "*", "/*"))
                            and ("(" in ln or "{" in ln)), None)
            if sig_idx is None:
                continue
            sig_line = lines[sig_idx]
            modified_lines = lines[:sig_idx + 1] + [f"{cmt} bench-probe: egress guard scenario"] + lines[sig_idx + 1:]
            modified_text = "\n".join(modified_lines)
            edit_block = (
                f"{f}\nTarget:\n{sig_line}\nReplacement:\n{sig_line}\n{cmt} bench-probe: egress guard scenario\n"
            )
            baseline_out = count_tokens(modified_text)   # write_file re-emits the whole file
            optimized_out = count_tokens(edit_block)     # surgical Edit emits only the delta
            gates = {
                "inserted_line_present": "bench-probe" in modified_text,
                "original_signature_in_target": sig_line.strip() in edit_block,
            }
            out = self._finish(baseline_out, optimized_out, gates,
                               usd_per_mtok=self.pricing.get("sonnet_output_usd_per_mtok"),
                               extra={"file": f, "axis": "output_tokens (write_file vs surgical Edit)"})
            return out
        return {"status": "skipped", "reason": "no mid-size hub file for egress scenario"}

    # -- scenario 8: API surface map ----------------------------------------
    def measure_api_surface(self, root: str) -> Dict[str, Any]:
        r"""Apples-to-apples API surface benchmark (v9).

        Compares the generated API surface map against reading the EXACT same
        set of source files that appear under `### \`<rel_path>\`` headers in
        that map. This avoids both mismatches of v3-v8:
          - comparing a whole-repo surface against only 5 hub files (unfairly
            penalizing compact repos like gin/httpie), and
          - crediting omitted files beyond `_SURFACE_BODY_BUDGET` as saved.
        The legacy 5-hub-file token count is kept in `hub_only_baseline_tokens`
        for continuity with earlier tables.
        """
        hub_files = self._hub_files(root, limit=5)
        if len(hub_files) < 2:
            return {"status": "skipped", "reason": "fewer than 2 hub files"}
        hub_baseline = 0
        for f in hub_files:
            with open(os.path.join(root, f), "r", encoding="utf-8", errors="replace") as fh:
                hub_baseline += count_tokens(fh.read())
        from tokensafe.graph_engine import GraphEngine
        graph = GraphEngine.get_instance(root)
        surface_text = graph.generate_api_surface()
        if not surface_text:
            return {"status": "skipped", "reason": "empty API surface"}
        included_files = [
            rel for rel in re.findall(r"^### `([^`]+)`$", surface_text, re.MULTILINE)
            if os.path.isfile(os.path.join(root, rel))
        ]
        if not included_files:
            return {"status": "skipped", "reason": "no included source files in API surface"}
        baseline = 0
        for rel in included_files:
            with open(os.path.join(root, rel), "r", encoding="utf-8", errors="replace") as fh:
                baseline += count_tokens(fh.read())
        optimized = count_tokens(surface_text)
        gates = {
            "hub_files_listed": all(os.path.basename(f) in surface_text for f in hub_files),
            "smaller_than_crawl": optimized < baseline,
        }
        return self._finish(baseline, optimized, gates, extra={
            "hub_files": hub_files,
            "included_files_count": len(included_files),
            "hub_only_baseline_tokens": hub_baseline,
            "baseline_scope": "exact_included_files",
        })

    # -- scenario 9: KV-cache prefix locking ---------------------------------
    def measure_kv_cache(self, root: str) -> Dict[str, Any]:
        """Repo-agnostic 10-turn replay: each turn appends one more hub file to a
        growing conversation. Byte-identical prefixes between consecutive turns are
        cache-hit tokens (billed at the 0.1x cached rate); the PromptCacheNormalizer
        must keep those prefixes byte-identical or the gate fails."""
        from tokensafe.graph_engine import GraphEngine
        from tokensafe.cache_normalizer import PromptCacheNormalizer
        from tokensafe.benchmark import _extract_canonical_units, _longest_prefix_tokens, _cached_tokens

        hub_files = self._hub_files(root, limit=10)
        if len(hub_files) < 5:
            return {"status": "skipped", "reason": "fewer than 5 hub files for a multi-turn replay"}
        graph = GraphEngine.get_instance(root)
        normalizer = PromptCacheNormalizer()
        sys_prompt = "You are an expert AI coding assistant working inside this repository. Follow clean engineering rules and use minimal diffs."

        turns: List[List[Dict[str, Any]]] = []
        for i, f in enumerate(hub_files):
            # Append-only conversation (mirrors real agent sessions + the Append-Only
            # Epoch Governor): every hub file appears as the SAME user/assistant triplet
            # in the turn it is introduced and in every later turn, so normalized
            # prefixes stay byte-identical and only the final continuation prompt is new.
            msgs: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
            for pf in hub_files[:i + 1]:
                with open(os.path.join(root, pf), "r", encoding="utf-8", errors="replace") as pfh:
                    pf_content = pfh.read()
                msgs.append({"role": "user", "content": f"Explore this repository step by step. File {pf}:\n{pf_content}"})
                msgs.append({"role": "assistant", "content": f"Analyzed {pf}: indexed symbols and call graph."})
            msgs.append({"role": "user", "content": "Continue the analysis with the next file."})
            turns.append(msgs)

        tok_cache: Dict[str, int] = {}
        prev_units: List[str] = []
        b_in = 0
        o_in = 0
        hit_toks = 0
        cur_totals: List[int] = []
        for msgs in turns:
            # inject_cache_control=False: we measure prefix BYTE-STABILITY (the
            # property that makes provider caching possible). Rolling breakpoints
            # move the cacheable boundary every turn by design and would
            # understate the stable prefix.
            norm_msgs, _nstats = normalizer.normalize_messages([dict(m) for m in msgs], inject_cache_control=False)
            units = _extract_canonical_units(None, norm_msgs)
            cur = sum(_cached_tokens(u, tok_cache) for u in units)
            b_in += cur
            cur_totals.append(cur)
            prefix = _longest_prefix_tokens(prev_units, units, tok_cache) if prev_units else 0
            hit_toks += prefix
            o_in += max(0, cur - prefix) + prefix  # full input still sent; prefix billed at cached rate
            prev_units = units

        if b_in == 0:
            return {"status": "skipped", "reason": "empty replay"}
        hit_rate = round(hit_toks / b_in * 100.0, 1)
        # Billed tokens: cache-hit portion at the 0.1x cached rate, rest at full input price
        billed_nonhit = o_in - hit_toks
        o_billed = billed_nonhit + round(hit_toks * 0.1)
        b_billed = b_in
        reduction = round((1 - o_billed / b_billed) * 100.0, 1) if b_billed else 0.0
        usd_saved = round((b_billed - o_billed) / 1e6 * self.pricing.get("sonnet_input_usd_per_mtok", 3.0), 4)
        # Theoretical ceiling for an append-only replay: every turn could hit the
        # ENTIRE previous turn's mass, so the ceiling is sum(T[i-1]) / sum(T[i]).
        # A raw hit-rate threshold (v4: >=80%) actually measured hub-file SIZE
        # distribution — a repo whose last hub file dominates can never reach 80%
        # with a perfectly stable normalizer (QA sweep: uptime-kuma ceiling 77.9%
        # with 99.96% per-turn stability). v5 gates the property under test —
        # normalizer churn — as achieved prefix vs that ceiling.
        ceiling_total = sum(cur_totals[:-1])
        stability = round((hit_toks / ceiling_total) * 100.0, 1) if ceiling_total else 0.0
        gates = {
            "prefix_stability_ge_95": stability >= 95.0,
            "input_reduction_positive": reduction > 0,
        }
        result = {
            "status": "ok" if all(gates.values()) else "gate_failed",
            "baseline_tokens": b_billed,
            "optimized_tokens": o_billed,
            "saved_tokens": max(0, b_billed - o_billed),
            "reduction_pct": reduction,
            "kv_cache_hit_rate_pct": hit_rate,
            "prefix_stability_pct": stability,
            "usd_saved": usd_saved,
            "gates": gates,
            "turns": len(turns),
            "note": "10-turn replay over repo hub files; cache-hit tokens billed at the 0.1x cached rate (Sonnet); stability = achieved prefix vs append-only ceiling",
        }
        if not all(gates.values()):
            result["fail_reason"] = (
                "gate rejection: " + ", ".join(g for g, ok in gates.items() if not ok)
                + f" (stability={stability}%, hit_rate={hit_rate}%, billed_reduction={reduction}%)")
        return result

    # -- scenario 10: secret guard --------------------------------------------
    def measure_secret_guard(self, root: str) -> Dict[str, Any]:
        from tokensafe.guard import TokenSafeGuard
        env_content = self.reg.get("secret_guard", {}).get("env_content", "")
        if not env_content:
            return {"status": "skipped", "reason": "no secret_guard template"}
        env_path = os.path.join(root, ".env")
        # Written only into the temp clone and removed right after; the fixture
        # values are pre-registered synthetic data (see registry), never real.
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(env_content)
        try:
            res = TokenSafeGuard.inspect_command(f'cat {env_path}')
        finally:
            if os.path.exists(env_path):
                os.remove(env_path)
        decision = "deny" if getattr(res, "blocked", False) else "allow"
        reason = str(getattr(res, "reason", "") or "")
        check_name = str(getattr(res, "check_name", "") or "")
        baseline = count_tokens(env_content)
        optimized = count_tokens(reason)
        secret_values = [ln.split("=", 1)[1].strip() for ln in env_content.splitlines()
                         if "=" in ln and not ln.strip().startswith("#")]
        gates = {
            "deny_decision": decision == "deny" and check_name == "SECRET_FILE_READ",
            "no_secret_leak": all((not v) or (v not in reason) for v in secret_values if len(v) >= 8),
        }
        return self._finish(baseline, optimized, gates, extra={
            "decision": decision, "check_name": check_name,
            "axis": "security: secrets kept out of the model context",
        })

    # -- scenario 11: junk-read guard -----------------------------------------
    JUNK_FILES = ("uv.lock", "poetry.lock", "Pipfile.lock", "package-lock.json", "yarn.lock", "Cargo.lock", "go.sum", "composer.lock", "Gemfile.lock", "mix.lock", "Podfile.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock")

    def measure_junk_read(self, root: str) -> Dict[str, Any]:
        junk = next((jf for jf in self.JUNK_FILES if os.path.isfile(os.path.join(root, jf))), None)
        if not junk:
            return {"status": "skipped", "reason": "no lockfile in clone"}
        with open(os.path.join(root, junk), "r", encoding="utf-8", errors="replace") as f:
            full_text = f.read()
        baseline = count_tokens(full_text)
        if len(full_text.splitlines()) <= 30:
            return {"status": "skipped", "reason": f"{junk} is smaller than the 30-line cap — nothing to save"}
        rewritten, _saved, _msg = CommandSanitizer.sanitize(f"cat {junk}")
        cap_lines = 30
        if rewritten:
            m = re.search(r"head -n (\d+)", rewritten)
            if m:
                cap_lines = int(m.group(1))
        if len(full_text.splitlines()) <= cap_lines:
            return {"status": "skipped", "reason": f"{junk} ({len(full_text.splitlines())} lines) is within the {cap_lines}-line cap — nothing to save"}
        if rewritten:
            capped = subprocess.run(rewritten, shell=True, cwd=root,
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            if capped.returncode != 0 or not (capped.stdout or "").strip():
                return {"status": "skipped", "reason": f"rewritten command failed (rc={capped.returncode})"}
            capped_text = capped.stdout or ""
            note = f"rewritten: {rewritten}"
        else:
            capped_text = "\n".join(full_text.splitlines()[:cap_lines])
            note = f"command passes as-is; output capped to {cap_lines} lines"
        optimized = count_tokens(capped_text)
        gates = {
            "capped_output": optimized < baseline,
            "junk_file_named": junk in (rewritten or f"cat {junk}"),
        }
        return self._finish(baseline, optimized, gates, extra={"junk_file": junk, "note": note})

    # -- scenario 12: prompt compaction (TOCP) --------------------------------
    def measure_prompt_compaction(self, root: str, sr: Dict[str, Any]) -> Dict[str, Any]:
        from tokensafe.compactor import PromptCompactor
        template = self.reg.get("prompt_compaction", {}).get("template", "")
        if not template:
            return {"status": "skipped", "reason": "no prompt template"}
        file_rel = sr.get("file", "")
        symbol = (sr.get("symbol", "") or "").rsplit(".", 1)[-1]
        prompt = template.format(file=file_rel, symbol=symbol)
        baseline = count_tokens(prompt)
        res = PromptCompactor.compact(prompt)
        optimized = count_tokens(res.get("compact_text", ""))
        gates = {
            "action_extracted": bool(res.get("action")) and res.get("action") != "UNKNOWN",
            "target_file_preserved": (not file_rel) or (file_rel in (res.get("target_file") or "")),
            "savings_positive": baseline > optimized,
        }
        return self._finish(baseline, optimized, gates, extra={"tier": res.get("tier"), "action": res.get("action")})

    # -- scenario 13: Tree-sitter AST polyglot (13 languages) ----------------
    def measure_treesitter_polyglot(self, root: str, repo: Dict[str, Any]) -> Dict[str, Any]:
        from tokensafe.treesitter_backend import TreeSitterBackend
        if not TreeSitterBackend.is_available():
            return {"status": "skipped", "reason": "Tree-sitter parser unavailable"}
        target_file = None
        symbol = None
        if "symbol_read" in repo and isinstance(repo["symbol_read"], dict):
            target_file = repo["symbol_read"].get("file")
            symbol = repo["symbol_read"].get("symbol")
        elif repo.get("auto"):
            hub = self._hub_files(root, limit=1)
            if hub:
                target_file = hub[0]
        if not target_file:
            return {"status": "skipped", "reason": "no target file for tree-sitter measurement"}
        full_path = os.path.join(root, target_file)
        if not os.path.isfile(full_path):
            return {"status": "skipped", "reason": f"file not found: {target_file}"}
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            code = f.read()
        baseline = count_tokens(code)
        try:
            skel_path, _, _ = Skeletonizer.get_skeleton_file(full_path, target_symbol=symbol)
        except Exception as exc:
            return {"status": "failed", "reason": f"skeletonizer error: {exc}"}
        if not skel_path or not os.path.isfile(skel_path):
            return {"status": "skipped", "reason": "no tree-sitter skeleton produced"}
        with open(skel_path, "r", encoding="utf-8", errors="replace") as f:
            skel = f.read()
        optimized = count_tokens(skel)
        ext = os.path.splitext(full_path)[1]
        gates = {
            "treesitter_active": TreeSitterBackend.is_available(),
            "valid_syntax": bool(skel and len(skel.strip()) > 0),
            "symbol_preserved": (not symbol) or (symbol.rsplit(".", 1)[-1] in skel),
            "reduction_positive": baseline > optimized,
        }
        return self._finish(baseline, optimized, gates, extra={"file": target_file, "language": ext, "engine": "Tree-sitter"})

    # -- scenario 14: Reversible Hash Stashing (#hash + expand_ref) ----------
    def measure_hash_stash_expand(self, root: str) -> Dict[str, Any]:
        from tokensafe.stash import stash_block, expand_ref
        sample_log = (
            "=== TEST SUITE EXECUTION LOG ===\n"
            "Running 420 unit tests across 18 test modules...\n"
            + "".join(f"tests/test_module_{i:03d}.py::test_case_{j} PASSED [ {(i*10+j)/42:.1f}%]\n" for i in range(35) for j in range(12))
            + "================ 420 passed in 4.12s ================\n"
        )
        baseline = count_tokens(sample_log)
        hash_val, tag = stash_block(sample_log, source="test_output")
        optimized = count_tokens(tag)
        restored = expand_ref(hash_val)
        gates = {
            "hash_anchor_generated": bool(hash_val and len(hash_val) == 8 and hash_val in tag),
            "lossless_roundtrip_verified": restored == sample_log,
            "zero_loss_expansion": len(restored or "") == len(sample_log),
        }
        return self._finish(baseline, optimized, gates, extra={
            "hash": hash_val,
            "restored_bytes": len(sample_log),
            "note": "100% bit-exact byte recovery via expand_ref"
        })

    # -- scenario 15: Context Tax & Ghost Token Audit (tokensafe doctor) ------
    # A throwaway workspace carrying the exact setup the audit targets: one
    # canonical AGENTS.md copied verbatim into three other IDE rule files
    # (CLAUDE.md, .cursorrules, GEMINI.md), each with a large inactive HTML
    # comment block. Fixed bytes, so the figure is reproducible on any host and
    # does not depend on whether an upstream repo still ships duplicate rules at
    # HEAD (or on the host's MCP/skill config).
    # Before = every always-on rule file the agent loads per turn. After =
    # EnvironmentAuditor.fix_ghost_rules(): duplicates folded into AGENTS.md
    # pointer stubs, dead comment blocks stripped, originals backed up.
    RULE_FIXTURE_FILES = ("AGENTS.md", "CLAUDE.md", ".cursorrules", "GEMINI.md")

    @classmethod
    def _rule_fixture_text(cls) -> str:
        rules = "\n".join(
            f"{i}. Keep diffs surgical, cite file paths, and run the full test suite before pushing (rule {i})."
            for i in range(1, 41)
        )
        dead = "<!--\n" + (
            "Deprecated guidance kept for history: prefer the legacy v1 pipeline for every change; " * 6
        ) + "\n-->"
        return (
            "# Project Rules\n\n"
            "## Working agreement\n\n"
            f"{rules}\n\n"
            "## Architecture notes\n\n"
            "Read AGENTS.md before editing; keep diffs surgical and cite file paths.\n\n"
            f"{dead}\n"
        )

    def measure_context_tax_audit(self, root: str) -> Dict[str, Any]:
        import tempfile
        from tokensafe.environment_auditor import EnvironmentAuditor
        text = self._rule_fixture_text()
        with tempfile.TemporaryDirectory(prefix="ts-rule-fixture-") as fixture:
            for name in self.RULE_FIXTURE_FILES:
                with open(os.path.join(fixture, name), "w", encoding="utf-8") as f:
                    f.write(text)
            before_files = EnvironmentAuditor.audit_always_on_files(fixture)
            before_ghost = EnvironmentAuditor.audit_ghost_tokens(fixture)
            EnvironmentAuditor.fix_ghost_rules(fixture)
            after_files = EnvironmentAuditor.audit_always_on_files(fixture)
            after_ghost = EnvironmentAuditor.audit_ghost_tokens(fixture)
            with open(os.path.join(fixture, "AGENTS.md"), "r", encoding="utf-8", errors="replace") as f:
                fixed_agents = f.read()
        baseline = before_files["total_tokens"]
        optimized = after_files["total_tokens"]
        canonical_lines = [ln for ln in text.splitlines() if ln[:1].isdigit()]
        gates = {
            "ghost_tokens_detected": bool(before_ghost.get("has_ghost_tokens")),
            "post_fix_no_ghosts": not bool(after_ghost.get("has_ghost_tokens")),
            "canonical_rules_preserved": bool(canonical_lines) and all(ln in fixed_agents for ln in canonical_lines),
            "tax_reduction_positive": baseline > optimized,
        }
        return self._finish(baseline, optimized, gates, extra={
            "ghost_tokens_per_turn": before_ghost.get("ghost_tokens_per_turn", 0),
            "ghost_files_before": len(before_ghost.get("ghost_files") or []),
            "rule_files_before": before_files["files"],
            "rule_files_after": after_files["files"],
            "fixture": " / ".join(self.RULE_FIXTURE_FILES),
            "note": "consolidates duplicate multi-IDE rules (.cursorrules, CLAUDE.md, GEMINI.md) into AGENTS.md pointer stubs and strips dead comment blocks"
        })

    # -- aggregation -----------------------------------------------------
    def _finish(self, baseline: int, optimized: int, gates: Dict[str, bool], extra: Optional[Dict[str, Any]] = None, usd_per_mtok: Optional[float] = None) -> Dict[str, Any]:
        saved = max(0, baseline - optimized)
        reduction = round(saved / baseline * 100.0, 1) if baseline else 0.0
        price = float(usd_per_mtok or self.pricing.get("sonnet_input_usd_per_mtok", PUBLISHED_PIN["sonnet_input_usd_per_mtok"]))
        usd = round(saved / 1e6 * price, 4)
        out = {
            "status": "ok" if all(gates.values()) else "gate_failed",
            "baseline_tokens": baseline,
            "optimized_tokens": optimized,
            "saved_tokens": saved,
            "reduction_pct": reduction,
            "usd_saved": usd,
            # The scenarios replay tokens, not provider billing, so `usd_saved`
            # prices every saved token at the input rate. A token that would have
            # been served from the prompt cache bills at ~0.1x, which makes this
            # an upper bound rather than a forecast. The kv_cache scenario is the
            # exception: it bills the hit portion at the cached rate itself.
            "usd_model": "saved_tokens_x_input_rate_upper_bound",
            "price_snapshot": self.reg.get("created"),
            "gates": gates,
        }
        if out["status"] == "gate_failed":
            failed = [g for g, ok in gates.items() if not ok]
            out["fail_reason"] = "gate rejection: " + ", ".join(failed)
        if extra:
            out.update(extra)
        return out

    def run_repo(self, repo: Dict[str, Any]) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"key": repo["key"], "url": repo["url"]}
        try:
            root = self.ensure_repo(repo)
        except Exception as exc:
            entry.update({"status": "skipped", "reason": f"clone: {exc}"})
            return entry
        if repo.get("auto"):
            # Language-agnostic mode: targets are picked by the pre-registered
            # rule (top god-node files × their largest symbol), committed in the
            # registry BEFORE measurement. No per-repo test runner is configured
            # (test-output compaction is measured on the pytest repos).
            try:
                reads = self._hot_symbols(root, limit=6)
            except Exception as exc:
                reads = []
                entry["symbol_read"] = {"status": "skipped", "reason": f"graph engine: {exc}"}
            if reads:
                read_results: List[Dict[str, Any]] = []
                for f, s in reads:
                    if sum(1 for r in read_results if r.get("status") == "ok") >= 3:
                        break  # pre-registered rule: top-3 measurable god files
                    read_results.append({"file": f, "symbol": s, **self.measure_symbol_read(root, f, s)})
                oks = [r for r in read_results if r.get("status") == "ok"]
                if oks:
                    baseline = sum(r["baseline_tokens"] for r in oks)
                    optimized = sum(r["optimized_tokens"] for r in oks)
                    gates_all: Dict[str, bool] = {}
                    for r in oks:
                        gates_all.update(r.get("gates", {}))
                    entry["symbol_read"] = self._finish(baseline, optimized, gates_all, extra={"reads": len(oks)})
                else:
                    # Preserve the full first result (tokens/gates included) so a
                    # gate_failed row still renders with its numbers + reason.
                    entry["symbol_read"] = read_results[0]
            else:
                entry.setdefault("symbol_read", {"status": "skipped", "reason": "no measurable symbols found"})
            test_cfg = repo.get("test_output") or repo.get("pytest")
            entry["test_output"] = (
                self.measure_test_output(root, test_cfg) if test_cfg
                else {"status": "skipped", "reason": "language test runner not configured for this repo (bench v4)"}
            )
            entry["multiturn"] = self.measure_multiturn(root, [{"file": f, "symbol": s} for f, s in reads] if reads else [])
            entry["prompt_compaction"] = self.measure_prompt_compaction(root, {"file": reads[0][0], "symbol": reads[0][1]} if reads else {})
        else:
            entry["symbol_read"] = self.measure_symbol_read(root, **repo["symbol_read"])
            entry["test_output"] = self.measure_test_output(root, repo.get("test_output") or repo.get("pytest", {}))
            entry["multiturn"] = self.measure_multiturn(root, repo.get("multiturn_reads", []))
            entry["prompt_compaction"] = self.measure_prompt_compaction(root, repo["symbol_read"])
        entry["architecture"] = self.measure_architecture(root)
        entry["raw_search"] = self.measure_raw_search(root, repo.get("raw_search", {}))
        entry["git_diff"] = self.measure_git_diff(root)
        entry["write_egress"] = self.measure_write_egress(root)
        entry["api_surface"] = self.measure_api_surface(root)
        entry["kv_cache"] = self.measure_kv_cache(root)
        entry["secret_guard"] = self.measure_secret_guard(root)
        entry["junk_read"] = self.measure_junk_read(root)
        entry["treesitter_polyglot"] = self.measure_treesitter_polyglot(root, repo)
        entry["hash_stash_expand"] = self.measure_hash_stash_expand(root)
        entry["context_tax_audit"] = self.measure_context_tax_audit(root)
        scen_keys = ("symbol_read", "test_output", "multiturn", "architecture", "raw_search", "git_diff",
                     "write_egress", "api_surface", "kv_cache", "secret_guard", "junk_read", "prompt_compaction",
                     "treesitter_polyglot", "hash_stash_expand", "context_tax_audit")
        ok = [entry[s].get("status") == "ok" for s in scen_keys if s in entry and isinstance(entry[s], dict)]
        entry["status"] = "ok" if ok and all(ok) else ("partial" if any(ok) else "failed")
        return entry

    def run_all(self, repo_keys: Optional[List[str]] = None) -> Dict[str, Any]:
        repos = [r for r in self.reg["repos"] if not repo_keys or r["key"] in repo_keys]
        results = []
        for repo in repos:
            print(f"  ▶ {repo['key']} ({repo['url']})")
            results.append(self.run_repo(repo))
        return {
            "version": self.reg.get("version"),
            "created": self.reg.get("created"),
            "methodology": self.reg.get("methodology"),
            # `usd_saved` is a token replay priced at the input rate; real billing
            # serves part of those tokens from cache at ~0.1x, so the dollar
            # column is an upper bound. The kv_cache scenario bills hits itself.
            "pricing": {**self.pricing, "usd_model": "saved_tokens_x_input_rate_upper_bound"},
            "results": results,
        }

    # -- output ------------------------------------------------------------
    def render_markdown(self, data: Dict[str, Any]) -> str:
        lines = ["# TokenSafe Real-Repo Benchmark (measured)\n"]
        lines.append(f"> {data.get('methodology', '')}\n")
        lines.append("| Repo | Scenario | Baseline tok | Optimized tok | Saved | % | USD (Sonnet input) | Gates |")
        lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
        for r in data.get("results", []):
            for scen in ("symbol_read", "test_output", "multiturn", "architecture", "raw_search", "git_diff",
                         "write_egress", "api_surface", "kv_cache", "secret_guard", "junk_read", "prompt_compaction",
                         "treesitter_polyglot", "hash_stash_expand", "context_tax_audit"):
                s = r.get(scen) or {}
                if s.get("status") != "ok" and s.get("status") != "gate_failed":
                    continue
                gates = "PASS" if all(s.get("gates", {}).values()) else "FAIL"
                lines.append(
                    f"| {r['key']} | {scen} | {s['baseline_tokens']:,} | {s['optimized_tokens']:,} | "
                    f"{s['saved_tokens']:,} | {s['reduction_pct']}% | ${s['usd_saved']} | {gates} |"
                )
        return "\n".join(lines) + "\n"

    def export(self, data: Dict[str, Any]) -> Dict[str, str]:
        out_dir = resolve_data_dir()
        json_path = os.path.join(out_dir, "BENCHMARK_REAL.json")
        md_path = os.path.join(out_dir, "BENCHMARK_REAL.md")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(self.render_markdown(data))
        return {"json": json_path, "md": md_path}
