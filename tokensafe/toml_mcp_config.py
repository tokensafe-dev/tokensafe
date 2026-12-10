"""
Codex CLI MCP config editor (TOML).

Codex keeps its MCP servers in `~/.codex/config.toml`, so the JSON manager
cannot wrap them. A general TOML serializer is the wrong tool here: it would
reformat a hand-edited file (comments, ordering, inline tables) and turn a
one-line change into an unreviewable diff.

This module edits by splice instead. It locates `[mcp_servers.<name>]`, parses
just the `command`/`args` values it needs, and rewrites those lines only. The
original definition is preserved in a `# tokensafe:orig {json}` comment inside
the table, so `unwrap` restores byte-identical content while remaining readable
to a human (and ignored by Codex's parser).

One documented limit: an `args` array spread over several lines is collapsed to
one line when wrapped, and unwrap restores the same values in that single-line
form — semantically identical, not byte-identical. The usual single-line form,
which is what Codex's own docs show, round-trips exactly.

Python's stdlib has `tomllib` for reading only, and only from 3.11; the project
supports 3.10, so the small subset parser below is the primary path. Tests
cross-check it against `tomllib` whenever the interpreter has one.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

MARKER_PREFIX = "# tokensafe:orig "
_TABLE_RE = re.compile(r"^\s*\[(?!\[)(?P<path>.+?)\]\s*(?:#.*)?$")
_KEY_RE = re.compile(r"^\s*(?P<key>[A-Za-z_][\w-]*)\s*=\s*(?P<value>.*)$")
_STRING_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'')


@dataclass
class TomlSection:
    path: Tuple[str, ...]
    header_index: int      # line index of the `[table]` header
    body_start: int        # first line after the header
    body_end: int          # exclusive


class TomlServerError(ValueError):
    """Raised when the file cannot be edited safely."""


# ---------------------------------------------------------------------------
# Subset parsing
# ---------------------------------------------------------------------------

def _unquote(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        inner = token[1:-1]
        if token[0] == "'":
            return inner
        try:
            return json.loads(f'"{inner}"')
        except Exception:
            return inner
    return token


def _split_table_path(raw: str) -> Tuple[str, ...]:
    """`mcp_servers."my server"` -> ("mcp_servers", "my server")."""
    parts: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    for ch in raw:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            current.append(ch)
        elif ch == ".":
            parts.append(_unquote("".join(current)))
            current = []
        else:
            current.append(ch)
    tail = _unquote("".join(current))
    if tail:
        parts.append(tail)
    return tuple(parts)


def iter_sections(text: str) -> List[TomlSection]:
    lines = text.splitlines()
    headers: List[Tuple[int, Tuple[str, ...]]] = []
    for idx, line in enumerate(lines):
        match = _TABLE_RE.match(line)
        if match:
            headers.append((idx, _split_table_path(match.group("path"))))
    sections: List[TomlSection] = []
    for pos, (idx, path) in enumerate(headers):
        end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        sections.append(TomlSection(path=path, header_index=idx, body_start=idx + 1, body_end=end))
    return sections


def find_section(text: str, server_name: str) -> Optional[TomlSection]:
    for section in iter_sections(text):
        if len(section.path) == 2 and section.path[0] == "mcp_servers" and section.path[1] == server_name:
            return section
    return None


def _scan_value(lines: Sequence[str], start: int, end: int) -> Optional[Tuple[str, int]]:
    """Returns (raw literal text, last line index) for a possibly multi-line value."""
    if start >= end:
        return None
    match = _KEY_RE.match(lines[start])
    if not match:
        return None
    first = match.group("value")
    stripped = first.strip()
    if not stripped:
        return None
    if not stripped.startswith("["):
        return stripped, start
    # Array: accumulate until brackets balance outside strings.
    depth = 0
    quote: Optional[str] = None
    for idx in range(start, end):
        chunk = lines[idx] if idx > start else first
        for ch in chunk:
            if quote:
                if ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
        if depth <= 0:
            return " ".join(l.strip() for l in lines[start:idx + 1]).split("=", 1)[1].strip(), idx
    return None


def _parse_string_array(raw: str) -> List[str]:
    tokens = _STRING_TOKEN_RE.findall(raw)
    remainder = _STRING_TOKEN_RE.sub("", raw).replace("[", "").replace("]", "").replace(",", "")
    if remainder.strip():
        raise TomlServerError(
            f"args holds non-string elements ({remainder.strip()!r}); wrap this server by hand"
        )
    return [_unquote(token) for token in tokens]


def _parse_string(raw: str) -> str:
    raw = raw.strip()
    if raw[:1] not in ('"', "'"):
        raise TomlServerError(f"expected a quoted string, got {raw[:40]!r}")
    return _unquote(raw)


def _find_key(lines: Sequence[str], section: TomlSection, key: str) -> Optional[Tuple[int, int, str]]:
    """Returns (first_line, last_line, raw_value) for `key = value` in the section."""
    for idx in range(section.body_start, section.body_end):
        if lines[idx].lstrip().startswith(MARKER_PREFIX):
            continue
        match = _KEY_RE.match(lines[idx])
        if not match or match.group("key") != key:
            continue
        scanned = _scan_value(lines, idx, section.body_end)
        if scanned is None:
            return None
        raw, last = scanned
        return idx, last, raw
    return None


def list_servers(text: str) -> List[Dict[str, Any]]:
    """Server entries of `[mcp_servers.*]` tables with their wrap state."""
    lines = text.splitlines()
    found: List[Dict[str, Any]] = []
    for section in iter_sections(text):
        if len(section.path) != 2 or section.path[0] != "mcp_servers":
            continue
        name = section.path[1]
        orig: Optional[Dict[str, Any]] = None
        for idx in range(section.body_start, section.body_end):
            line = lines[idx]
            if line.lstrip().startswith(MARKER_PREFIX):
                try:
                    orig = json.loads(line.lstrip()[len(MARKER_PREFIX):])
                except Exception:
                    orig = None
                break
        command_loc = _find_key(lines, section, "command")
        args_loc = _find_key(lines, section, "args")
        try:
            command = _parse_string(command_loc[2]) if command_loc else ""
            args = _parse_string_array(args_loc[2]) if args_loc else []
        except TomlServerError:
            command, args = "", []
        found.append({
            "agent": "Codex CLI",
            "server_name": name,
            "command": command,
            "args": args,
            "is_wrapped": orig is not None,
            "orig_def": orig,
        })
    return found


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------

def _toml_string(value: str) -> str:
    """A TOML basic string. json.dumps produces an accepted subset."""
    return json.dumps(str(value), ensure_ascii=False)


def _toml_string_array(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_string(v) for v in values) + "]"


def _replace_lines(lines: List[str], replacements: List[Tuple[int, int, str]]) -> List[str]:
    """Applies (first, last_inclusive, new_text) from the bottom up."""
    out = list(lines)
    for first, last, new_text in sorted(replacements, key=lambda r: r[0], reverse=True):
        out[first:last + 1] = new_text.splitlines()
    return out


def wrap_server_text(
    text: str,
    server_name: str,
    proxy_cmd: str,
    proxy_args: Sequence[str],
) -> str:
    """Rewrites one server to route through `tokensafe mcp-proxy`."""
    section = find_section(text, server_name)
    if section is None:
        raise TomlServerError(f"no [mcp_servers.{server_name}] table in this file")
    lines = text.splitlines()
    if any(lines[idx].lstrip().startswith(MARKER_PREFIX)
           for idx in range(section.body_start, section.body_end)):
        raise TomlServerError(f"server {server_name!r} is already wrapped")

    command_loc = _find_key(lines, section, "command")
    if command_loc is None:
        raise TomlServerError(f"server {server_name!r} has no command key")
    args_loc = _find_key(lines, section, "args")

    original = {
        "command": _parse_string(command_loc[2]),
        "args": _parse_string_array(args_loc[2]) if args_loc else [],
        # Remembered so unwrap restores a server that never had `args`
        # instead of leaving a synthetic `args = []` behind.
        "args_present": args_loc is not None,
    }
    marker = MARKER_PREFIX + json.dumps(original, ensure_ascii=False)

    new_command = f"command = {_toml_string(proxy_cmd)}"
    new_args = f"args = {_toml_string_array(proxy_args)}"
    if args_loc:
        replacements: List[Tuple[int, int, str]] = [
            (command_loc[0], command_loc[1], new_command),
            (args_loc[0], args_loc[1], new_args),
        ]
    else:
        # No args key yet: emit both lines in one replacement so the two edits
        # cannot overwrite each other.
        replacements = [(command_loc[0], command_loc[1], new_command + "\n" + new_args)]
    lines = _replace_lines(lines, replacements)
    lines.insert(section.header_index + 1, marker)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def unwrap_server_text(text: str, server_name: str) -> str:
    """Restores `command`/`args` from the marker and drops it."""
    section = find_section(text, server_name)
    if section is None:
        raise TomlServerError(f"no [mcp_servers.{server_name}] table in this file")
    lines = text.splitlines()
    marker_index: Optional[int] = None
    original: Optional[Dict[str, Any]] = None
    for idx in range(section.body_start, section.body_end):
        stripped = lines[idx].lstrip()
        if stripped.startswith(MARKER_PREFIX):
            marker_index = idx
            try:
                original = json.loads(stripped[len(MARKER_PREFIX):])
            except Exception as exc:
                raise TomlServerError(f"unreadable TokenSafe marker on line {idx + 1}: {exc}")
            break
    if marker_index is None or not isinstance(original, dict) or "command" not in original:
        raise TomlServerError(f"server {server_name!r} is not wrapped by TokenSafe")

    command_loc = _find_key(lines, section, "command")
    args_loc = _find_key(lines, section, "args")
    if command_loc is None:
        raise TomlServerError(f"server {server_name!r} lost its command key while wrapped")

    new_command = f"command = {_toml_string(original['command'])}"
    new_args = f"args = {_toml_string_array(original.get('args') or [])}"
    if args_loc and not original.get("args_present", True):
        # The server had no args key before wrapping: drop the synthetic line.
        replacements: List[Tuple[int, int, str]] = [
            (command_loc[0], command_loc[1], new_command),
            (args_loc[0], args_loc[1], ""),
        ]
    elif args_loc:
        replacements = [
            (command_loc[0], command_loc[1], new_command),
            (args_loc[0], args_loc[1], new_args),
        ]
    else:
        replacements = [(command_loc[0], command_loc[1], new_command + "\n" + new_args)]
    lines = _replace_lines(lines, replacements)
    # The marker moved if it sat above the replaced lines.
    for idx in range(len(lines)):
        if lines[idx].lstrip().startswith(MARKER_PREFIX):
            del lines[idx]
            break
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


# ---------------------------------------------------------------------------
# Disable / enable
# ---------------------------------------------------------------------------

# A disabled table is its own lines echoed behind this prefix. Commenting the
# block (instead of deleting it) is what makes `enable` byte-exact: nothing is
# reformatted, so a later enable restores the file exactly as the user wrote it.
DISABLE_PREFIX = "# tokensafe:disabled "


def _server_block_end(lines: Sequence[str], start: int, server_name: str) -> int:
    """Last line (exclusive) of `[mcp_servers.<name>]` plus its subtables.

    `.env`, `.http_headers` and friends belong to the server; leaving them live
    while the header is commented would attach them to whatever table precedes.
    The block stops at the next table that is not a subtable of this server."""
    end = len(lines)
    for section in iter_sections("\n".join(lines)):
        if section.header_index <= start:
            continue
        if len(section.path) >= 2 and section.path[0] == "mcp_servers" and section.path[1] == server_name:
            continue
        end = section.header_index
        break
    return end


def disabled_server_names(text: str) -> List[str]:
    """Servers whose table is currently commented out by TokenSafe."""
    names: List[str] = []
    for line in text.splitlines():
        if not line.startswith(DISABLE_PREFIX):
            continue
        match = _TABLE_RE.match(line[len(DISABLE_PREFIX):])
        if not match:
            continue
        path = _split_table_path(match.group("path"))
        if len(path) == 2 and path[0] == "mcp_servers" and path[1] not in names:
            names.append(path[1])
    return names


def disable_server_text(text: str, server_name: str) -> str:
    """Comments out one server table, keeping every line for `enable`."""
    section = find_section(text, server_name)
    if section is None:
        return text
    lines = text.splitlines()
    end = _server_block_end(lines, section.header_index, server_name)
    marked = [DISABLE_PREFIX + line for line in lines[section.header_index:end]]
    lines[section.header_index:end] = marked
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def enable_server_text(text: str, server_name: str) -> str:
    """Restores a table commented out by `disable_server_text`, byte for byte."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if not line.startswith(DISABLE_PREFIX):
            continue
        match = _TABLE_RE.match(line[len(DISABLE_PREFIX):])
        if not match:
            continue
        path = _split_table_path(match.group("path"))
        if len(path) != 2 or path[0] != "mcp_servers" or path[1] != server_name:
            continue
        end = idx
        while end < len(lines) and lines[end].startswith(DISABLE_PREFIX):
            end += 1
        lines[idx:end] = [marked[len(DISABLE_PREFIX):] for marked in lines[idx:end]]
        return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    return text


def write_text(path: str, text: str) -> None:
    """Atomic write with a one-time `.bak.tokensafe` backup."""
    backup = f"{path}.bak.tokensafe"
    if not os.path.exists(backup):
        with open(backup, "w", encoding="utf-8") as handle:
            handle.write(read_text(path))
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


def is_toml_path(path: str) -> bool:
    return str(path).lower().endswith(".toml")
