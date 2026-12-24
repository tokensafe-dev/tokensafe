"""
Unified Cross-Stack & Cross-Service Intelligence Graph (OUMV spec §11, §13).

Merges independent evidence sources into one resource graph:
1. Static analysis (frontend calls, backend outbound HTTP calls, OpenAPI/Protobuf/GraphQL
   contracts, async message brokers: Kafka/RabbitMQ/NATS/SQS/Redis Pub/Sub/webhooks).
2. Live frontend runtime surface & L4 fetch/XHR traces (provenance "runtime").
3. Live backend runtime surfaces & L4 traceparent/outbound correlation (provenance "runtime").
4. Multi-repo workspace federation (.tokensafe/federation.json or sibling git repos).

Every node and edge carries EvidenceMetadata (spec §6.2). Missing runtime evidence
is reported explicitly instead of being inferred.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple


def _static_evidence(source: str = "tokensafe-graph-engine") -> Dict[str, str]:
    return {"provenance": "static", "sourceAdapter": source, "confidence": "probable"}


def _contract_evidence(source: str = "tokensafe-service-links") -> Dict[str, str]:
    return {"provenance": "contract", "sourceAdapter": source, "confidence": "probable"}


def _runtime_evidence(source: str) -> Dict[str, str]:
    return {"provenance": "runtime", "sourceAdapter": source, "confidence": "confirmed"}


def _norm_path_for_match(raw_url: str) -> str:
    s = str(raw_url or "").strip()
    s = re.sub(r"^https?://[^/]+", "", s)
    s = s.split("?")[0].split("#")[0].strip()
    if not s:
        return ""
    if not s.startswith("/"):
        s = "/" + s
    s = re.sub(r"\$?\{[^}]+\}", "*", s)
    s = re.sub(r"\[[^]]+\]", "*", s)
    s = re.sub(r":[a-zA-Z_][a-zA-Z0-9_]*", "*", s)
    s = re.sub(r"/+", "/", s)
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _routes_match(a: str, b: str) -> bool:
    na = _norm_path_for_match(a)
    nb = _norm_path_for_match(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    try:
        if re.match("^" + re.escape(nb).replace(r"\*", r"[^/]+") + "$", na):
            return True
        if re.match("^" + re.escape(na).replace(r"\*", r"[^/]+") + "$", nb):
            return True
    except re.error:
        pass
    return False


def _extract_l4_traces(resp: Any) -> List[Dict[str, Any]]:
    if not isinstance(resp, dict):
        return []
    data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    for key in ("traces", "events", "requests"):
        val = data.get(key) or resp.get(key)
        if isinstance(val, list):
            return [t for t in val if isinstance(t, dict)]
    return []


def build_unified_graph(
    workspace_dir: Optional[str] = None,
    fe: Optional[Dict[str, Any]] = None,
    be: Optional[Dict[str, Any]] = None,
    rpc_call: Optional[Callable[..., Any]] = None,
    services: Optional[Dict[str, Dict[str, Any]]] = None,
    include_service_artifacts: bool = True,
) -> Dict[str, Any]:
    """Builds the unified cross-stack & cross-service graph for a workspace."""
    from tokensafe.graph_engine import GraphEngine
    from tokensafe.paths import get_active_workspace

    ws = workspace_dir or get_active_workspace()
    static = GraphEngine.get_instance(ws)

    nodes: Dict[str, Dict[str, Any]] = {}
    edges: List[Dict[str, Any]] = []

    def _endpoint_node_id(method: Optional[str], route: str) -> str:
        return f"backend.endpoint:{method or 'ANY'}:{route}"

    for rel_path, eps in getattr(static, "file_endpoints", {}).items():
        for route, sym, method in eps:
            node_id = _endpoint_node_id(method, route)
            nodes.setdefault(node_id, {
                "id": node_id,
                "type": "backend.endpoint",
                "route": route,
                "method": method,
                "file": rel_path,
                "symbol": sym,
                "evidence": _static_evidence(),
            })

    for rel_path, calls in getattr(static, "file_api_calls", {}).items():
        for route, sym, method in calls:
            node_id = f"frontend.action:{method or 'ANY'}:{route}:{rel_path}:{sym or ''}"
            nodes.setdefault(node_id, {
                "id": node_id,
                "type": "frontend.action",
                "route": route,
                "method": method,
                "file": rel_path,
                "symbol": sym,
                "evidence": _static_evidence(),
            })

    for link in getattr(static, "api_links", []):
        source = link["source"]
        target = link["target"]
        src_id = f"frontend.action:{source.get('method') or 'ANY'}:{source.get('route')}:{source.get('file')}:{source.get('symbol') or ''}"
        dst_id = _endpoint_node_id(target.get("method"), target.get("route") or "")
        edges.append({
            "source": src_id,
            "target": dst_id,
            "relation": "calls",
            "route": target.get("route") or source.get("route") or "",
            "method": source.get("method") or target.get("method") or "ANY",
            "evidence": _static_evidence(),
        })

    if include_service_artifacts and ws and os.path.isdir(ws):
        try:
            from tokensafe.graph.service_links import scan_workspace_service_artifacts
            sa = scan_workspace_service_artifacts(ws)
            for call in sa.get("httpCalls", []):
                src_id = f"backend.call:{call['method']}:{call['route']}:{call['file']}:{call['line']}"
                nodes.setdefault(src_id, {
                    "id": src_id,
                    "type": "backend.operation",
                    "route": call["route"],
                    "method": call["method"],
                    "targetService": call.get("targetService", ""),
                    "file": call["file"],
                    "evidence": _static_evidence("tokensafe-service-links"),
                })
                matched = False
                for nid, node in list(nodes.items()):
                    if node.get("type") == "backend.endpoint" and _routes_match(call["route"], node.get("route") or ""):
                        edges.append({
                            "source": src_id,
                            "target": nid,
                            "relation": "calls_service",
                            "route": call["route"],
                            "method": call["method"],
                            "evidence": _static_evidence("tokensafe-service-links"),
                        })
                        matched = True
                if not matched and call.get("targetService"):
                    dst_id = f"backend.service:{call['targetService']}"
                    nodes.setdefault(dst_id, {
                        "id": dst_id,
                        "type": "backend.service",
                        "name": call["targetService"],
                        "evidence": _static_evidence("tokensafe-service-links"),
                    })
                    edges.append({
                        "source": src_id,
                        "target": dst_id,
                        "relation": "calls_service",
                        "route": call["route"],
                        "method": call["method"],
                        "evidence": _static_evidence("tokensafe-service-links"),
                    })

            for c in sa.get("openapiContracts", []):
                cid = f"project.contract:openapi:{c['method']}:{c['route']}"
                nodes.setdefault(cid, {"id": cid, "type": "project.contract", "protocol": "openapi", "route": c["route"], "method": c["method"], "operation": c.get("operation", ""), "file": c.get("file", ""), "evidence": _contract_evidence()})
            for c in sa.get("protoContracts", []):
                cid = f"project.contract:grpc:{c['service']}.{c['operation']}"
                nodes.setdefault(cid, {"id": cid, "type": "project.contract", "protocol": "grpc", "service": c["service"], "operation": c["operation"], "file": c.get("file", ""), "evidence": _contract_evidence()})
            for c in sa.get("graphqlContracts", []):
                cid = f"project.contract:graphql:{c['service']}.{c['operation']}"
                nodes.setdefault(cid, {"id": cid, "type": "project.contract", "protocol": "graphql", "service": c["service"], "operation": c["operation"], "file": c.get("file", ""), "evidence": _contract_evidence()})
            for link in sa.get("eventLinks", []):
                chan = link["channel"]
                nodes.setdefault(chan["id"], {"id": chan["id"], "type": "async.channel", "broker": chan["broker"], "name": chan["name"], "evidence": link["evidence"]})
                nodes.setdefault(link["source"]["id"], {**link["source"], "evidence": link["evidence"]})
                nodes.setdefault(link["target"]["id"], {**link["target"], "evidence": link["evidence"]})
                edges.append({"source": link["source"]["id"], "target": link["target"]["id"], "channel": chan["id"], "broker": chan["broker"], "relation": link["relation"], "evidence": link["evidence"]})
        except Exception as _ts_exc:
            _ts_record_swallowed("cross_stack", _ts_exc)

    runtime_fe_ok = False
    runtime_be_ok = False
    runtime_fe_traces_observed = 0
    runtime_confirmed_edges = 0

    backend_targets: List[Tuple[str, Dict[str, Any]]] = []
    if be:
        backend_targets.append(("backend", be))
    for svc_name, svc in (services or {}).items():
        if svc and svc.get("role") == "backend" and svc.get("url"):
            if not be or svc["url"] != be.get("url"):
                backend_targets.append((svc_name, svc))

    traceparent_seen: Dict[str, List[Dict[str, Any]]] = {}
    for svc_name, svc_entry in backend_targets:
        if not rpc_call:
            continue
        try:
            surface = rpc_call(svc_entry["url"], "oumv/observe", {"level": "L1"})
            if isinstance(surface, dict):
                runtime_be_ok = True
                data_obj = surface.get("data") if isinstance(surface.get("data"), dict) else surface
                for ep in (data_obj.get("endpoints") or surface.get("endpoints") or []):
                    node_id = _endpoint_node_id(ep.get("method"), ep.get("path") or ep.get("route") or "")
                    if not node_id.endswith(":"):
                        if node_id in nodes:
                            nodes[node_id]["runtimeConfirmed"] = True
                        else:
                            nodes[node_id] = {
                                "id": node_id,
                                "type": "backend.endpoint",
                                "service": svc_name,
                                "route": ep.get("path") or ep.get("route"),
                                "method": ep.get("method"),
                                "evidence": _runtime_evidence("live-backend-runtime"),
                            }
            l4 = rpc_call(svc_entry["url"], "oumv/observe", {"level": "L4"})
            for tr in _extract_l4_traces(l4):
                tp = str(tr.get("traceparent") or "").strip()
                if tp:
                    tid = tp.split("-")[1] if len(tp.split("-")) >= 4 else tp
                    traceparent_seen.setdefault(tid, []).append({"service": svc_name, "trace": tr})
                for out_call in (tr.get("outboundCalls") or []):
                    if isinstance(out_call, dict):
                        out_path = _norm_path_for_match(str(out_call.get("url") or ""))
                        out_method = str(out_call.get("method") or "ANY").upper()
                        edges.append({
                            "source": f"backend.service:{svc_name}",
                            "target": f"backend.endpoint:{out_method}:{out_path}",
                            "relation": "calls_service",
                            "route": out_path,
                            "method": out_method,
                            "runtimeConfirmed": True,
                            "evidence": _runtime_evidence("live-backend-trace"),
                        })
                        runtime_confirmed_edges += 1
        except Exception as _ts_exc:
            _ts_record_swallowed("cross_stack", _ts_exc)

    for trace_id, entries in traceparent_seen.items():
        svc_list = list(dict.fromkeys(e["service"] for e in entries))
        for i in range(len(svc_list) - 1):
            edges.append({
                "source": f"backend.service:{svc_list[i]}",
                "target": f"backend.service:{svc_list[i + 1]}",
                "relation": "trace_correlated",
                "traceId": trace_id,
                "runtimeConfirmed": True,
                "evidence": _runtime_evidence("traceparent-correlation"),
            })
            runtime_confirmed_edges += 1

    if fe and rpc_call:
        try:
            surface = rpc_call(fe["url"], "oumv/observe", {"level": "L1"})
            if isinstance(surface, dict):
                runtime_fe_ok = True
                data_obj = surface.get("data") if isinstance(surface.get("data"), dict) else surface
                comps = (
                    data_obj.get("components")
                    or data_obj.get("elements")
                    or surface.get("components")
                    or surface.get("elements")
                    or []
                )
                for comp in comps:
                    comp_id = comp.get("id") or comp.get("agentId") or comp.get("componentId")
                    if not comp_id:
                        continue
                    node_id = f"frontend.component:{comp_id}"
                    nodes.setdefault(node_id, {
                        "id": node_id,
                        "type": "frontend.component",
                        "evidence": _runtime_evidence("live-frontend-runtime"),
                    })
            l4_fe = rpc_call(fe["url"], "oumv/observe", {"level": "L4"})
            for tr in _extract_l4_traces(l4_fe):
                if str(tr.get("type") or "").lower() not in ("fetch", "xhr"):
                    continue
                runtime_fe_traces_observed += 1
                tr_path = _norm_path_for_match(str(tr.get("url") or ""))
                tr_method = str(tr.get("method") or "GET").upper()
                upgraded = False
                for edge in edges:
                    if edge.get("relation") == "calls" and _routes_match(tr_path, edge.get("route") or edge.get("target") or ""):
                        edge["runtimeConfirmed"] = True
                        edge["evidence"] = _runtime_evidence("live-frontend-bridge")
                        if tr.get("traceparent"):
                            edge["traceparent"] = tr["traceparent"]
                        runtime_confirmed_edges += 1
                        upgraded = True
                if not upgraded and tr_path:
                    src_id = f"frontend.route:{tr.get('route') or '/'}"
                    dst_id = _endpoint_node_id(tr_method, tr_path)
                    nodes.setdefault(src_id, {"id": src_id, "type": "frontend.route", "evidence": _runtime_evidence("live-frontend-bridge")})
                    nodes.setdefault(dst_id, {"id": dst_id, "type": "backend.endpoint", "route": tr_path, "method": tr_method, "evidence": _runtime_evidence("live-frontend-bridge")})
                    edges.append({"source": src_id, "target": dst_id, "relation": "calls", "route": tr_path, "method": tr_method, "runtimeConfirmed": True, "evidence": _runtime_evidence("live-frontend-bridge")})
                    runtime_confirmed_edges += 1
        except Exception as _ts_exc:
            _ts_record_swallowed("cross_stack", _ts_exc)

    missing_evidence: List[str] = []
    if runtime_fe_traces_observed == 0:
        missing_evidence.append(
            "Frontend call origins are statically inferred; no live fetch/XHR traces were observed in this session."
        )
    if not runtime_be_ok:
        missing_evidence.append(
            "Live backend runtime was not reachable to confirm served endpoints."
        )

    provenance_summary = {
        "staticNodes": sum(1 for n in nodes.values() if n["evidence"]["provenance"] == "static"),
        "contractNodes": sum(1 for n in nodes.values() if n["evidence"]["provenance"] == "contract"),
        "runtimeNodes": sum(1 for n in nodes.values() if n["evidence"]["provenance"] == "runtime"),
        "runtimeConfirmedEndpoints": sum(1 for n in nodes.values() if n.get("runtimeConfirmed")),
        "runtimeConfirmedEdges": runtime_confirmed_edges,
        "frontendTracesObserved": runtime_fe_traces_observed,
        "edges": len(edges),
    }

    # Deduplicate identical edges emitted from multiple call/publish lines in the same file.
    deduped_edges: List[Dict[str, Any]] = []
    seen_edges = set()
    for edge in edges:
        ekey = (
            edge.get("source"),
            edge.get("target"),
            edge.get("relation"),
            edge.get("channel") or edge.get("route") or "",
            edge.get("method") or "",
        )
        if ekey in seen_edges:
            continue
        seen_edges.add(ekey)
        deduped_edges.append(edge)
    edges = deduped_edges

    return {
        "mode": "UNIFIED_CROSS_STACK_GRAPH",
        "workspace": ws,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "nodes": list(nodes.values()),
        "edges": edges,
        "provenanceSummary": {**provenance_summary, "edges": len(edges)},
        "missingEvidence": missing_evidence,
        "runtimes": {
            "frontend": "live" if runtime_fe_ok else ("unreachable" if fe else "offline"),
            "backend": "live" if runtime_be_ok else ("unreachable" if be else "offline"),
        },
    }


def discover_federated_repos(workspace_dir: str) -> List[Dict[str, str]]:
    """Discovers repositories for cross-repo federation (TS-INT-02)."""
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return []
    manifest_path = os.path.join(workspace_dir, ".tokensafe", "federation.json")
    if os.path.isfile(manifest_path):
        try:
            data = json.loads(open(manifest_path, "r", encoding="utf-8").read())
            items = data.get("services") or data.get("repos") or []
            repos: List[Dict[str, str]] = []
            for item in items:
                if isinstance(item, str):
                    p = item if os.path.isabs(item) else os.path.join(workspace_dir, item)
                    if os.path.isdir(p):
                        repos.append({"name": os.path.basename(p), "path": os.path.realpath(p), "baseUrl": ""})
                elif isinstance(item, dict) and item.get("path"):
                    p = str(item["path"])
                    p = p if os.path.isabs(p) else os.path.join(workspace_dir, p)
                    if os.path.isdir(p):
                        repos.append({
                            "name": str(item.get("name") or os.path.basename(p)),
                            "path": os.path.realpath(p),
                            "baseUrl": str(item.get("baseUrl") or ""),
                        })
            if repos:
                return repos
        except Exception as _ts_exc:
            _ts_record_swallowed("cross_stack.federation", _ts_exc)

    if os.path.exists(os.path.join(workspace_dir, ".git")):
        return []
    children: List[Dict[str, str]] = []
    try:
        for name in sorted(os.listdir(workspace_dir)):
            if name.startswith(".") or name in ("node_modules", "archive", "docs", "output"):
                continue
            cand = os.path.join(workspace_dir, name)
            if os.path.isdir(cand) and os.path.exists(os.path.join(cand, ".git")):
                children.append({"name": name, "path": os.path.realpath(cand), "baseUrl": ""})
    except OSError:
        return []
    return children


def build_federated_graph(
    workspace_dir: str,
    repos: Optional[List[Dict[str, str]]] = None,
    services: Optional[Dict[str, Dict[str, Any]]] = None,
    rpc_call: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Federates CodeGraphs and service artifacts across multiple repositories (TS-INT-02)."""
    from tokensafe.graph_engine import GraphEngine
    from tokensafe.graph.service_links import build_event_links, scan_workspace_service_artifacts

    repo_list = repos if repos is not None else discover_federated_repos(workspace_dir)
    if not repo_list:
        return build_unified_graph(workspace_dir=workspace_dir, services=services, rpc_call=rpc_call)

    nodes: Dict[str, Dict[str, Any]] = {}
    edges: List[Dict[str, Any]] = []
    all_endpoints: List[Dict[str, Any]] = []
    all_outbound: List[Dict[str, Any]] = []
    all_async_ops: List[Dict[str, Any]] = []
    contracts_by_key: Dict[str, List[Dict[str, Any]]] = {}

    for repo in repo_list:
        name = repo["name"]
        path = repo["path"]
        nodes[f"project.module:{name}"] = {"id": f"project.module:{name}", "type": "project.module", "name": name, "path": path, "evidence": _static_evidence("tokensafe-federation")}
        try:
            g = GraphEngine.get_instance(path)
            for rel_path, eps in getattr(g, "file_endpoints", {}).items():
                for route, sym, method in eps:
                    ep_id = f"{name}:backend.endpoint:{method or 'ANY'}:{route}"
                    ep_obj = {"id": ep_id, "type": "backend.endpoint", "service": name, "route": route, "method": method or "ANY", "file": f"{name}/{rel_path}", "symbol": sym, "evidence": _static_evidence("tokensafe-federation")}
                    nodes[ep_id] = ep_obj
                    all_endpoints.append(ep_obj)
            for rel_path, calls in getattr(g, "file_api_calls", {}).items():
                for route, sym, method in calls:
                    cid = f"{name}:frontend.action:{method or 'ANY'}:{route}:{rel_path}"
                    c_obj = {"id": cid, "type": "frontend.action", "service": name, "route": route, "method": method or "ANY", "file": f"{name}/{rel_path}", "targetService": "", "evidence": _static_evidence("tokensafe-federation")}
                    nodes[cid] = c_obj
                    all_outbound.append(c_obj)
        except Exception as _ts_exc:
            _ts_record_swallowed("cross_stack.federation", _ts_exc)

        sa = scan_workspace_service_artifacts(path, service_name=name)
        for call in sa.get("httpCalls", []):
            cid = f"{name}:backend.call:{call['method']}:{call['route']}:{call['file']}:{call['line']}"
            c_obj = {"id": cid, "type": "backend.operation", "service": name, "route": call["route"], "method": call["method"], "targetService": call.get("targetService", ""), "file": f"{name}/{call['file']}", "evidence": _static_evidence("tokensafe-service-links")}
            nodes[cid] = c_obj
            all_outbound.append(c_obj)
        all_async_ops.extend(sa.get("asyncOps", []))
        for c in sa.get("openapiContracts", []) + sa.get("protoContracts", []) + sa.get("graphqlContracts", []):
            key = f"{c['protocol']}:{c.get('method','')}:{c.get('route','') or c.get('service','') + '.' + c.get('operation','')}"
            contracts_by_key.setdefault(key, []).append({"service": name, "contract": c})

    for call in all_outbound:
        target_hint = (call.get("targetService") or "").lower()
        for ep in all_endpoints:
            if ep["service"] == call["service"]:
                continue
            if target_hint and target_hint not in ep["service"].lower() and ep["service"].lower() not in target_hint:
                continue
            if _routes_match(call["route"], ep["route"]):
                edges.append({
                    "source": call["id"],
                    "target": ep["id"],
                    "sourceRepo": call["service"],
                    "targetRepo": ep["service"],
                    "relation": "cross_repo_calls",
                    "route": ep["route"],
                    "method": call["method"],
                    "evidence": _static_evidence("tokensafe-federation"),
                })

    for key, entries in contracts_by_key.items():
        if len({e["service"] for e in entries}) >= 2:
            for i in range(len(entries) - 1):
                a, b = entries[i], entries[i + 1]
                if a["service"] != b["service"]:
                    edges.append({
                        "source": f"project.module:{a['service']}",
                        "target": f"project.module:{b['service']}",
                        "relation": "shared_contract",
                        "contract": key,
                        "evidence": _contract_evidence("tokensafe-federation"),
                    })

    for link in build_event_links(all_async_ops):
        if link["source"].get("service") and link["target"].get("service") and link["source"]["service"] != link["target"]["service"]:
            chan = link["channel"]
            nodes.setdefault(chan["id"], {"id": chan["id"], "type": "async.channel", "broker": chan["broker"], "name": chan["name"], "evidence": link["evidence"]})
            edges.append({
                "source": link["source"]["id"],
                "target": link["target"]["id"],
                "sourceRepo": link["source"]["service"],
                "targetRepo": link["target"]["service"],
                "channel": chan["id"],
                "broker": chan["broker"],
                "relation": "cross_repo_event",
                "evidence": link["evidence"],
            })

    return {
        "mode": "FEDERATED_CROSS_REPO_GRAPH",
        "workspace": workspace_dir,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repos": [r["name"] for r in repo_list],
        "nodes": list(nodes.values()),
        "edges": edges,
        "provenanceSummary": {
            "repos": len(repo_list),
            "nodes": len(nodes),
            "edges": len(edges),
            "crossRepoEdges": sum(1 for e in edges if e.get("sourceRepo") and e.get("targetRepo")),
        },
        "missingEvidence": [
            "Cross-repo links are statically federated; start services with OUMV traceparent correlation for runtime confirmation.",
        ],
    }


def who_depends_on(target: str, graph: Dict[str, Any]) -> Dict[str, Any]:
    """Answers §11.4: which frontend/service resources call a given backend endpoint."""
    t = (target or "").strip()
    result: Dict[str, Any] = {
        "query": "who_depends_on",
        "target": t,
        "frontendCallers": [],
        "serviceCallers": [],
        "runtimeConfirmed": False,
        "evidence": _static_evidence(),
    }
    if not t:
        result["error"] = "target is required (e.g. '/api/orders' or 'POST /api/orders')"
        return result

    t_lower = t.lower()
    t_variants = {t_lower}
    if " " in t_lower:
        verb, rest = t_lower.split(None, 1)
        t_variants.add(f"{verb.strip()}:{rest.strip()}")
    for edge in graph.get("edges", []):
        target_route = (edge.get("target") or "").lower()
        route_field = (edge.get("route") or "").lower()
        if any(v in target_route or v == route_field for v in t_variants):
            item = {
                "source": edge["source"],
                "relation": edge.get("relation", "calls"),
                "evidence": edge.get("evidence"),
            }
            if edge.get("runtimeConfirmed"):
                result["runtimeConfirmed"] = True
            if edge.get("relation") in ("calls_service", "cross_repo_calls", "trace_correlated"):
                result["serviceCallers"].append(item)
            else:
                result["frontendCallers"].append(item)

    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    for _node_id, node in nodes.items():
        if node.get("type") == "backend.endpoint" and t_lower in f"{node.get('method') or ''} {node.get('route') or ''}".lower():
            if node.get("runtimeConfirmed"):
                result["runtimeConfirmed"] = True

    result["frontendCallers"] = result["frontendCallers"][:30]
    result["serviceCallers"] = result["serviceCallers"][:30]
    return result


def impact_from_graph(target: str, graph: Dict[str, Any]) -> Dict[str, Any]:
    """Graph-based impact view: affected cross-stack & cross-service callers."""
    callers = who_depends_on(target, graph)
    verify_target = target if re.match(r"^[A-Z]+\s+/", target.strip()) else f"POST {target}"
    verification_steps = [
        f"oumv(action='verify', target='{verify_target}') — in-memory endpoint check",
    ]
    for caller in callers.get("frontendCallers", [])[:3]:
        parts = caller["source"].split(":")
        route_hint = parts[2] if len(parts) > 2 else caller["source"]
        verification_steps.append(
            f"oumv(action='understand', query='causality', target='{route_hint}') — confirm the calling code still matches"
        )
    return {
        "query": "impact",
        "target": target,
        "frontendCallers": callers.get("frontendCallers", []),
        "serviceCallers": callers.get("serviceCallers", []),
        "runtimeConfirmed": callers.get("runtimeConfirmed", False),
        "suggestedVerification": verification_steps,
        "missingEvidence": graph.get("missingEvidence", []),
    }
