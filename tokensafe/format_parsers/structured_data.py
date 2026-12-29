"""Structured Non-Code Data Reducer (SQL tables, Terraform plans, K8s YAML, GraphQL).

Compresses verbose non-code CLI/MCP outputs into compact schema + sample + summary
with reversible `#hash` stash anchors (90-99% token reduction). Pure Python stdlib.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

_TF_HEADER_RE = re.compile(r"Terraform will perform the following actions:|Plan:\s+\d+\s+to add", re.MULTILINE)
_TF_RES_RE = re.compile(r"^\s*#\s+(\S+)\s+will be\s+(.+)$", re.MULTILINE)
_TF_PLAN_RE = re.compile(r"Plan:\s+\d+\s+to add,\s+\d+\s+to change,\s+\d+\s+to destroy\.?")
_SQL_BORDER_RE = re.compile(r"^\s*[|+][-+|]+[|+]\s*$", re.MULTILINE)
_K8S_RE = re.compile(r"(?m)^(?:apiVersion:\s+\S+|kind:\s+(?:Deployment|Pod|Service|ConfigMap|StatefulSet|Ingress))\s*$")
_GQL_RE = re.compile(r"(?m)^\s*(?:type|input|interface|enum)\s+[A-Z]\w*\s*\{")


class StructuredDataReducer:
    """Compact SQL result tables, Terraform plans, K8s manifests, and GraphQL schemas."""

    @classmethod
    def reduce_sql_table(cls, text: str, max_sample_rows: int = 5) -> Tuple[str, bool]:
        lines = text.splitlines()
        if len(lines) < 20 or not _SQL_BORDER_RE.search(text[:2000]):
            return text, False
        header_lines: List[str] = []
        data_rows: List[str] = []
        seen_sep = 0
        for ln in lines:
            if re.match(r"^\s*[|+][-+|]+[|+]\s*$", ln):
                seen_sep += 1
                if seen_sep <= 2:
                    header_lines.append(ln)
                continue
            if seen_sep < 2:
                header_lines.append(ln)
            elif ln.lstrip().startswith("|"):
                data_rows.append(ln)
        if len(data_rows) < 12:
            return text, False
        _h, marker = stash_block(text, source="sql_table")
        summary = header_lines + data_rows[:max_sample_rows] + [
            f"... [{len(data_rows) - max_sample_rows} more SQL row(s) omitted; total {len(data_rows)} rows] ...",
            marker,
        ]
        out = "\n".join(summary)
        return (out, True) if count_tokens(out) < count_tokens(text) * 0.7 else (text, False)

    @classmethod
    def reduce_terraform_plan(cls, text: str) -> Tuple[str, bool]:
        if not _TF_HEADER_RE.search(text[:4000]):
            return text, False
        resources = _TF_RES_RE.findall(text)
        plan_m = _TF_PLAN_RE.search(text)
        if not resources and not plan_m:
            return text, False
        _h, marker = stash_block(text, source="terraform_plan")
        out_lines = ["[Terraform Plan Digest]"]
        if plan_m:
            out_lines.append(plan_m.group(0))
        for res_name, action in resources[:30]:
            out_lines.append(f"  • {res_name}: {action}")
        if len(resources) > 30:
            out_lines.append(f"  ... (+{len(resources) - 30} more resource(s))")
        out_lines.append(marker)
        out = "\n".join(out_lines)
        return (out, True) if count_tokens(out) < count_tokens(text) * 0.75 else (text, False)

    @classmethod
    def reduce_k8s_yaml(cls, text: str) -> Tuple[str, bool]:
        if len(text) < 2000 or not _K8S_RE.search(text[:2000]):
            return text, False
        docs = re.split(r"(?m)^---\s*$", text)
        digests: List[str] = []
        for doc in docs:
            kind_m = re.search(r"(?m)^kind:\s*(\S+)", doc)
            name_m = re.search(r"(?m)^\s+name:\s*(\S+)", doc)
            ns_m = re.search(r"(?m)^\s+namespace:\s*(\S+)", doc)
            images = re.findall(r"(?m)^\s+-?\s*image:\s*(\S+)", doc)
            if kind_m or name_m:
                parts = [kind_m.group(1) if kind_m else "Resource"]
                if name_m:
                    parts.append(name_m.group(1))
                if ns_m:
                    parts.append(f"ns={ns_m.group(1)}")
                if images:
                    parts.append("images=" + ",".join(images[:3]))
                digests.append("  • " + " ".join(parts))
        if not digests:
            return text, False
        _h, marker = stash_block(text, source="k8s_yaml")
        out = "\n".join([f"[K8s Manifest Digest: {len(digests)} resource(s)]"] + digests[:40] + [marker])
        return (out, True) if count_tokens(out) < count_tokens(text) * 0.65 else (text, False)

    @classmethod
    def reduce_graphql_sdl(cls, text: str) -> Tuple[str, bool]:
        if len(text) < 2000:
            return text, False
        matches = list(_GQL_RE.finditer(text))
        if len(matches) < 5:
            return text, False
        names = [m.group(0).strip().rstrip("{").strip() for m in matches]
        _h, marker = stash_block(text, source="graphql_sdl")
        out = "\n".join([
            f"[GraphQL Schema Digest: {len(names)} definition(s)]",
            "  " + ", ".join(names[:40]) + (f" (+{len(names) - 40} more)" if len(names) > 40 else ""),
            marker,
        ])
        return (out, True) if count_tokens(out) < count_tokens(text) * 0.65 else (text, False)

    @classmethod
    def reduce(cls, text: str) -> Tuple[str, bool]:
        """Try all structured non-code reducers in priority order."""
        if not text or len(text) < 1200:
            return text, False
        for fn in (cls.reduce_terraform_plan, cls.reduce_sql_table, cls.reduce_k8s_yaml, cls.reduce_graphql_sdl):
            out, ok = fn(text)
            if ok:
                return out, True
        return text, False
