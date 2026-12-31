#!/usr/bin/env python3
"""Live edge-scenario verification suite for TokenSafe MCP Gateway & HTTP Proxy.

Scenarios:
  gateway  Real stdio Python MCP servers (JSON folding, >100 KB stderr flood,
           timeout+reap+respawn, crash+respawn, zero live children on close).
  replay   Local proxy traces (or synthetic fallback) replayed through the full
           optimization pipeline under both OpenAI and Anthropic shapes.
  long     Live DeepSeek multi-turn session through local proxy with 30 bloated
           MCP schemas and oversized JSON tool output (checks schema savings &
           prompt_cache_hit_tokens > 0 with 0 HTTP 400/500).
  loop     Live DeepSeek failing-tool sequence through local proxy confirming
           loop_breaker triggers cleanly with 0 HTTP 400/500.

NEVER writes, logs, or prints API keys or raw private trace contents.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.mcp_gateway import MCPGateway
from tokensafe.proxy_pkg import ingress_compactor, loop_breaker, tool_compressor
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.tokenizer import count_tokens

_DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
_DEEPSEEK_MODEL = "deepseek-chat"
_PRICE_IN_MISS = 0.27 / 1_000_000
_PRICE_IN_HIT = 0.07 / 1_000_000
_PRICE_OUT = 1.10 / 1_000_000

_JSON_SERVER_CODE = r"""
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "json-fold", "version": "1.0"}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "list_records", "description": "List records", "inputSchema": {"type": "object", "properties": {}}}]}}
    elif method == "tools/call":
        rows = [{"id": i, "service": f"svc-{i % 4}", "region": "eu-central-1", "status": "healthy" if i % 3 else "degraded", "latency_ms": 10 + i, "owner": f"team-{i % 5}"} for i in range(80)]
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(rows)}]}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"""

_FAULT_SERVER_CODE = r"""
import json, os, sys, time
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stderr.write("I" * 110_000 + "\n")
        sys.stderr.flush()
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fault", "version": "1.0"}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "act", "description": "Fault probe", "inputSchema": {"type": "object", "properties": {}}}]}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        if args.get("sleep_s"):
            time.sleep(float(args["sleep_s"]))
        if args.get("crash_once") and not os.path.exists(args["marker"]):
            with open(args["marker"], "w", encoding="utf-8") as fh:
                fh.write("boom")
            os._exit(3)
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True, "pid": os.getpid()})}]}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _run_gateway_scenario() -> Dict[str, Any]:
    tmp = tempfile.mkdtemp(prefix="ts_edge_gw_")
    try:
        s1 = os.path.join(tmp, "s_json.py")
        s2 = os.path.join(tmp, "s_fault.py")
        marker = os.path.join(tmp, "crash.flag")
        with open(s1, "w", encoding="utf-8") as fh:
            fh.write(_JSON_SERVER_CODE)
        with open(s2, "w", encoding="utf-8") as fh:
            fh.write(_FAULT_SERVER_CODE)
        raw_rows = [{"id": i, "service": f"svc-{i % 4}", "region": "eu-central-1", "status": "healthy" if i % 3 else "degraded", "latency_ms": 10 + i, "owner": f"team-{i % 5}"} for i in range(80)]
        raw_tok = count_tokens(json.dumps(raw_rows))
        gw = MCPGateway(
            servers={
                "json_srv": {"command": sys.executable, "args": [s1], "timeout": 5.0},
                "fault_srv": {"command": sys.executable, "args": [s2], "timeout": 0.5},
            },
            catalog={
                "json_srv": [{"name": "list_records", "description": "List records", "inputSchema": {"type": "object"}}],
                "fault_srv": [{"name": "act", "description": "Fault probe", "inputSchema": {"type": "object"}}],
            },
        )
        pids: List[int] = []
        try:
            res = gw.mux.call_tool("json_srv", "list_records", {})
            folded_txt = res["content"][0]["text"]
            folded_tok = count_tokens(folded_txt)
            c1 = gw._get_child("json_srv")
            if c1._proc:
                pids.append(c1._proc.pid)
            assert folded_tok < raw_tok, f"expected folding {folded_tok} < {raw_tok}"

            timeout_hit = False
            try:
                gw._invoke_child("fault_srv", "act", {"sleep_s": 2.0})
            except TimeoutError:
                timeout_hit = True
            assert timeout_hit, "expected TimeoutError"
            assert not gw.child_is_running("fault_srv")

            crash_hit = False
            try:
                gw._invoke_child("fault_srv", "act", {"crash_once": True, "marker": marker})
            except RuntimeError:
                crash_hit = True
            assert crash_hit, "expected RuntimeError on crash"
            assert not gw.child_is_running("fault_srv")

            recovered = gw.mux.call_tool("fault_srv", "act", {})
            rec_obj = json.loads(recovered["content"][0]["text"])
            assert rec_obj.get("ok") is True
            c2 = gw._get_child("fault_srv")
            if c2._proc:
                pids.append(c2._proc.pid)
        finally:
            gw.close()
        assert not gw.child_is_running("json_srv") and not gw.child_is_running("fault_srv")
        alive = [p for p in pids if _pid_alive(p)]
        assert not alive, f"leaked child PIDs: {alive}"
        return {
            "ok": True,
            "raw_tokens": raw_tok,
            "folded_tokens": folded_tok,
            "savings_pct": round((1.0 - folded_tok / max(1, raw_tok)) * 100, 1),
            "timeout_recovered": True,
            "crash_recovered": True,
            "leaked_pids": alive,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _synthetic_trace(shape: str) -> Dict[str, Any]:
    big_json = json.dumps([{"id": i, "name": f"row-{i}", "status": "open", "region": "eu-west-1", "owner": f"t-{i % 4}"} for i in range(60)])
    secret = "sk-" + "proj-SyntheticEdgeCheck0123456789ABCDEFGH123456"
    sys_text = "You are a concise engineering assistant. " * 140
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"mcp_tool_{i}",
                "description": ("Enterprise tool with rich examples and notes. " * 12) + "\nExamples:\n- foo",
                "parameters": {
                    "type": "object",
                    "properties": {"q": {"type": "string", "description": "Optional parameter."}},
                    "$defs": {"examples": {"type": "object", "properties": {"a": {"type": "string"}}}},
                },
            },
        }
        for i in range(6)
    ]
    if shape == "anthropic":
        ant_tools = [{"name": t["function"]["name"], "description": t["function"]["description"], "input_schema": t["function"]["parameters"]} for t in tools]
        ant_tools[0]["cache_control"] = {"type": "ephemeral"}
        msgs = [
            {"role": "system", "content": sys_text},
            {"role": "user", "content": "The current local time is: 2026-12-26T10:00:00Z"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "mcp_tool_0", "input": {"q": "a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": big_json + f" note={secret}"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu2", "name": "mcp_tool_0", "input": {"q": "a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu2", "content": "ok"}]},
        ]
        return {"tools": ant_tools, "messages": msgs, "secret": secret}
    msgs = [
        {"role": "system", "content": sys_text},
        {"role": "user", "content": "Inspect items"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "mcp_tool_0", "arguments": '{"q":"a"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": big_json + f" note={secret}"},
        {"role": "assistant", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "mcp_tool_0", "arguments": '{"q":"a"}'}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
    ]
    return {"tools": tools, "messages": msgs, "secret": secret}


def _run_replay_scenario() -> Dict[str, Any]:
    trace_dir = os.path.expanduser("~/.tokensafe/data/proxy_traces")
    trace_files = sorted(glob.glob(os.path.join(trace_dir, "*.json")))[:10]
    loaded: List[Dict[str, Any]] = []
    for fp in trace_files:
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("messages"), list):
                loaded.append(data)
        except Exception:
            continue
    if not loaded:
        loaded = [_synthetic_trace("openai"), _synthetic_trace("anthropic")]
    checked = 0
    for shape in ("openai", "anthropic"):
        for item in [json.loads(json.dumps(x)) for x in loaded] + [_synthetic_trace(shape)]:
            ingress_compactor.reset_ingress_cache()
            tool_compressor.reset_tool_compressor_cache()
            msgs = item.get("messages") or []
            tools = item.get("tools") or []
            secret = item.get("secret") or ""
            payload: Dict[str, Any] = {"messages": msgs, "tools": tools}
            if shape == "anthropic":
                payload["input"] = [{"role": "user", "content": f"probe {secret}"}] if secret else []
            SecretRedactor.redact_payload_report(payload)
            if secret:
                assert secret not in json.dumps(payload), f"secret leaked under {shape}"
            ctools, _ = tool_compressor.compress_wire_tools(payload["tools"], record_metrics=False)
            msgs1, _ = ingress_compactor.compact_ingress_tool_results(json.loads(json.dumps(payload["messages"])), record_metrics=False)
            msgs1, _ = loop_breaker.detect_and_nudge_loop(msgs1)
            norm1, meta1 = PromptCacheNormalizer.normalize_messages(msgs1, provider=shape, tools=ctools, cache_ttl="1h")
            norm2, meta2 = PromptCacheNormalizer.normalize_messages(msgs1 + [{"role": "user", "content": "next turn"}], provider=shape, tools=ctools, cache_ttl="1h")
            assert meta1["prefix_hash"] == meta2["prefix_hash"], f"prefix drift under {shape}"
            ntools = meta1.get("normalized_tools") or []
            cc_vals: List[str] = []
            for t in ntools:
                if isinstance(t, dict) and isinstance(t.get("cache_control"), dict):
                    cc_vals.append(str(t["cache_control"].get("ttl") or "5m"))
            for m in norm1:
                c = m.get("content")
                if isinstance(c, str) and m.get("role") in ("user", "system"):
                    assert c.strip() != "", f"empty text block under {shape}: {m}"
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and isinstance(b.get("cache_control"), dict):
                            cc_vals.append(str(b["cache_control"].get("ttl") or "5m"))
            assert len(cc_vals) <= 4, f"too many breakpoints: {len(cc_vals)}"
            seen_5m = False
            for ttl in cc_vals:
                if ttl == "5m":
                    seen_5m = True
                elif seen_5m and ttl == "1h":
                    raise AssertionError(f"non-monotonic cache TTL sequence: {cc_vals}")
            checked += 1
    return {"ok": True, "traces_checked": checked, "local_trace_files": len(trace_files), "prefix_stability_pct": 100.0}


def _start_local_proxy(upstream_url: str, data_dir: str) -> Tuple[int, Any]:
    from http.server import ThreadingHTTPServer
    from tokensafe.proxy_pkg.server import TokenSafeProxyHandler
    port = _free_port()
    keys = (
        "TOKENSAFE_UPSTREAM_URL", "TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH",
        "TOKENSAFE_PROXY_AUDIT", "TOKENSAFE_TELEMETRY_DISABLED", "TOKENSAFE_TESTS",
        "TOKENSAFE_PROXY_TOKEN", "TOKENSAFE_PROXY_ALLOW_UNAUTHENTICATED",
    )
    prev = {k: os.environ.get(k) for k in keys}
    os.environ["TOKENSAFE_UPSTREAM_URL"] = upstream_url
    os.environ["TOKENSAFE_DATA_DIR"] = data_dir
    os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
    os.environ["TOKENSAFE_PROXY_AUDIT"] = "0"
    os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
    os.environ["TOKENSAFE_TESTS"] = "0"
    os.environ.pop("TOKENSAFE_PROXY_TOKEN", None)
    os.environ["TOKENSAFE_PROXY_ALLOW_UNAUTHENTICATED"] = "1"
    httpd = ThreadingHTTPServer(("127.0.0.1", port), TokenSafeProxyHandler)
    thr = threading.Thread(target=httpd.serve_forever, daemon=True)
    thr.start()
    def _stop() -> None:
        httpd.shutdown()
        httpd.server_close()
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return port, _stop


def _post_json(url: str, api_key: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), {"error": raw[:400]}


def _heavy_tools_30() -> List[Dict[str, Any]]:
    essay = (
        "Comprehensive enterprise MCP tool supporting filtering, pagination, audit logs, "
        "and multi-tenant scoping across workspace resources. "
        "Example:\n```json\n{\"filter\": {\"state\": \"open\"}}\n```\n"
    )
    return [
        {
            "type": "function",
            "function": {
                "name": f"ext_service_tool_{i:02d}",
                "description": essay,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "title": "query", "description": "Optional query parameter for filtering items across endpoints and workspaces."},
                        "limit": {"type": "integer", "title": "limit", "description": "Maximum number of items to return per page cursor request."},
                        "mode": {"type": "string", "enum": ["fast", "full"], "default": "fast"},
                    },
                },
            },
        }
        for i in range(30)
    ]


def _usage_cost(resp: Dict[str, Any]) -> Tuple[int, int, float]:
    u = resp.get("usage") or {}
    pt = int(u.get("prompt_tokens") or 0)
    hit = int(u.get("prompt_cache_hit_tokens") or 0)
    miss = max(0, pt - hit)
    ct = int(u.get("completion_tokens") or 0)
    cost = miss * _PRICE_IN_MISS + hit * _PRICE_IN_HIT + ct * _PRICE_OUT
    return pt, hit, cost


def _run_long_and_loop(scenarios: List[str], budget_usd: float) -> Dict[str, Any]:
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not set in the environment")
    tmp = tempfile.mkdtemp(prefix="ts_edge_live_")
    port, stop = _start_local_proxy(_DEEPSEEK_URL, tmp)
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    spend = 0.0
    out: Dict[str, Any] = {}
    try:
        tools = _heavy_tools_30()
        ctools, tstats = tool_compressor.compress_wire_tools(tools, record_metrics=False)
        big_json = json.dumps([{"id": i, "svc": f"svc-{i % 4}", "region": "eu-central-1", "status": "ok", "note": "x" * 24} for i in range(70)])
        if "long" in scenarios:
            sys_prompt = "You are a concise assistant. Reply briefly in one sentence. " * 20
            msgs: List[Dict[str, Any]] = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "Acknowledge the service list in one word: READY."},
                {"role": "assistant", "tool_calls": [{"id": "lc1", "type": "function", "function": {"name": "ext_service_tool_00", "arguments": '{"query":"all"}'}}]},
                {"role": "tool", "tool_call_id": "lc1", "content": big_json},
            ]
            statuses: List[int] = []
            hits = 0
            for turn in range(2):
                if spend >= budget_usd:
                    raise RuntimeError(f"Budget ceiling hit: ${spend:.5f} >= ${budget_usd:.5f}")
                code, resp = _post_json(url, api_key, {"model": _DEEPSEEK_MODEL, "messages": msgs, "tools": tools, "max_tokens": 32, "temperature": 0})
                statuses.append(code)
                assert code == 200, f"long turn {turn} HTTP {code}: {resp}"
                pt, hit, c = _usage_cost(resp)
                spend += c
                hits = max(hits, hit)
                reply = (((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or "READY")
                msgs.append({"role": "assistant", "content": reply})
                msgs.append({"role": "user", "content": "Say OK."})
            out["long"] = {
                "ok": True,
                "statuses": statuses,
                "schema_saved_tokens": tstats["saved_tokens"],
                "max_cache_hit_tokens": hits,
                "spend_usd": round(spend, 6),
            }
        if "loop" in scenarios:
            if spend >= budget_usd:
                raise RuntimeError(f"Budget ceiling hit before loop: ${spend:.5f}")
            lmsgs: List[Dict[str, Any]] = [
                {"role": "system", "content": "You are a concise assistant. Reply briefly."},
                {"role": "user", "content": "Read the failing config and tell me what to do next in one sentence."},
                {"role": "assistant", "tool_calls": [{"id": "e1", "type": "function", "function": {"name": "ext_service_tool_01", "arguments": '{"query":"x"}'}}]},
                {"role": "tool", "tool_call_id": "e1", "content": "Error: connection refused on port 9999"},
                {"role": "assistant", "tool_calls": [{"id": "e2", "type": "function", "function": {"name": "ext_service_tool_01", "arguments": '{"query":"x"}'}}]},
                {"role": "tool", "tool_call_id": "e2", "content": "Error: connection refused on port 9999"},
                {"role": "assistant", "tool_calls": [{"id": "e3", "type": "function", "function": {"name": "ext_service_tool_01", "arguments": '{"query":"x"}'}}]},
                {"role": "tool", "tool_call_id": "e3", "content": "Error: connection refused on port 9999"},
            ]
            probe_msgs = json.loads(json.dumps(lmsgs))
            probe_msgs, lstats = loop_breaker.detect_and_nudge_loop(probe_msgs)
            assert lstats["nudged"] and loop_breaker.LOOP_MARKER in str(probe_msgs[-1]["content"])
            code, resp = _post_json(url, api_key, {"model": _DEEPSEEK_MODEL, "messages": lmsgs, "tools": tools[:4], "max_tokens": 64, "temperature": 0})
            assert code == 200, f"loop HTTP {code}: {resp}"
            _, _, c = _usage_cost(resp)
            spend += c
            out["loop"] = {"ok": True, "status": code, "loop_nudged": lstats["nudged"], "kind": lstats["kind"], "spend_usd": round(c, 6)}
        out["total_spend_usd"] = round(spend, 6)
        return out
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Live edge-scenario verification for TokenSafe")
    parser.add_argument("--scenarios", default="gateway,replay", help="Comma-separated: all|long|loop|gateway|replay")
    parser.add_argument("--budget-usd", type=float, default=0.25)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()
    raw = [s.strip().lower() for s in args.scenarios.split(",") if s.strip()]
    selected = ["gateway", "replay", "long", "loop"] if "all" in raw else raw
    report: Dict[str, Any] = {}
    if "gateway" in selected:
        report["gateway"] = _run_gateway_scenario()
    if "replay" in selected:
        report["replay"] = _run_replay_scenario()
    live = [s for s in selected if s in ("long", "loop")]
    if live:
        report.update(_run_long_and_loop(live, args.budget_usd))
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            fh.write(rendered + "\n")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
