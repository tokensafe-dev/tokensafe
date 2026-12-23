"""Static cross-service, contract (OpenAPI/Protobuf/GraphQL), and async broker link extraction.

Pure Python stdlib module used by the TokenSafe graph engine and cross-stack federation
to discover Backend <-> Backend HTTP calls, config-resolved base URLs, schema contracts,
and event-driven channels (Kafka, RabbitMQ, NATS, SQS, Redis Pub/Sub, webhooks).
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple


# --- Outbound backend HTTP client patterns (TS-INT-03) ---
_BACKEND_HTTP_CALL_PATTERNS: List[Tuple[re.Pattern, Optional[str], str]] = [
    # Python requests / httpx / aiohttp / session / client
    (re.compile(r'\b(?:requests|httpx|session|aiohttp)\.(get|post|put|delete|patch)\(\s*f?["\'`]([^"\'`?#)]+)'), None, "python-http"),
    # Go http.Get / http.Post / http.NewRequest("METHOD", "url")
    (re.compile(r'\bhttp\.(Get|Post|Head)\(\s*[`"]([^`"?#]+)'), None, "go-http"),
    (re.compile(r'\bhttp\.NewRequest(?:WithContext)?\((?:[^,)]*,\s*)?"(GET|POST|PUT|DELETE|PATCH)"\s*,\s*[`"]([^`"?#]+)'), None, "go-http"),
    # Java Spring RestTemplate / WebClient / Feign
    (re.compile(r'@FeignClient\([^)]*\bname\s*=\s*"([^"]+)"(?:[^)]*\burl\s*=\s*"([^"]+)")?'), "ANY", "spring-feign"),
    (re.compile(r'\b(?:restTemplate|webClient)\.(?:getForObject|getForEntity|postForObject|postForEntity|put|delete|exchange|get|post|patch)\([^)]*?["\']((?:https?://|/)[^"\'?#]+)'), None, "spring-http"),
    # C# HttpClient
    (re.compile(r'\b[A-Za-z_]*[Hh]ttp[Cc]lient\.(Get|Post|Put|Delete|Patch|Send)Async\(\s*\$?["\']([^"\'?#]+)'), None, "dotnet-http"),
    # Node / TS server-side clients (got, undici)
    (re.compile(r'\bgot\.(get|post|put|delete|patch)\(\s*[`"\']([^`"\'?#]+)'), None, "node-got"),
    (re.compile(r'\bundici\.request\(\s*[`"\']([^`"\'?#]+)'), "ANY", "node-undici"),
]

# Dynamic env-joined URLs like f"{BILLING_URL}/api/charge" or os.getenv("BILLING_URL") + "/charge"
_ENV_URL_REF_RE = re.compile(r'\b([A-Z][A-Z0-9_]*(?:_URL|_HOST|_ENDPOINT|_BASE_URL|_ADDR))\b')

# --- Async message broker / event patterns (TS-INT-04) ---
_ASYNC_BROKER_PATTERNS: List[Tuple[re.Pattern, str, str]] = [
    # (regex, broker, role: "producer" | "consumer")
    # Kafka
    (re.compile(r'\b(?:producer|kafkaProducer|kafka_producer)\.(?:send|produce)\(\s*[`"\']([^`"\']+)'), "kafka", "producer"),
    (re.compile(r'@KafkaListener\(\s*(?:topics\s*=\s*\{?\s*)?["\']([^"\']+)'), "kafka", "consumer"),
    (re.compile(r'\b(?:consumer|kafkaConsumer|kafka_consumer)\.subscribe\(\s*\[\s*["\']([^"\']+)'), "kafka", "consumer"),
    # RabbitMQ / AMQP
    (re.compile(r'\bbasic_publish\([^)]*routing_key\s*=\s*["\']([^"\']+)'), "rabbitmq", "producer"),
    (re.compile(r'\b(?:channel|amqp)\.publish\(\s*["\'][^"\']*["\']\s*,\s*["\']([^"\']+)'), "rabbitmq", "producer"),
    (re.compile(r'\bbasic_consume\([^)]*queue\s*=\s*["\']([^"\']+)'), "rabbitmq", "consumer"),
    (re.compile(r'@RabbitListener\(\s*(?:queues\s*=\s*\{?\s*)?["\']([^"\']+)'), "rabbitmq", "consumer"),
    # NATS
    (re.compile(r'\b(?:nc|js|nats)\.publish\(\s*[`"\']([^`"\']+)'), "nats", "producer"),
    (re.compile(r'\b(?:nc|js|nats)\.subscribe\(\s*[`"\']([^`"\']+)'), "nats", "consumer"),
    # AWS SQS
    (re.compile(r'\bsend_message\([^)]*QueueUrl\s*=\s*["\']([^"\']+)'), "sqs", "producer"),
    (re.compile(r'\breceive_message\([^)]*QueueUrl\s*=\s*["\']([^"\']+)'), "sqs", "consumer"),
    # Redis Pub/Sub
    (re.compile(r'\b(?:redis|redisClient|rdb|r)\.publish\(\s*[`"\']([^`"\']+)'), "redis", "producer"),
    (re.compile(r'\b(?:pubsub|redis|rdb)\.subscribe\(\s*[`"\']([^`"\']+)'), "redis", "consumer"),
    # Webhooks
    (re.compile(r'\bwebhook(?:_url|Url|Endpoint)?\s*[:=]\s*[`"\']([^`"\']*webhooks?[^`"\']*)', re.IGNORECASE), "webhook", "producer"),
]

# --- Protobuf / gRPC patterns (TS-INT-03) ---
_PROTO_SERVICE_RE = re.compile(r'\bservice\s+([A-Za-z_]\w*)\s*\{([^}]*)\}', re.DOTALL)
_PROTO_RPC_RE = re.compile(r'\brpc\s+([A-Za-z_]\w*)\s*\(\s*([A-Za-z0-9_.]+)\s*\)\s*returns\s*\(\s*([A-Za-z0-9_.]+)\s*\)')
_GRPC_CLIENT_RE = re.compile(r'\b(?:New([A-Za-z_]\w*)Client|([A-Za-z_]\w*)Stub)\b')
_GRPC_SERVER_RE = re.compile(r'\bRegister([A-Za-z_]\w*)Server\b|\badd_([A-Za-z_]\w*)Servicer_to_server\b')

# --- GraphQL patterns (TS-INT-03) ---
_GQL_TYPE_BLOCK_RE = re.compile(r'\btype\s+(Query|Mutation|Subscription)\s*\{([^}]*)\}', re.DOTALL)
_GQL_FIELD_RE = re.compile(r'^\s*([A-Za-z_]\w*)\s*(?:\([^)]*\))?\s*:', re.MULTILINE)
_GQL_CLIENT_OP_RE = re.compile(r'\b(?:useQuery|useMutation|gql)\b[^;{]{0,240}\b(query|mutation)?\s*[A-Za-z_]*\s*\{\s*([A-Za-z_]\w*)', re.IGNORECASE | re.DOTALL)


def _line_number(content: str, offset: int) -> int:
    return content.count("\n", 0, max(0, offset)) + 1


def _strip_host_and_query(url: str) -> Tuple[str, str]:
    """Splits a URL into (service_host_hint, normalized_path)."""
    s = (url or "").strip()
    if not s:
        return "", ""
    # Strip trailing quote/paren artifacts
    s = s.split("?")[0].split("#")[0].strip()
    host = ""
    m = re.match(r'^https?://([^/:]+)(?::\d+)?(/.*)?$', s)
    if m:
        host = m.group(1).lower()
        path = m.group(2) or "/"
    else:
        # Handle {ENV_VAR}/path or ${ENV_VAR}/path
        m_var = re.match(r'^\$?\{([A-Za-z_][A-Za-z0-9_.]*)\}(/.*)?$', s)
        if m_var:
            host = m_var.group(1)
            path = m_var.group(2) or "/"
        else:
            path = s
    if not path.startswith("/"):
        if not host:
            return "", ""
        path = "/" + path
    path = re.sub(r'\$?\{[^}]+\}', '*', path)
    path = re.sub(r'\[[^]]+\]', '*', path)
    path = re.sub(r':[a-zA-Z_][a-zA-Z0-9_]*', '*', path)
    path = re.sub(r'/+', '/', path)
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return host, path


def discover_service_base_urls(root_dir: str) -> Dict[str, str]:
    """Scans .env*, docker-compose*.yml, and k8s YAML manifests for service base URLs.

    Returns mapping of ENV_VAR_NAME (or service hostname) -> URL string.
    """
    urls: Dict[str, str] = {}
    if not root_dir or not os.path.isdir(root_dir):
        return urls

    def _scan_env_file(fpath: str) -> None:
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("\"'")
                    if v.startswith(("http://", "https://")) or k.endswith(("_URL", "_BASE_URL", "_ENDPOINT", "_ADDR")):
                        urls[k] = v
        except OSError:
            pass

    def _scan_yaml_file(fpath: str) -> None:
        try:
            text = open(fpath, "r", encoding="utf-8", errors="ignore").read()
        except OSError:
            return
        # docker-compose env entries: BILLING_URL: http://billing:8080 or - BILLING_URL=http://billing:8080
        for m in re.finditer(r'^\s*-?\s*([A-Z][A-Z0-9_]*(?:_URL|_HOST|_ENDPOINT|_ADDR))\s*[:=]\s*["\']?(https?://[^\s"\']+)', text, re.MULTILINE):
            urls[m.group(1)] = m.group(2)
        # docker-compose service block hints: `billing:` with `ports: ["8081:8080"]`
        cur_svc = ""
        in_services = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped == "services:":
                in_services = True
                continue
            if in_services:
                m_svc = re.match(r'^  ([a-zA-Z0-9_-]+):\s*$', line)
                if m_svc:
                    cur_svc = m_svc.group(1)
                elif cur_svc:
                    m_port = re.search(r'"?(\d{2,5}):(\d{2,5})"?', stripped)
                    if m_port and stripped.startswith("-"):
                        urls.setdefault(f"service:{cur_svc}", f"http://{cur_svc}:{m_port.group(2)}")

    for dirpath, dirnames, filenames in os.walk(root_dir):
        rel = os.path.relpath(dirpath, root_dir)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 3:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__"}]
        for fname in filenames:
            low = fname.lower()
            fpath = os.path.join(dirpath, fname)
            if low in (".env", ".env.example", ".env.local", ".env.template"):
                _scan_env_file(fpath)
            elif ("docker-compose" in low or "compose" in low or low.endswith((".k8s.yaml", ".k8s.yml")) or os.path.basename(dirpath).lower() in ("k8s", "kubernetes", "manifests", "deploy")) and low.endswith((".yml", ".yaml")):
                _scan_yaml_file(fpath)
    return urls


def extract_backend_http_calls(content: str, rel_path: str, base_urls: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Extracts outbound Backend <-> Backend HTTP calls from source text."""
    calls: List[Dict[str, Any]] = []
    if not content:
        return calls
    base_urls = base_urls or {}

    for rx, default_method, adapter_kind in _BACKEND_HTTP_CALL_PATTERNS:
        for m in rx.finditer(content):
            line = _line_number(content, m.start())
            if adapter_kind == "spring-feign":
                svc_name = m.group(1)
                raw_url = m.group(2) or ""
                host, path = _strip_host_and_query(raw_url) if raw_url else (svc_name, "/")
                calls.append({
                    "kind": "feign",
                    "method": "ANY",
                    "targetService": svc_name,
                    "host": host or svc_name,
                    "route": path or "/",
                    "file": rel_path,
                    "line": line,
                })
                continue

            if len(m.groups()) == 2 and default_method is None:
                method = (m.group(1) or "ANY").upper()
                raw_url = m.group(2)
            else:
                method = (default_method or "ANY").upper()
                raw_url = m.group(1)

            host, path = _strip_host_and_query(raw_url)
            if not path and not host:
                continue
            resolved_url = ""
            if host and host in base_urls:
                resolved_url = base_urls[host]
                rhost, rpath = _strip_host_and_query(resolved_url)
                if rhost:
                    host = rhost
                if rpath and rpath != "/" and not path.startswith(rpath):
                    path = rpath.rstrip("/") + path
            target_svc = ""
            if host:
                # Normalize `billing-service` or `billing.svc.cluster.local`
                target_svc = host.split(".")[0].lower()
            if not target_svc and resolved_url:
                rh, _ = _strip_host_and_query(resolved_url)
                target_svc = rh.split(".")[0].lower() if rh else ""
            if not target_svc:
                # Look up nearby env var reference on the same line
                line_start = content.rfind("\n", 0, m.start()) + 1
                line_end = content.find("\n", m.end())
                line_text = content[line_start:len(content) if line_end == -1 else line_end]
                em = _ENV_URL_REF_RE.search(line_text)
                if em and em.group(1) in base_urls:
                    rh, _ = _strip_host_and_query(base_urls[em.group(1)])
                    target_svc = rh.split(".")[0].lower() if rh else em.group(1).lower()
            if path in ("/", "*", "/*") and not target_svc:
                continue
            calls.append({
                "kind": adapter_kind,
                "method": method,
                "targetService": target_svc,
                "host": host,
                "route": path,
                "resolvedBaseUrl": resolved_url,
                "file": rel_path,
                "line": line,
            })
    return calls


def extract_async_channel_ops(content: str, rel_path: str) -> List[Dict[str, Any]]:
    """Extracts Kafka / RabbitMQ / NATS / SQS / Redis Pub/Sub / webhook producers and consumers."""
    ops: List[Dict[str, Any]] = []
    if not content:
        return ops
    for rx, broker, role in _ASYNC_BROKER_PATTERNS:
        for m in rx.finditer(content):
            channel = (m.group(1) or "").strip()
            if not channel:
                continue
            # Normalize SQS queue URLs to queue name when possible
            if broker == "sqs" and "/" in channel:
                channel = channel.rstrip("/").rsplit("/", 1)[-1]
            ops.append({
                "broker": broker,
                "role": role,
                "channel": channel,
                "file": rel_path,
                "line": _line_number(content, m.start()),
            })
    return ops


def extract_proto_contracts(content: str, rel_path: str) -> List[Dict[str, Any]]:
    """Extracts Protobuf gRPC services and RPC methods."""
    contracts: List[Dict[str, Any]] = []
    if not content:
        return contracts
    for sm in _PROTO_SERVICE_RE.finditer(content):
        svc = sm.group(1)
        body = sm.group(2)
        for rm in _PROTO_RPC_RE.finditer(body):
            contracts.append({
                "protocol": "grpc",
                "service": svc,
                "operation": rm.group(1),
                "requestType": rm.group(2),
                "responseType": rm.group(3),
                "file": rel_path,
                "line": _line_number(content, sm.start()),
            })
    return contracts


def extract_grpc_usages(content: str, rel_path: str) -> List[Dict[str, Any]]:
    """Extracts gRPC client stub and server registration sites."""
    usages: List[Dict[str, Any]] = []
    if not content:
        return usages
    for m in _GRPC_CLIENT_RE.finditer(content):
        svc = m.group(1) or m.group(2)
        if svc:
            usages.append({"protocol": "grpc", "role": "client", "service": svc, "file": rel_path, "line": _line_number(content, m.start())})
    for m in _GRPC_SERVER_RE.finditer(content):
        svc = m.group(1) or m.group(2)
        if svc:
            usages.append({"protocol": "grpc", "role": "server", "service": svc, "file": rel_path, "line": _line_number(content, m.start())})
    return usages


def extract_graphql_contracts(content: str, rel_path: str) -> List[Dict[str, Any]]:
    """Extracts GraphQL Query/Mutation/Subscription operations."""
    contracts: List[Dict[str, Any]] = []
    if not content:
        return contracts
    for tm in _GQL_TYPE_BLOCK_RE.finditer(content):
        kind = tm.group(1).lower()
        for fm in _GQL_FIELD_RE.finditer(tm.group(2)):
            op = fm.group(1)
            contracts.append({
                "protocol": "graphql",
                "service": kind,
                "operation": op,
                "file": rel_path,
                "line": _line_number(content, tm.start()),
            })
    return contracts


def extract_graphql_usages(content: str, rel_path: str) -> List[Dict[str, Any]]:
    usages: List[Dict[str, Any]] = []
    if not content:
        return usages
    for m in _GQL_CLIENT_OP_RE.finditer(content):
        op_kind = (m.group(1) or "query").lower()
        field = m.group(2)
        if field and field not in ("query", "mutation", "subscription", "fragment"):
            usages.append({
                "protocol": "graphql",
                "role": "client",
                "service": op_kind,
                "operation": field,
                "file": rel_path,
                "line": _line_number(content, m.start()),
            })
    return usages


def _simple_yaml_openapi_paths(text: str) -> List[Dict[str, Any]]:
    """Lightweight stdlib parser for OpenAPI YAML `paths:` blocks."""
    out: List[Dict[str, Any]] = []
    in_paths = False
    cur_path = ""
    cur_method = ""
    for line in text.splitlines():
        if re.match(r'^paths:\s*$', line):
            in_paths = True
            continue
        if in_paths and line and not line[0].isspace():
            break
        if not in_paths:
            continue
        mp = re.match(r'^  (/[^:\s]+):\s*$', line)
        if mp:
            cur_path = mp.group(1)
            cur_method = ""
            continue
        mm = re.match(r'^    (get|post|put|delete|patch|head|options):\s*$', line, re.IGNORECASE)
        if mm and cur_path:
            cur_method = mm.group(1).upper()
            out.append({"protocol": "openapi", "method": cur_method, "route": _strip_host_and_query(cur_path)[1], "operation": ""})
            continue
        mo = re.match(r'^      operationId:\s*["\']?([A-Za-z0-9_.-]+)["\']?', line)
        if mo and out and cur_method:
            out[-1]["operation"] = mo.group(1)
    return out


def extract_openapi_contracts(root_dir: str) -> List[Dict[str, Any]]:
    """Discovers OpenAPI/Swagger specs in root_dir and extracts endpoint contracts."""
    contracts: List[Dict[str, Any]] = []
    if not root_dir or not os.path.isdir(root_dir):
        return contracts
    for dirpath, dirnames, filenames in os.walk(root_dir):
        rel_dir = os.path.relpath(dirpath, root_dir)
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        if depth > 3:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "dist", "build", ".venv", "venv"}]
        for fname in filenames:
            low = fname.lower()
            if not low.endswith((".json", ".yaml", ".yml")):
                continue
            if not any(tag in low for tag in ("openapi", "swagger", "api-spec", "apispec")):
                continue
            fpath = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(fpath, root_dir).replace("\\", "/")
            try:
                text = open(fpath, "r", encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            if low.endswith(".json"):
                try:
                    data = json.loads(text)
                except ValueError:
                    continue
                if isinstance(data, dict) and ("openapi" in data or "swagger" in data) and isinstance(data.get("paths"), dict):
                    for raw_path, methods in data["paths"].items():
                        if not isinstance(methods, dict):
                            continue
                        _, norm_path = _strip_host_and_query(str(raw_path))
                        for mname, spec in methods.items():
                            if mname.lower() in ("get", "post", "put", "delete", "patch", "head", "options"):
                                op_id = spec.get("operationId", "") if isinstance(spec, dict) else ""
                                contracts.append({
                                    "protocol": "openapi",
                                    "method": mname.upper(),
                                    "route": norm_path,
                                    "operation": op_id,
                                    "file": rel_path,
                                })
            else:
                if "openapi:" in text or "swagger:" in text:
                    for item in _simple_yaml_openapi_paths(text):
                        item["file"] = rel_path
                        contracts.append(item)
    return contracts


def build_event_links(ops: List[Dict[str, Any]], service_name: str = "") -> List[Dict[str, Any]]:
    """Links producers and consumers sharing the same (broker, channel)."""
    by_channel: Dict[Tuple[str, str], Dict[str, List[Dict[str, Any]]]] = {}
    for op in ops:
        key = (op["broker"], op["channel"])
        bucket = by_channel.setdefault(key, {"producers": [], "consumers": []})
        if op["role"] == "producer":
            bucket["producers"].append(op)
        else:
            bucket["consumers"].append(op)

    evidence = {"provenance": "static", "sourceAdapter": "tokensafe-service-links", "confidence": "probable"}
    links: List[Dict[str, Any]] = []
    for (broker, channel), bucket in by_channel.items():
        chan_id = f"async.channel:{broker}:{channel}"
        for prod in bucket["producers"]:
            src_prefix = f"{prod.get('service') or service_name}:" if (prod.get("service") or service_name) else ""
            if bucket["consumers"]:
                for cons in bucket["consumers"]:
                    dst_prefix = f"{cons.get('service') or service_name}:" if (cons.get("service") or service_name) else ""
                    links.append({
                        "source": {"id": f"{src_prefix}file:{prod['file']}", "type": "backend.producer", "file": prod["file"], "line": prod["line"], "service": prod.get("service") or service_name},
                        "channel": {"id": chan_id, "type": "async.channel", "broker": broker, "name": channel},
                        "target": {"id": f"{dst_prefix}file:{cons['file']}", "type": "backend.consumer", "file": cons["file"], "line": cons["line"], "service": cons.get("service") or service_name},
                        "relation": "publishes_to",
                        "evidence": evidence,
                    })
            else:
                links.append({
                    "source": {"id": f"{src_prefix}file:{prod['file']}", "type": "backend.producer", "file": prod["file"], "line": prod["line"], "service": prod.get("service") or service_name},
                    "channel": {"id": chan_id, "type": "async.channel", "broker": broker, "name": channel},
                    "target": {"id": chan_id, "type": "async.channel", "broker": broker, "name": channel},
                    "relation": "publishes_to",
                    "evidence": evidence,
                })
        # Also record unmatched consumers honestly
        if not bucket["producers"]:
            for cons in bucket["consumers"]:
                dst_prefix = f"{cons.get('service') or service_name}:" if (cons.get("service") or service_name) else ""
                links.append({
                    "source": {"id": chan_id, "type": "async.channel", "broker": broker, "name": channel},
                    "channel": {"id": chan_id, "type": "async.channel", "broker": broker, "name": channel},
                    "target": {"id": f"{dst_prefix}file:{cons['file']}", "type": "backend.consumer", "file": cons["file"], "line": cons["line"], "service": cons.get("service") or service_name},
                    "relation": "consumes_from",
                    "evidence": evidence,
                })
    return links


def scan_workspace_service_artifacts(root_dir: str, service_name: str = "") -> Dict[str, Any]:
    """Scans a workspace/repo for backend HTTP calls, broker ops, and schema contracts."""
    base_urls = discover_service_base_urls(root_dir)
    http_calls: List[Dict[str, Any]] = []
    async_ops: List[Dict[str, Any]] = []
    proto_contracts: List[Dict[str, Any]] = []
    grpc_usages: List[Dict[str, Any]] = []
    gql_contracts: List[Dict[str, Any]] = []
    gql_usages: List[Dict[str, Any]] = []
    openapi_contracts = extract_openapi_contracts(root_dir)

    source_exts = {".py", ".go", ".java", ".kt", ".cs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".php", ".proto", ".graphql", ".gql"}
    ignore_dirs = {".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__", "target", "bin", "obj"}

    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if d not in ignore_dirs]
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in source_exts:
                continue
            fpath = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(fpath, root_dir).replace("\\", "/")
            try:
                if os.path.getsize(fpath) > 512_000:
                    continue
                content = open(fpath, "r", encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            if ext == ".proto":
                for c in extract_proto_contracts(content, rel_path):
                    c["serviceName"] = service_name
                    proto_contracts.append(c)
            elif ext in (".graphql", ".gql"):
                for c in extract_graphql_contracts(content, rel_path):
                    c["serviceName"] = service_name
                    gql_contracts.append(c)
            else:
                for call in extract_backend_http_calls(content, rel_path, base_urls=base_urls):
                    call["service"] = service_name
                    http_calls.append(call)
                for op in extract_async_channel_ops(content, rel_path):
                    op["service"] = service_name
                    async_ops.append(op)
                for u in extract_grpc_usages(content, rel_path):
                    u["serviceName"] = service_name
                    grpc_usages.append(u)
                for u in extract_graphql_usages(content, rel_path):
                    u["serviceName"] = service_name
                    gql_usages.append(u)

    for c in openapi_contracts:
        c["serviceName"] = service_name

    return {
        "baseUrls": base_urls,
        "httpCalls": http_calls,
        "asyncOps": async_ops,
        "eventLinks": build_event_links(async_ops, service_name=service_name),
        "openapiContracts": openapi_contracts,
        "protoContracts": proto_contracts,
        "grpcUsages": grpc_usages,
        "graphqlContracts": gql_contracts,
        "graphqlUsages": gql_usages,
    }
