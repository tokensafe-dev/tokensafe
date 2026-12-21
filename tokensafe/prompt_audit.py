"""Audit instruction files for harness anti-patterns that cost model calls.

The structure around a model has to earn its place: a rule that prescribes a
process, a ritual that re-checks what the model already checked, or an amplifier
that stands in for a real constraint adds context and turns without adding
capability. Findings are priced in *model calls*, not in bytes of instruction
text: at a high cache hit rate the text is a cache-priced rent, while one extra
call re-reads the whole context at that same rate.

Read-only by design: nothing here rewrites a user's rule file, and no file
content leaves the machine.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

# Files an agent loads before a single prompt. Project-level names are the ones
# TokenSafe installs into; the global set comes from AgentInstaller.
PROJECT_RULE_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    os.path.join(".github", "copilot-instructions.md"),
    os.path.join(".cursor", "rules", "tokensafe.mdc"),
)

# (pattern id, regex, cost in words). Each is a structure the harness adds, not
# a capability of the model.
_PATTERNS: Tuple[Tuple[str, str, str], ...] = (
    (
        "verify_ritual",
        r"(?i)\b(double[- ]?check|re[- ]?check|verify (?:your|the) work"
        r"|проверь(?:те)? (?:свою )?работу)\b",
        "+1 model call per edit or turn for a check the model already runs",
    ),
    (
        "intermediate_review",
        r"(?i)\breview (?:each|every) (?:step|tool call)\b"
        r"|\bafter each step,? (?:review|verify)\b",
        "+1 call per step; the check belongs at completion, not per stage",
    ),
    (
        "reasoning_scaffold",
        r"(?i)\bthink step[- ]by[- ]step\b|<brainstorm>",
        "prescribes visible reasoning the model now does between calls",
    ),
    (
        "fixed_process",
        r"(?i)\b(?:first,? always|always start by|in this exact order|step 1[:.])\b",
        "prescribes an order; keep only where the order or completeness matters",
    ),
    (
        "amplifier",
        r"\b(?:MUST|ALWAYS|CRITICAL|IMPORTANT)\b",
        "an amplifier carries no information beyond the rule itself",
    ),
    (
        "resource_misstatement",
        r"(?i)\b(?:max(?:imum)?|limit(?:ed)?(?: to)?|below|under)\b[^.\n]{0,20}\d{2,3}(?:k|,000) tokens\b",
        "states a limit in advance; the harness should hand out the real one",
    ),
)

_TOOL_REF = re.compile(r"\btokensafe:([a-z_][a-z0-9_]*)")
_MCP_REF = re.compile(r"\bmcp__tokensafe__([a-z_][a-z0-9_]*)")
_COMMAND_REF = re.compile(r"\btokensafe ([a-z][a-z0-9_-]{1,30})\b")
# Sentences below this length are not compared for duplication: a shared
# heading is not a duplicated rule; a short shared phrase is not a rule.
_DUPLICATE_MIN_CHARS = 120


def _known_tools() -> Set[str]:
    try:
        from tokensafe.mcp_server import FULL_TOOLS, TOOLS
        return {str(item.get("name") or "") for item in list(TOOLS) + list(FULL_TOOLS)} - {""}
    except Exception:
        return set()


def _known_commands() -> Set[str]:
    try:
        from tokensafe.command_registry import COMMANDS
        names: Set[str] = set()
        for command in COMMANDS:
            names.add(str(command.name))
            names.update(str(alias) for alias in (command.aliases or ()))
        return names
    except Exception:
        return set()


def _add(finding: List[Dict[str, Any]], path: str, line: int, pattern: str,
         cost: str, excerpt: str, severity: str = "medium") -> None:
    finding.append({
        "path": path,
        "line": line,
        "pattern": pattern,
        "severity": severity,
        "cost": cost,
        "excerpt": excerpt.strip()[:160],
    })


def audit_text(text: str, *, path: str = "", known_tools: Optional[Set[str]] = None,
               known_commands: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """Findings for one instruction file, with line numbers."""
    findings: List[Dict[str, Any]] = []
    tools = known_tools if known_tools is not None else _known_tools()
    commands = known_commands if known_commands is not None else _known_commands()
    for raw in str(text or "").splitlines():
        line_no = 0  # set per line below
        break
    for line_no, raw in enumerate(str(text or "").splitlines(), start=1):
        for pattern, regex, cost in _PATTERNS:
            if not re.search(regex, raw):
                continue
            if pattern == "amplifier":
                if "NEVER" in raw and not re.search(r"\b(?:MUST|ALWAYS|CRITICAL|IMPORTANT)\b", raw):
                    continue
                _add(findings, path, line_no, pattern, cost, raw, severity="low")
            else:
                _add(findings, path, line_no, pattern, cost, raw)
        if "<!-- tokensafe:rules" in raw:
            # A version marker, not a tool reference.
            continue
        for match in _TOOL_REF.finditer(raw):
            name = match.group(1)
            if tools and name not in tools:
                _add(findings, path, line_no, "stale_tool",
                     "names a tool the shipped surface no longer has; the model will "
                     "call nothing or fall back", raw, severity="high")
        for match in _MCP_REF.finditer(raw):
            name = match.group(1)
            if tools and name not in tools:
                _add(findings, path, line_no, "stale_tool",
                     "names a tool the shipped surface no longer has", raw, severity="high")
        for match in _COMMAND_REF.finditer(raw):
            name = match.group(1)
            if commands and name not in commands:
                _add(findings, path, line_no, "stale_command",
                     "names a CLI command this build does not register", raw, severity="high")
    return findings


def _sentences(text: str) -> Iterable[Tuple[int, str]]:
    for line_no, raw in enumerate(str(text or "").splitlines(), start=1):
        for piece in re.split(r"(?<=[.!?])\s+", raw):
            cleaned = " ".join(piece.split())
            if len(cleaned) >= _DUPLICATE_MIN_CHARS:
                yield line_no, cleaned


def duplicate_findings(files: Dict[str, str]) -> List[Dict[str, Any]]:
    """The same instruction text shipped in more than one always-on file."""
    seen: Dict[str, List[Tuple[str, int]]] = {}
    for path, text in files.items():
        for line_no, sentence in _sentences(text):
            seen.setdefault(sentence.lower(), []).append((path, line_no))
    findings: List[Dict[str, Any]] = []
    for _sentence, hits in seen.items():
        paths = {path for path, _line in hits}
        if len(paths) < 2:
            continue
        for path, line_no in hits:
            others = sorted(paths - {path})
            findings.append({
                "path": path,
                "line": line_no,
                "pattern": "duplicate_rule_text",
                "severity": "low",
                "cost": ("the same instruction sits in more than one file of this project; "
                         "only the files your host actually loads cost anything "
                         f"(also in {', '.join(others)})"),
                "excerpt": _sentence[:160],
            })
    return findings


def discover(workspace: str = "") -> List[str]:
    """Global rule files plus the project's always-on files, existing only."""
    paths: List[str] = []
    try:
        from tokensafe.installer import AgentInstaller
        paths.extend(AgentInstaller._rule_targets())
    except Exception as _ts_exc:
        _ts_record_swallowed('prompt_audit', _ts_exc)
    root = workspace or os.getcwd()
    for rel in PROJECT_RULE_FILES:
        candidate = os.path.join(root, rel)
        if os.path.isfile(candidate):
            paths.append(candidate)
    skill = os.path.join(root, "skills", "tokensafe-context", "SKILL.md")
    if os.path.isfile(skill):
        paths.append(skill)
    unique: List[str] = []
    for path in dict.fromkeys(paths):
        if os.path.isfile(path):
            unique.append(os.path.abspath(path))
    return unique

def audit_paths(paths: Optional[Iterable[str]] = None, workspace: str = "") -> Dict[str, Any]:
    """The report: per-file size, findings, and the schema rent as context."""
    from tokensafe.tokenizer import count_tokens

    chosen = [p for p in (paths if paths is not None else discover(workspace)) if os.path.isfile(p)]
    root = os.path.abspath(workspace or os.getcwd())
    texts: Dict[str, str] = {}
    # Only files in one workspace are compared for duplication: every host needs
    # its own copy of a global rule, while one project loading the same sentence
    # from three files pays for it three times.
    project_texts: Dict[str, str] = {}
    files: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []
    tools = _known_tools()
    commands = _known_commands()
    for path in chosen:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        texts[path] = text
        try:
            in_project = os.path.commonpath([os.path.abspath(path), root]) == root
        except ValueError:
            in_project = False
        if in_project:
            project_texts[path] = text
        tokens = count_tokens(text)
        file_findings = audit_text(text, path=path, known_tools=tools, known_commands=commands)
        findings.extend(file_findings)
        files.append({"path": path, "tokens": tokens, "findings": len(file_findings)})
    findings.extend(duplicate_findings(project_texts))
    counts: Dict[str, int] = {}
    for finding in findings:
        counts[finding["pattern"]] = counts.get(finding["pattern"], 0) + 1
    return {
        "workspace": os.path.abspath(workspace or os.getcwd()),
        "files": files,
        "findings": sorted(findings, key=lambda item: (item["path"], item["line"], item["pattern"])),
        "counts": counts,
        "always_on_tokens": sum(item["tokens"] for item in files),
    }


def render(report: Dict[str, Any]) -> str:
    lines = ["⚡ TOKENSAFE PROMPT AUDIT ⚡", ""]
    files = report.get("files") or []
    lines.append(
        f"  {len(files)} always-on file(s) · "
        f"{int(report.get('always_on_tokens') or 0):,} tokens loaded before the first prompt"
    )
    if not files:
        lines.append("  no instruction file found: nothing to audit")
        return "\n".join(lines) + "\n"
    for item in files:
        marked = f" · {item['findings']} finding(s)" if item.get("findings") else ""
        lines.append(f"  {item['tokens']:>6,} tok  {item['path']}{marked}")
    findings = report.get("findings") or []
    if findings:
        lines.append("")
        lines.append("  Findings (each one is a call or a stale reference, not a byte count):")
        for finding in findings:
            lines.append(
                f"    ✖ {finding['pattern']}  {finding['path']}:{finding['line']}"
            )
            lines.append(f"      {finding['cost']}")
            if finding.get("excerpt"):
                lines.append(f"      \"{finding['excerpt']}\"")
    else:
        lines.append("")
        lines.append("  No anti-pattern found: every instruction earns its place.")
    return "\n".join(lines) + "\n"
