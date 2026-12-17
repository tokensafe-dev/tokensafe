"""Go sandbox target for the OUMV benchmark.

The workstation copy is a throwaway module containing only what is needed to build
and evaluate the AUB sandbox. Two arms edit the *same* file:

* baseline — the agent gets file/command tools only;
* oumv     — the same tools plus observe/getSource/verify/impact, served by a
             helper binary that mounts the OUMV runtime over the same handler.

The 12-assertion oracle (`go test ./benchmark -run TestGroundTruthOracleVanilla`)
is the single source of truth for correctness; it runs after every agent step.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.bench import tokensafe_mcp

REPO_ROOT = Path(__file__).resolve().parents[3]
GO_ROOT = REPO_ROOT / "tokensafe-backend" / "go"
COPY_ITEMS = ("go.mod", "go.sum", "tokensafe.go", "pkg", "benchmark", "cmd")
SANDBOX_FILE = "benchmark/sandboxes/vanilla_gin/app.go"
ALLOWED_WRITE_PREFIX = "benchmark/sandboxes/"
MAX_TOOL_OUTPUT = 4000
# A hung helper step must not stall the whole task (v8: one order-conflict-status
# run sat 307 s in a single step).
HELPER_TIMEOUT_SECONDS = 180.0

TASKS: Dict[str, Dict[str, Any]] = {
    "product-create-status": {
        "symptom": "creating a product returns HTTP 200 instead of 201, so the contract test fails.",
        "repro": (
            "POST /api/products with {\"title\":\"USB-C Hub\",\"price\":39.99,\"stock\":15,\"category\":\"electronics\"} "
            "must answer 201; it answers 200. Stateless: one request is enough."
        ),
        "breaks": [(f"{SANDBOX_FILE}", "c.JSON(http.StatusCreated, p)", "c.JSON(http.StatusOK, p)")],
    },
    "order-conflict-status": {
        "symptom": "a duplicate idempotency key returns HTTP 400 instead of 409, so clients retry blindly.",
        "repro": (
            "POST /api/orders with {\"idempotencyKey\":\"order_key_001\",\"customerId\":\"cust_100\","
            "\"items\":[{\"productId\":2,\"quantity\":1}]} twice in the same process: the second call must answer 409 "
            "and answers 400. Stateful: the first call creates the key, so the second call is the one that fails."
        ),
        "breaks": [(
            SANDBOX_FILE,
            'c.JSON(http.StatusConflict, gin.H{"error": errMsg})',
            'c.JSON(http.StatusBadRequest, gin.H{"error": errMsg})',
        )],
    },
    "product-validation-status": {
        "symptom": "an invalid product payload is accepted with HTTP 200 instead of being rejected with 422.",
        "repro": (
            "POST /api/products with {\"title\":\"Bad Product\",\"price\":-10,\"stock\":5} must answer 422 (or 400); "
            "it answers 200. Stateless: one request is enough."
        ),
        "breaks": [(
            SANDBOX_FILE,
            # the CreateProduct validation branch (the binding branch alone is not
            # exercised by TC03, which sends a well-formed but invalid payload)
            'p, err := db.CreateProduct(req)\n\t\tif err != nil {\n\t\t\tc.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})',
            'p, err := db.CreateProduct(req)\n\t\tif err != nil {\n\t\t\tc.JSON(http.StatusOK, gin.H{"error": err.Error()})',
        )],
    },
    "product-price-validator": {
        "symptom": "creating a product with a negative price returns 201 instead of 422, so invalid catalog data is accepted.",
        "repro": (
            "POST /api/products with {\"title\":\"Bad Product\",\"price\":-10,\"stock\":5} must answer 422 (or 400); "
            "it answers 201. The route binding succeeds, so the failure is deeper than the handler."
        ),
        "context_trap": True,
        "breaks": [(
            "benchmark/sandboxes/memory_db.go",
            '\tif p.Price <= 0 {\n\t\treturn nil, fmt.Errorf("price must be greater than 0")\n\t}',
            '\tif p.Price < -1000 {\n\t\treturn nil, fmt.Errorf("price must be greater than 0")\n\t}',
        )],
    },
    "order-stock-validator": {
        "symptom": "an order for more units than the product has returns 201 instead of 400, so stock can go negative.",
        "repro": (
            "POST /api/orders with {\"idempotencyKey\":\"order_key_fail\",\"customerId\":\"cust_100\","
            "\"items\":[{\"productId\":1,\"quantity\":999}]} must answer 400 with insufficient stock; "
            "it answers 201. The handler already maps the error, so the shared stock check is the suspect."
        ),
        "context_trap": True,
        "breaks": [(
            "benchmark/sandboxes/memory_db.go",
            "\t\tif prod.Stock < item.Quantity {",
            "\t\tif prod.Stock < 0 {",
        )],
    },
}


def _run(cmd: List[str], cwd: Path, timeout: float = 240.0, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env)


_FILLER_VERBS = ("List", "Create", "Pay", "Ship", "Cancel", "Get", "Update", "Delete")
_FILLER_NOUNS = ("Products", "Orders", "Carts", "Invoices", "Users", "Coupons")


def _generate_filler(root: Path, count: int) -> None:
    """`count` generated service files so discovery competes with a real tree.

    The oracle and the broken handler are untouched: only the amount of code a
    workspace search or a read has to get through grows, which is the variable
    matrix v4 could not measure on 69 files. Generated at copy time, never
    committed — the product repo stays clean and the target is reproducible from
    `--files N` alone.
    """
    pkg = root / "benchmark" / "sandboxes" / "gen"
    pkg.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        noun = _FILLER_NOUNS[idx % len(_FILLER_NOUNS)]
        verb = _FILLER_VERBS[(idx // len(_FILLER_NOUNS)) % len(_FILLER_VERBS)]
        name = f"Svc{idx:03d}"
        route = f"/api/{noun.lower()}"
        (pkg / f"svc{idx:03d}.go").write_text(
            f'''package gen

// Generated benchmark fixture — an unrelated service that mirrors the
// {noun.lower()} API surface ({verb}{noun} -> {route}) and mentions
// StatusCreated / StatusConflict / CONFLICT: so a status-code search has to
// distinguish a placeholder from the real handler.

import "net/http"

// {name} is not mounted anywhere; it exists so discovery has real competition.
type {name} struct{{}}

// {verb}{noun} is a placeholder for {route}.
func (h {name}) {verb}{noun}(w http.ResponseWriter, r *http.Request) {{
\tw.WriteHeader(http.StatusOK)
}}
''',
            encoding="utf-8",
        )


def choose_scoped_hunk(
    hunks: Optional[List[Dict[str, Any]]],
    error: Dict[str, Any],
    window: Optional[Tuple[int, int]],
) -> Optional[Tuple[List[Dict[str, Any]], Dict[str, int]]]:
    """Pick a scoped retry for `-32011 target_not_unique`, or None.

    The retry is deterministic: it is chosen only when exactly one reported
    occurrence falls inside the line window the agent last read. Zero or two
    candidates mean the tool refuses to guess and hands the error back.
    """
    if not isinstance(error, dict) or error.get("reason") != "target_not_unique":
        return None
    if not window or not isinstance(hunks, list) or not hunks:
        return None
    try:
        start, end = int(window[0]), int(window[1])
    except (TypeError, ValueError):
        return None
    if end < start:
        return None
    lines = []
    for value in error.get("lines") or []:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            lines.append(int(value))
    inside = [line for line in lines if start <= line <= end]
    if len(inside) != 1:
        return None
    index = error.get("hunk")
    index = int(index) if isinstance(index, (int, float)) and not isinstance(index, bool) else 0
    if index < 0 or index >= len(hunks):
        return None
    line = inside[0]
    target = str(hunks[index].get("target") or "")
    scope_start = max(start, line - 2)
    scope_end = min(end, line + target.count("\n") + 2)
    scoped = [dict(hunk) for hunk in hunks]
    scoped[index]["startLine"] = scope_start
    scoped[index]["endLine"] = scope_end
    return scoped, {"hunk": index, "startLine": scope_start, "endLine": scope_end}


def fill_missing_hunk_windows(
    hunks: Optional[List[Dict[str, Any]]],
    window: Optional[Tuple[int, int]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, int]]]:
    """Pre-fills a missing startLine/endLine from the window the agent just read.

    The measured matrix v6 failure was the opposite of -32011: the model built the
    hunk from the code it expected, so the text was absent and -32009 had nothing
    to scope. A hunk that omits its bounds still means "the lines I just read", so
    borrowing the last observe L3 / getSource window is deterministic and costs no
    extra call. Hunks that already carry both bounds are left untouched, and the
    caller's list is never mutated.
    """
    if not isinstance(hunks, list) or not hunks or not window:
        return (hunks if isinstance(hunks, list) else []), []
    try:
        win_start, win_end = int(window[0]), int(window[1])
    except (TypeError, ValueError):
        return hunks, []
    if win_end < win_start:
        return hunks, []

    def _bound(value: Any) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)

    filled: List[Dict[str, Any]] = []
    notes: List[Dict[str, int]] = []
    for index, hunk in enumerate(hunks):
        if not isinstance(hunk, dict):
            filled.append(hunk)
            continue
        start, end = _bound(hunk.get("startLine")), _bound(hunk.get("endLine"))
        if start is not None and end is not None:
            filled.append(hunk)
            continue
        span = str(hunk.get("target") or "").count("\n") + 1
        new_start = start if start is not None else win_start
        new_end = end if end is not None else win_end
        if new_end < new_start:
            new_end = new_start + span - 1
        clone = dict(hunk)
        clone["startLine"] = new_start
        clone["endLine"] = new_end
        filled.append(clone)
        notes.append({"hunk": index, "startLine": new_start, "endLine": new_end})
    return filled, notes


class GoWorkspace:
    def __init__(self, task_id: str, files: int = 0):
        if task_id not in TASKS:
            raise ValueError(f"unknown task {task_id}; valid: {', '.join(TASKS)}")
        self.task_id = task_id
        self.files = int(files or 0)
        self.dir = Path(tempfile.mkdtemp(prefix=f"oumv-bench-{task_id}-")) / "go"
        self.dir.mkdir(parents=True)
        for item in COPY_ITEMS:
            src = GO_ROOT / item
            dst = self.dir / item
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        if self.files:
            _generate_filler(self.dir, self.files)
        # The runtime must serve the *workspace* code: build the helper inside the
        # copied module and rebuild it when an edit changes the sources, otherwise
        # oumv/verify would keep reporting the pristine app's behaviour.
        self.helper = self.dir.parent / "benchoumv"
        self._helper_built_at = 0.0
        # One long-lived helper process per workspace (the React arm already keeps
        # one): a fresh process per call paid a Go start and a handshake on every
        # step and lost the runtime session between steps.
        self._helper_proc: Optional[subprocess.Popen] = None
        self._helper_session: Optional[str] = None
        self._helper_lines: Optional["queue.Queue[str]"] = None
        self._helper_stderr: List[str] = []
        self._helper_req_id = 0
        self._mcp = None
        # Last line window the agent actually read per file (observe L3 / getSource).
        # A hunk that repeats can be scoped to it without guessing: the caller just
        # read those lines, so an occurrence outside them is not the one it means.
        self._read_windows: Dict[str, Tuple[int, int]] = {}
        self.break_build()

    # ---- task setup -------------------------------------------------------
    def break_build(self) -> None:
        for rel, old, new in TASKS[self.task_id]["breaks"]:
            path = self.dir / rel
            text = path.read_text(encoding="utf-8")
            if old not in text:
                raise RuntimeError(f"break target not found in {rel}: {old[:60]}")
            path.write_text(text.replace(old, new, 1), encoding="utf-8")

    # ---- oracle -----------------------------------------------------------
    def oracle(self) -> Tuple[int, List[str], str]:
        proc = _run(
            ["go", "test", "./benchmark", "-run", "TestGroundTruthOracleVanilla", "-count=1", "-v"],
            cwd=self.dir,
            env={**os.environ, "APP_ENV": "development"},
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        failed = sorted(set(re.findall(r"Assertion (TC\d+_\w+) failed", output)))
        if proc.returncode == 0:
            return 12, [], "PASS"
        if not failed:
            return 0, [], f"BUILD/TEST ERROR: {output.strip().splitlines()[-1][:200] if output.strip() else 'no output'}"
        return 12 - len(failed), failed, "FAIL"

    # ---- tools ------------------------------------------------------------
    def _resolve(self, rel: str) -> Path:
        candidate = (self.dir / rel).resolve()
        root = self.dir.resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"path escapes the workspace: {rel}")
        return candidate

    def list_files(self, path: str = ".", depth: int = 2) -> Any:
        base = self._resolve(path)
        if not base.exists():
            return {"error": f"no such path: {path}"}
        depth = max(0, min(int(depth), 4))
        lines: List[str] = []
        for entry in sorted(base.rglob("*")):
            rel = entry.relative_to(base)
            if len(rel.parts) > depth:
                continue
            if any(part in {".git", "node_modules"} for part in rel.parts):
                continue
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"{rel}{suffix}")
            if len(lines) >= 120:
                lines.append("… truncated")
                break
        return {"path": path, "entries": lines}

    def read_file(self, path: str, start: int = 1, end: int = 160) -> Any:
        target = self._resolve(path)
        if not target.is_file():
            return {"error": f"not a file: {path}"}
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start))
        end = min(len(lines), max(start, int(end)))
        return {
            "path": path,
            "total_lines": len(lines),
            "start": start,
            "end": end,
            "content": "\n".join(f"{i:>4}: {lines[i - 1]}" for i in range(start, end + 1)),
        }

    def write_file(self, path: str, content: str) -> Any:
        if not path.startswith(ALLOWED_WRITE_PREFIX) or not path.endswith(".go"):
            return {"error": f"writes are limited to {ALLOWED_WRITE_PREFIX}**/*.go"}
        if path.endswith("_test.go"):
            return {"error": "the oracle tests are read-only"}
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"ok": True, "path": path, "bytes": len(content.encode())}

    def run_command(self, cmd: str) -> Any:
        allowed_prefixes = ("go test ./benchmark", "go build ./", "go vet ./benchmark", "go test ./benchmark/")
        if not cmd.strip().startswith(allowed_prefixes):
            return {"error": "only `go test ./benchmark…`, `go build ./…` and `go vet ./benchmark…` are allowed"}
        proc = _run(cmd.split(), cwd=self.dir, env={**os.environ, "APP_ENV": "development"})
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return {"exit_code": proc.returncode, "output": out[-MAX_TOOL_OUTPUT:]}

    def search_files(self, query: str, path: str = ".", max_hits: int = 40) -> Any:
        """Case-insensitive substring search — the grep a normal agent would have."""
        base = self._resolve(path)
        needle = query.strip().lower()
        if not needle:
            return {"error": "query is required"}
        max_hits = max(1, min(int(max_hits), 100))
        hits: List[str] = []
        for entry in sorted(base.rglob("*")):
            if not entry.is_file() or entry.suffix not in {".go", ".mod", ".sum"}:
                continue
            if any(part in {".git", "vendor"} for part in entry.relative_to(base).parts):
                continue
            try:
                text = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if needle in line.lower():
                    hits.append(f"{entry.relative_to(base)}:{number}: {line.strip()[:160]}")
                    if len(hits) >= max_hits:
                        return {"query": query, "hits": hits, "truncated": True}
        return {"query": query, "hits": hits, "truncated": False}

    # ---- OUMV -------------------------------------------------------------
    def _newest_source_mtime(self) -> float:
        newest = 0.0
        for path in self.dir.rglob("*.go"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
        return newest

    def _stop_helper(self) -> None:
        proc = self._helper_proc
        self._helper_proc = None
        self._helper_session = None
        self._helper_lines = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def _ensure_helper(self, rebuild: bool) -> Optional[Dict[str, Any]]:
        """Builds the workspace helper; rebuilds only when live code is requested."""
        if self.helper.exists() and (not rebuild or self._helper_built_at >= self._newest_source_mtime()):
            return None
        proc = _run(["go", "build", "-o", str(self.helper), "./cmd/benchoumv"], cwd=self.dir)
        if proc.returncode != 0:
            lines = ((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()
            return {"error": {"code": -32002, "message": "BUILD_ERROR: " + (lines[-1] if lines else "build failed")[:300]}}
        self._helper_built_at = time.time()
        # A rebuilt binary must serve the next call: the warm process is stale.
        self._stop_helper()
        return None

    def oumv(self, method: str, params: Dict[str, Any]) -> Any:
        # verify/observe/understand must see the edited sources; getSource and L3
        # read files directly, so they can reuse the last good binary.
        live = method in ("oumv/verify", "oumv/understand") or (
            method == "oumv/observe" and str(params.get("level") or "") != "L3"
        )
        failure = self._ensure_helper(rebuild=live)
        if failure:
            return failure
        # Wire 1.11.0: a metered runtime requires the handshake session.
        return self._helper_request(method, params)

    def _helper_process(self) -> Optional[subprocess.Popen]:
        if self._helper_proc is not None and self._helper_proc.poll() is None:
            return self._helper_proc
        self._stop_helper()
        try:
            proc = subprocess.Popen(
                [str(self.helper)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=str(self.dir),
                env={**os.environ, "APP_ENV": "development"},
            )
        except OSError:
            return None
        assert proc.stdin is not None and proc.stdout is not None
        lines: "queue.Queue[str]" = queue.Queue()
        def _pump(stream: Any = proc.stdout, sink: "queue.Queue[str]" = lines) -> None:
            try:
                for chunk in iter(stream.readline, ""):
                    sink.put(chunk)
            finally:
                sink.put("")
        threading.Thread(target=_pump, daemon=True).start()
        if proc.stderr is not None:
            def _drain(stream: Any = proc.stderr, sink: List[str] = self._helper_stderr) -> None:
                for chunk in iter(stream.readline, ""):
                    sink.append(chunk.rstrip())
                    del sink[:-20]
            threading.Thread(target=_drain, daemon=True).start()
        self._helper_proc = proc
        self._helper_lines = lines
        # Wire 1.11.0: a metered runtime requires the handshake session; it lives
        # as long as the process, so it is issued once per workspace.
        body = self._helper_send("oumv/handshake", {"protocolVersion": "1.11.0"})
        result = body.get("result")
        if isinstance(result, dict) and result.get("sessionId"):
            self._helper_session = str(result["sessionId"])
        return proc

    def _helper_send(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        proc = self._helper_proc
        lines = self._helper_lines
        if proc is None or lines is None or proc.stdin is None:
            return {"error": {"message": "oumv helper is not running"}}
        self._helper_req_id += 1
        request = {"jsonrpc": "2.0", "id": self._helper_req_id, "method": method, "params": params}
        try:
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            return {"error": {"message": f"oumv helper is not running: {exc}"}}
        try:
            line = lines.get(timeout=HELPER_TIMEOUT_SECONDS).strip()
        except queue.Empty:
            line = ""
        if not line:
            tail = (self._helper_stderr[-1] if self._helper_stderr else "")[:200]
            self._stop_helper()
            return {"error": {"message": f"oumv helper produced no output: {tail}"}}
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return {"error": {"message": f"invalid JSON from helper: {line[:200]}"}}

    def _helper_request(self, method: str, params: Dict[str, Any]) -> Any:
        # One warm helper process serves every call; the JSON-RPC session lives in
        # that process, so the handshake happens once and the session id is reused.
        for attempt in (1, 2):
            if self._helper_process() is None:
                return {"error": "cannot start the oumv helper"}
            call_params = dict(params)
            if method not in ("oumv/handshake", "oumv/disconnect") and "sessionId" not in call_params and self._helper_session:
                call_params["sessionId"] = self._helper_session
            payload = self._helper_send(method, call_params)
            error = payload.get("error")
            if attempt == 1 and error:
                message = str(error.get("message", "") if isinstance(error, dict) else error)
                # A dead or restarted process invalidates the session: restart once.
                if "session" in message.lower() or "not running" in message or "no output" in message:
                    self._stop_helper()
                    continue
            if error:
                return {"error": error}
            result = payload.get("result")
            if isinstance(result, dict):
                self._remember_read_window(method, result)
            return result
        return {"error": {"message": "oumv helper failed after a restart"}}

    # ---- read windows & scoped retries ------------------------------------
    def _window_key(self, path: str) -> str:
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.dir / candidate
        return os.path.normpath(str(candidate))

    def _remember_read_window(self, method: str, result: Dict[str, Any]) -> None:
        if method == "oumv/observe" and isinstance(result.get("data"), dict):
            data = result["data"]
            source = "data.source" in data
        elif method == "oumv/getSource" and "source" in result:
            data = result
            source = True
        else:
            return
        if not source:
            return
        path = data.get("path")
        start, end = data.get("startLine"), data.get("endLine")
        if not path or not isinstance(start, int) or not isinstance(end, int) or end < start:
            return
        self._read_windows[self._window_key(str(path))] = (start, end)

    def apply_edit_scoped(
        self,
        path: str,
        expected_version: str,
        mode: str = "",
        replacement: str = "",
        symbol: str = "",
        hunks: Optional[List[Dict[str, Any]]] = None,
        verify: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """applyEdit with deterministic window filling and one -32011 recovery.

        Before the first attempt a hunk that omits startLine/endLine inherits the
        window this agent just read (observe L3 / getSource): the model means those
        lines even when it does not say so, and a scoped hunk is what `-32009
        target_not_found` cannot help with — the text itself was wrong, so that
        error is never retried here.

        If the target genuinely repeats, the runtime answers `-32011 target_not_unique`
        with the occurrence lines. When exactly one of them lies inside the window,
        retry with that window. Two candidates are never resolved by guessing: the
        error goes back to the model instead.
        """
        effective_hunks = hunks
        prefilled: List[Dict[str, int]] = []
        window = self._read_windows.get(self._window_key(path))
        if mode == "patch" and hunks and window:
            effective_hunks, prefilled = fill_missing_hunk_windows(hunks, window)
            if not prefilled:
                effective_hunks = hunks
        params: Dict[str, Any] = {
            "path": path,
            "expectedVersion": expected_version,
            **({"mode": mode} if mode else {}),
            **({"replacement": replacement} if replacement else {}),
            **({"symbol": symbol} if symbol else {}),
            **({"hunks": effective_hunks} if effective_hunks else {}),
            **({"verify": verify} if verify else {}),
        }
        result = self.oumv("oumv/applyEdit", params)
        if prefilled and isinstance(result, dict) and not result.get("error"):
            result = dict(result)
            result["prefilledWindows"] = {
                "source": "last observe L3 / getSource window",
                "hunks": prefilled,
            }
        error = result.get("error") if isinstance(result, dict) else None
        if mode == "patch" and isinstance(error, dict) and error.get("code") == -32011:
            data = dict(error.get("data") or {})
            if not data.get("reason") and "not_unique" in str(error.get("message", "")):
                data["reason"] = "target_not_unique"
            chosen = choose_scoped_hunk(effective_hunks, data, window)
            if chosen is not None:
                scoped_hunks, scope = chosen
                retry = self.oumv("oumv/applyEdit", {**params, "hunks": scoped_hunks})
                if isinstance(retry, dict) and not retry.get("error"):
                    annotated = dict(retry)
                    annotated["autoScoped"] = {
                        **scope,
                        "source": "unique occurrence inside the last observe L3 window",
                    }
                    return annotated
        return result

    def tokensafe_tool_schemas(self) -> Optional[List[Dict[str, Any]]]:
        """The product's own `tools/list`, renamed to the arm's stable aliases.

        `oumv` is excluded: it is a different product surface and would let this arm
        call the protocol runtime the third arm is measuring. `repo_map` and
        `session_context` are excluded too: the arm's prompt tells the model to skip
        repo_map, and advertising a tool it is told not to use is pure per-request
        schema cost (v8: 5 020 input/call vs 2 657 on the 3-tool oumv arm).
        """
        if self._mcp is None:
            self._mcp = tokensafe_mcp.open_client(self.dir)
        if self._mcp is None:
            return None
        live = self._mcp.tool_schemas(exclude={"oumv", "repo_map", "session_context"})
        if not live:
            return None
        renamed = []
        for tool in live:
            clone = json.loads(json.dumps(tool))
            real = clone["function"]["name"]
            clone["function"]["name"] = TOKENSAFE_ALIASES.get(real, real)
            renamed.append(clone)
        return renamed

    def tokensafe(self, name: str, arguments: Dict[str, Any]) -> Any:
        if self._mcp is None:
            self._mcp = tokensafe_mcp.open_client(self.dir)
        if self._mcp is None:
            return {"error": "TokenSafe MCP is unavailable"}
        return self._mcp.call(name, arguments)

    def cleanup(self) -> None:
        self._stop_helper()
        if self._mcp is not None:
            self._mcp.close()
            self._mcp = None
        shutil.rmtree(self.dir.parent, ignore_errors=True)


# ---- tool schemas ---------------------------------------------------------

BASE_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files under a workspace-relative path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory, default '.'"},
                    "depth": {"type": "integer", "description": "Max depth 0-4"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a line range of a workspace file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start": {"type": "integer"},
                    "end": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Replace a sandbox Go file (benchmark/sandboxes/**/*.go only).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Case-insensitive substring search across workspace .go files, returns path:line hits.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "path": {"type": "string", "description": "Relative directory, default '.'"},
                    "max_hits": {"type": "integer", "description": "Default 40, max 100"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run an allowlisted Go command (go test ./benchmark…, go build ./…, go vet ./benchmark…).",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
]

TOKENSAFE_TOOLS: List[Dict[str, Any]] = BASE_TOOLS + [
    {
        "type": "function",
        "function": {
            "name": "ts_smart_read_file",
            "description": "TokenSafe AST-skeleton reader: a compact symbol view (~90% fewer tokens than the file).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "symbol": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ts_scoped_search",
            "description": "TokenSafe scoped search returning file:line hits inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "path": {"type": "string", "description": "Relative directory, default '.'"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ts_apply_edits",
            "description": (
                "TokenSafe surgical editor: replaces exact snippets (hunks of {target, replacement}) "
                "and runs `verify` after the edit, returning a one-line pass/fail."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string", "description": "Exact snippet to replace"},
                                "replacement": {"type": "string", "description": "Replacement snippet"},
                            },
                            "required": ["target", "replacement"],
                        },
                    },
                    "verify": {"type": "string", "description": "Shell command to run after the edit"},
                },
                "required": ["path", "edits"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ts_repo_map",
            "description": "TokenSafe architecture map: god nodes / high-dependency files, or an API surface.",
            "parameters": {
                "type": "object",
                "properties": {"view": {"type": "string", "enum": ["graph", "api", "tree"]}},
                "required": ["view"],
            },
        },
    },
]

OUMV_TOOLS: List[Dict[str, Any]] = BASE_TOOLS + [
    {
        "type": "function",
        "function": {
            "name": "oumv_observe",
            "description": "OUMV observe: L0 pulse, L1 endpoint surface, L2 endpoint contract, L3 source, L4 traces.",
            "parameters": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["L0", "L1", "L2", "L3", "L4"]},
                    "target": {"type": "string", "description": "e.g. 'GET /api/products' or 'path#symbol'"},
                },
                "required": ["level"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "oumv_getSource",
            "description": "OUMV source read with the sha256 OCC version token. Optional startLine/endLine read one line range; ifVersion returns the token unchanged when it still matches (a cheap freshness check).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "symbol": {"type": "string"},
                    "startLine": {"type": "integer", "description": "1-based first line of the range to return"},
                    "endLine": {"type": "integer", "description": "1-based last line of the range to return"},
                    "ifVersion": {
                        "type": "string",
                        "description": "Version you already hold; the runtime can answer 'unchanged' instead of re-sending bytes",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "oumv_applyEdit",
            "description": (
                "OUMV guarded edit: applies only if `expectedVersion` matches the file on disk. "
                "mode='patch' splices hunks (cheapest — the file is never re-sent); mode='symbol' "
                "replaces one declaration; mode='replace' rewrites the whole file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "expectedVersion": {"type": "string", "description": "version from oumv_observe L3 or oumv_getSource"},
                    "mode": {"type": "string", "enum": ["patch", "symbol", "replace"]},
                    "hunks": {
                        "type": "array",
                        "description": (
                            "mode='patch': exact snippets to splice, applied in order. `target` must be copied "
                            "verbatim from the observe L3 slice (the current, broken code). Every hunk should "
                            "carry startLine/endLine from that slice: without them a snippet that occurs more "
                            "than once is rejected with -32011 (the error carries the occurrence lines and a "
                            "scoped retry)."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string", "description": "Exact snippet from the source"},
                                "replacement": {"type": "string", "description": "Replacement snippet"},
                                "startLine": {
                                    "type": "integer",
                                    "description": "1-based first line to search, from observe L3; makes a repeated target unique",
                                },
                                "endLine": {"type": "integer", "description": "1-based last line to search"},
                                "replaceAll": {
                                    "type": "boolean",
                                    "description": "Replace every occurrence of the target inside the window instead of requiring one",
                                },
                            },
                            "required": ["target", "replacement"],
                        },
                    },
                    "replacement": {"type": "string", "description": "New content, or the new declaration body for mode='symbol'"},
                    "symbol": {"type": "string", "description": "Declaration to replace when mode='symbol'"},
                    "verify": {
                        "type": "object",
                        "description": (
                            "Run this verify request in the same call after the edit (needs runtime capability "
                            "mutate.inlineVerify): one call returns the edit and its verdict."
                        ),
                        "properties": {
                            "target": {"type": "string", "description": "Endpoint to probe, e.g. 'POST /api/products'"},
                            "action": {"type": "string", "description": "Verify action label, e.g. 'probe'"},
                            "payload": {"type": "object", "description": "JSON body, copied from the repro"},
                            "sandbox": {
                                "type": "object",
                                "description": "Optional transactional dry run; mode='rollback' runs the request and rolls the database back",
                                "properties": {"mode": {"type": "string", "enum": ["rollback"]}},
                            },
                        },
                        "required": ["target"],
                    },
                },
                "required": ["path", "expectedVersion"],
            },
        },
    },
]


# The product's tool names -> the arm's stable aliases (the prompts use these).
TOKENSAFE_ALIASES = {
    "smart_read_file": "ts_smart_read_file",
    "scoped_search": "ts_scoped_search",
    "apply_edits": "ts_apply_edits",
    "repo_map": "ts_repo_map",
    "session_context": "ts_session_context",
    "run_helper": "ts_run_helper",
}


def build_arm(ws: GoWorkspace, arm: str) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
    """What one arm sees: prompt, tool schemas and dispatcher, decided in one place.

    For the `tokensafe` arm the schemas come from the server's own `tools/list` (falling
    back to the hand-written aliases only when the CLI is missing), so the measured arm
    pays the schema cost a real session pays.
    """
    if arm == "tokensafe":
        live = ws.tokensafe_tool_schemas()
        tools = BASE_TOOLS + (live if live else TOKENSAFE_TOOLS[len(BASE_TOOLS):])
        dispatcher: Dict[str, Any] = {
            "list_files": ws.list_files,
            "read_file": ws.read_file,
            "write_file": ws.write_file,
            "search_files": ws.search_files,
            "run_command": ws.run_command,
        }
        reverse = {alias: real for real, alias in TOKENSAFE_ALIASES.items()}
        for tool in tools[len(BASE_TOOLS):]:
            alias = tool["function"]["name"]
            real = reverse.get(alias, alias)
            dispatcher[alias] = (lambda r: lambda **kwargs: ws.tokensafe(r, kwargs))(real)
        return SYSTEM_TOKENSAFE, tools, dispatcher
    if arm == "oumv":
        return SYSTEM_OUMV, OUMV_TOOLS, registry(ws, arm)
    if arm == "baseline-parity":
        return SYSTEM_BASELINE_PARITY, BASE_TOOLS, registry(ws, arm)
    return SYSTEM_BASELINE, BASE_TOOLS, registry(ws, arm)


def registry(ws: GoWorkspace, arm: str) -> Dict[str, Any]:
    tools: Dict[str, Any] = {
        "list_files": ws.list_files,
        "read_file": ws.read_file,
        "write_file": ws.write_file,
        "search_files": ws.search_files,
        "run_command": ws.run_command,
    }
    if arm == "tokensafe":
        tools.update({
            "ts_smart_read_file": lambda path, symbol="": ws.tokensafe(
                "smart_read_file", {"path": path, **({"symbol": symbol} if symbol else {})}
            ),
            "ts_scoped_search": lambda query, path=".": ws.tokensafe(
                "scoped_search", {"query": query, "path": path, "max_results": 20}
            ),
            "ts_apply_edits": lambda path, edits, verify="": ws.tokensafe(
                "apply_edits",
                {
                    "edits": [{"path": path, "hunks": edits}],
                    **({"verify": verify} if verify else {}),
                },
            ),
            "ts_repo_map": lambda view="graph": ws.tokensafe("repo_map", {"view": view, "project_path": "."}),
        })
    if arm == "oumv":
        tools.update({
            "oumv_observe": lambda level, target="": ws.oumv("oumv/observe", {"level": level, "target": target}),
            "oumv_getSource": lambda path, symbol="", startLine=None, endLine=None, ifVersion="": ws.oumv(
                "oumv/getSource",
                {
                    "path": path,
                    "symbol": symbol,
                    **({"startLine": startLine} if startLine is not None else {}),
                    **({"endLine": endLine} if endLine is not None else {}),
                    **({"ifVersion": ifVersion} if ifVersion else {}),
                },
            ),
            "oumv_applyEdit": lambda path, expectedVersion, mode="", replacement="", symbol="", hunks=None, verify=None: ws.apply_edit_scoped(
                path,
                expectedVersion,
                mode=mode,
                replacement=replacement,
                symbol=symbol,
                hunks=hunks,
                verify=verify,
            ),
            "oumv_verify": lambda target, payload=None: ws.oumv(
                "oumv/verify", {"target": target, "action": "probe", "payload": payload}
            ),
            "oumv_understand": lambda query, target: ws.oumv("oumv/understand", {"query": query, "target": target}),
        })
    return tools


SYSTEM_BASELINE = (
    "You are a senior Go engineer working in a small Go module. Use search_files to locate code, "
    "read_file to inspect it, write_file to fix it, and run_command to verify. Tests and the oracle are "
    "read-only. Make the smallest correct change; stop as soon as the oracle passes."
)
# Same procedural guidance the tokensafe arm gets (loop, exact slices, stop rule, read-only
# tests/oracle), phrased for the bare toolset: the parity baseline arm isolates how much of
# the measured gap is the tool versus knowing this workflow.
SYSTEM_BASELINE_PARITY = (
    "You are a senior Go engineer working in a small Go module. The bug report has a repro; "
    "stop as soon as the oracle passes. Loop: (1) find the route handler from the repro in ONE "
    "search_files call (search for the METHOD and path), then read the handler file once with read_file; "
    "the handler body and the names it calls are in that slice — locate a callee declared in another "
    "file by name with search_files, one call is enough. Every slice is exact file text: copy it "
    "verbatim, without re-reading to check. "
    "(2) fix the handler with write_file (smallest correct change; never rewrite the whole file); "
    "(3) run_command the oracle command printed in the task; stop when it passes; if it fails, read "
    "the reported line and repeat (1)-(2). "
    "The oracle and the tests are READ-ONLY and do not show the fix: never open benchmark_test.go, "
    "any *_test.go file, or anything under benchmark/ — the oracle command already prints its verdict. "
    "Do not search for a callee already located."
)
SYSTEM_TOKENSAFE = (
    "You are a senior Go engineer working in a small Go module. The bug report has a repro; "
    "stop as soon as the oracle passes. Loop: (1) ts_smart_read_file(endpoint=<\"METHOD /path\" from the "
    "repro>) → the handler body, its file, its line range and the whole-file version in ONE call; when the "
    "route is registered in several apps the response lists each and shows all of them. "
    "(2) if the defect is in a callee named on the response's `calls:` line, read it with "
    "ts_smart_read_file(path=<that path>, symbol=<name>) — a symbol declared in another file is inlined in "
    "the same response, so one call is enough. Every slice is exact file text: use it verbatim as the hunk "
    "target, without re-reading to check. "
    "(3) ts_apply_edits with edits=[{path, hunks:[{target: exact snippet, replacement: fix, "
    'start_line: the L from the slice}]}] plus verify="auto" → edit and verdict in one call; '
    "(4) if verify fails, fix the reported line and repeat (1)-(3). "
    "Use ts_scoped_search only when the repro names no route. Skip ts_repo_map. Prefer these over "
    "list_files/read_file; never rewrite a whole file. "
    "The oracle and the tests are READ-ONLY and do not show the fix: never open benchmark_test.go, "
    "any *_test.go file, or anything under benchmark/ — verify=\"auto\" already runs the oracle and "
    "prints its verdict. Do not search for a callee the slice's `calls:` line already located."
)

SYSTEM_OUMV = (
    "You are a senior Go engineer in a small Go module that exposes the OUMV runtime. "
    "The repro names the endpoint; go straight to its handler and stop when the oracle passes. "
    "(1) oumv_observe L3 with the endpoint (\"POST /api/products\"), one call, never L2: the payload has the "
    "handler source, its path, startLine/endLine, the OCC version, and `calls`: [{name, file, line}] for "
    "same-package declarations it calls. "
    "(2) If the fix is in a callee, read it once: oumv_getSource(path=<file from calls>, symbol=<name>). Use "
    "paths exactly as the payload prints them; never strip a directory. Do not search for a name the payload "
    "already located, and do not read the oracle or the tests. "
    "(3) oumv_applyEdit with that path, expectedVersion, mode=\"patch\" and hunks=[{target: THE EXACT TEXT AS IT "
    "APPEARS IN THE SLICE, the current, broken code copied verbatim with its whitespace, never the fixed code; "
    "replacement; startLine and endLine from the slice}]. Every hunk MUST carry startLine and endLine. "
    "(4) On -32009 the target is absent: rebuild it from error.data.nearest, error.data.occurrences or "
    "error.data.suggestedWindow (or mode=\"symbol\" + symbol) and retry once. "
    "(5) Verify in the same call ONLY for a stateless task: oumv_applyEdit(verify={target: <endpoint>, action: "
    "\"probe\", payload: <from the repro>}). A task whose repro needs a second request in the same process (a "
    "duplicate key, a retry after the first call) is stateful: inline verify probes one request and would "
    "report a false failure there, so run the oracle with run_command instead. "
    "Do not fetch whole files, do not use write_file, and avoid list_files/read_file. Tests are read-only."
)


def task_prompt(task_id: str) -> str:
    task = TASKS[task_id]
    if task.get("context_trap"):
        return (
            f"The order API has a regression: {task['symptom']}\n"
            f"Repro: {task['repro']}\n"
            "The cause is not necessarily in the route handler. Trace the request into the shared packages and fix the cause. "
            "Verification: `go test ./benchmark -run TestGroundTruthOracleVanilla -count=1` must pass all 12 assertions. "
            "Do not modify tests or the oracle."
        )
    return (
        f"The order API has a regression: {task['symptom']}\n"
        f"Repro: {task['repro']}\n"
        "Find the cause and fix the handler code. "
        "Verification: `go test ./benchmark -run TestGroundTruthOracleVanilla -count=1` must pass all 12 assertions. "
        "Do not modify tests, the oracle, or the database package."
    )
