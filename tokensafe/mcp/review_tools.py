"""Review Gatekeeper MCP tool handler."""

import json
import os
from typing import Any

from tokensafe.paths import safe_getcwd
from tokensafe.win_paths import is_within
from tokensafe.workspace_roots import known_roots

from tokensafe.mcp._shared import (
    _fallback_error,
    _input_error,
    _workspace_root,
    fget,
)


def handle_review_gatekeeper(name: str, args: dict, tracker: Any, quota: dict, is_quota_exceeded: bool) -> dict:
    raw_test_cmd = args.get("test_cmd")
    if raw_test_cmd is not None and str(raw_test_cmd).strip():
        return fget("_input_error", _input_error)(
            "review_gatekeeper",
            "arbitrary test_cmd execution is disabled in MCP mode",
            fix="Run tests locally or via CLI `tokensafe review --test-cmd`.",
        )

    raw_ws = str(args.get("workspace_dir") or args.get("root") or "").strip()
    ws = raw_ws or str(fget("_workspace_root", _workspace_root)() or fget("safe_getcwd", safe_getcwd)())
    if raw_ws:
        roots = fget("known_roots", known_roots)()
        ws_real = os.path.realpath(os.path.abspath(raw_ws))
        if roots and not any(fget("is_within", is_within)(ws_real, r) for r in roots):
            return fget("_input_error", _input_error)(
                "review_gatekeeper",
                f"workspace_dir '{raw_ws}' is outside known client roots",
                fix="Pass a workspace_dir inside the active project root.",
            )
        ws = ws_real

    try:
        from tokensafe import review_brief, review_gate
        from tokensafe.review_safety import validate_git_ref

        base_arg = args.get("base")
        head_arg = args.get("head")
        base_ref = validate_git_ref(str(base_arg)) if base_arg is not None and str(base_arg).strip() else None
        head_ref = validate_git_ref(str(head_arg)) if head_arg is not None and str(head_arg).strip() else None
        run_critic = args.get("critic") if isinstance(args.get("critic"), bool) else None
        include_bundle = bool(args.get("critic_bundle", True))
        report = review_gate.evaluate_review(
            ws,
            base=base_ref,
            head=head_ref,
            staged=bool(args.get("staged", False)),
            run_critic=run_critic,
            include_bundle=include_bundle,
            test_cmd=None,
            source="mcp",
        )
        fmt = str(args.get("format") or "json").lower()
        if fmt == "markdown":
            out_text = review_brief.render_markdown(report)
        else:
            out_text = fget("json", json).dumps(report.to_dict(include_bundle=include_bundle), ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": out_text}], "isError": (not report.allowed)}
    except ValueError as e:
        return fget("_input_error", _input_error)(
            "review_gatekeeper",
            str(e),
            fix="Provide valid git refs without leading '-', whitespace, or control characters.",
        )
    except Exception as e:
        return fget("_fallback_error", _fallback_error)("review_gatekeeper", f"review gatekeeper failed: {e}")
