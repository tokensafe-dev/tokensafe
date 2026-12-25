"""Deterministic OUMV User-Intent Classifier & Pre-Brief Builder (v5.26.0).

Runs locally in <10 ms with zero LLM calls to classify whether a prompt is:
- ``runtime_bug``     — HTTP 4xx/5xx, traceback, failing endpoint/route, crash
- ``ui_state``        — disabled button, form, modal, render/click bug
- ``impact_refactor`` — rename, refactor, contract/schema change, blast radius
- ``skip``            — CSS/docs/i18n/config or non-OUMV workspace (0 tokens)

Kill switch: ``TOKENSAFE_OUMV_PREBRIEF=0`` (default ON).
"""
from __future__ import annotations

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
import os
import re
from typing import Any, Dict, List, Optional

from tokensafe.oumv_router import SKIP_EXTS
from tokensafe.tokenizer import count_tokens

PREBRIEF_MARKER = "[TokenSafe OUMV Pre-Brief]"

_ROUTE_RE = re.compile(r"(?:^|\s)((?:GET|POST|PUT|PATCH|DELETE)\s+)?(/[a-zA-Z0-9_\-./:{}$]+)", re.IGNORECASE)
_FILE_REF_RE = re.compile(r"\b([a-zA-Z0-9_\-/]+\.(?:tsx|jsx|ts|js|vue|svelte|py|go|java|cs|php|css|scss|md|json|ya?ml))\b")
_COMPONENT_RE = re.compile(r"\b([A-Z][A-Za-z0-9]{2,}(?:Button|Modal|Form|Page|View|Panel|Card|Dialog|Table|List|Header|Nav|Service|Controller|Handler|Router|Store))\b")

_RUNTIME_BUG_RE = re.compile(
    r"\b(?:400|401|403|404|409|422|500|502|503|traceback|exception|error|crash|crashes|fails?|failing|broken|timeout|5xx|4xx)\b"
    r"|ошибк|падает|упал|не\s+работает|сломал|исключен|таймаут",
    re.IGNORECASE,
)
_UI_STATE_RE = re.compile(
    r"\b(?:disabled|unclickable|not\s+clickable|doesn'?t\s+render|won'?t\s+open|button|modal|dialog|form|dropdown|spinner|blank\s+screen)\b"
    r"|не\s+кликает|не\s+нажимает|не\s+открывает|не\s+рендер|кнопк|модал|форм[ауеы]|выключен|заблокирован",
    re.IGNORECASE,
)
_IMPACT_RE = re.compile(
    r"\b(?:rename|refactor|breaking\s+change|blast\s+radius|impact|contract|change\s+field|schema\s+change|callers|usages)\b"
    r"|что\s+сломает|переимен|рефактор|контракт|затрагива|последстви|кто\s+вызывает|импортёр",
    re.IGNORECASE,
)


def _prebrief_enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_OUMV_PREBRIEF", "1")
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _extract_target_hint(prompt_text: str) -> str:
    m_route = _ROUTE_RE.search(prompt_text)
    if m_route:
        path = m_route.group(2)
        if any(seg in path.lower() for seg in ("/api/", "/v1/", "/v2/", "/auth/", "/users", "/orders", "/health")):
            verb = (m_route.group(1) or "").strip().upper()
            return f"{verb} {path}".strip()
    for m_file in _FILE_REF_RE.finditer(prompt_text):
        fp = m_file.group(1)
        ext = os.path.splitext(fp)[1].lower()
        if ext and ext not in SKIP_EXTS:
            return fp
    m_comp = _COMPONENT_RE.search(prompt_text)
    if m_comp:
        return m_comp.group(1)
    return ""


def _is_pure_skip_prompt(prompt_text: str) -> bool:
    files = _FILE_REF_RE.findall(prompt_text)
    if not files:
        return False
    all_skipped = all(os.path.splitext(f)[1].lower() in SKIP_EXTS for f in files)
    if all_skipped and not _RUNTIME_BUG_RE.search(prompt_text) and not _IMPACT_RE.search(prompt_text):
        return True
    return False


def classify_user_intent(prompt_text: str, workspace: str = "") -> Dict[str, Any]:
    """Classify prompt intent into runtime_bug | ui_state | impact_refactor | skip."""
    text = str(prompt_text or "").strip()
    if not text or len(text) < 6:
        return {"intent": "skip", "target": "", "oumv_supported": False, "reason": "empty_prompt"}
    if _is_pure_skip_prompt(text):
        return {"intent": "skip", "target": "", "oumv_supported": False, "reason": "non_code_target"}

    intent = "skip"
    if _UI_STATE_RE.search(text):
        intent = "ui_state"
    elif _RUNTIME_BUG_RE.search(text):
        intent = "runtime_bug"
    elif _IMPACT_RE.search(text):
        intent = "impact_refactor"

    if intent == "skip":
        return {"intent": "skip", "target": "", "oumv_supported": False, "reason": "no_oumv_intent"}

    supported = False
    if workspace and os.path.isdir(workspace):
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            st = OUMVGateway.status(workspace_dir=workspace, warm_graph=False, mark_used=False)
            ds_pkgs = (st.get("detectedStack") or {}).get("packages") or []
            fe_st = str((st.get("frontend") or {}).get("status") or "").upper()
            be_st = str((st.get("backend") or {}).get("status") or "").upper()
            _ok_states = ("STATIC_SUPPORTED", "CONNECTED", "LIVE", "READY")
            supported = bool(
                st.get("oumvSupported")
                or any(p.get("oumvSupported") for p in (st.get("packages") or []) if isinstance(p, dict))
                or any(p.get("oumvSupported") for p in ds_pkgs if isinstance(p, dict))
                or fe_st in _ok_states
                or be_st in _ok_states
            )
        except Exception as exc:
            _ts_record_swallowed("oumv_intent", exc)
            supported = False

    if not supported and workspace:
        return {"intent": "skip", "target": "", "oumv_supported": False, "reason": "unsupported_stack"}

    return {
        "intent": intent,
        "target": _extract_target_hint(text),
        "oumv_supported": supported,
        "reason": "matched",
    }


def _truncate_to_tokens(text: str, budget_tokens: int) -> str:
    if count_tokens(text) <= budget_tokens:
        return text
    lines = text.splitlines()
    kept: List[str] = []
    for ln in lines:
        cand = "\n".join(kept + [ln])
        if count_tokens(cand) > budget_tokens - 6:
            break
        kept.append(ln)
    return ("\n".join(kept) + "\n…") if kept else text[: budget_tokens * 3]


def build_oumv_prebrief(
    prompt_text: str,
    workspace: str,
    budget_tokens: int = 220,
) -> Optional[str]:
    """Build a compact (<= budget_tokens) OUMV pre-brief when intent & stack match."""
    if not _prebrief_enabled() or not workspace or not os.path.isdir(workspace):
        return None
    info = classify_user_intent(prompt_text, workspace)
    intent = info.get("intent") or "skip"
    if intent == "skip" or not info.get("oumv_supported"):
        return None

    target = str(info.get("target") or "").strip()
    parts: List[str] = [f"{PREBRIEF_MARKER} intent={intent}" + (f" target={target}" if target else "")]

    try:
        from tokensafe.oumv_gateway import OUMVGateway
        if intent == "runtime_bug":
            diag = OUMVGateway.diagnose(target=target or "", workspace_dir=workspace)
            if isinstance(diag, dict) and (diag.get("traces") or diag.get("summary") or diag.get("errors") or diag.get("observed")):
                parts.append(f"diagnose: {str(diag.get('summary') or diag.get('status') or 'ok')[:220]}")
        if target and not target.startswith(("GET ", "POST ", "PUT ", "PATCH ", "DELETE ", "/")):
            if intent == "impact_refactor":
                imp = OUMVGateway.understand(query="impact", target=target, workspace_dir=workspace)
                if isinstance(imp, dict):
                    callers = imp.get("affectedFiles") or imp.get("callSites") or imp.get("importers") or []
                    if callers:
                        parts.append(f"impact({len(callers)}): " + ", ".join(str(c)[:60] for c in list(callers)[:6]))
            else:
                br = OUMVGateway.brief(target=target, workspace_dir=workspace)
                if isinstance(br, dict):
                    ver = str(br.get("version") or ((br.get("file") or {}).get("version") if isinstance(br.get("file"), dict) else "") or "")
                    skel = str(br.get("skeleton") or "")[:350]
                    if ver:
                        parts.append(f"ver={ver[:20]}")
                    if skel:
                        parts.append(skel)
        if intent == "ui_state":
            parts.append("hint: use oumv(action='understand', query='why_state', target=...) or oumv(action='observe', level='L1').")
        elif intent == "impact_refactor":
            parts.append("hint: use oumv(action='understand', query='impact', target=...) before edits.")
        elif target.startswith(("GET ", "POST ", "PUT ", "PATCH ", "DELETE ", "/")):
            parts.append(f"hint: use smart_read_file(endpoint='{target}') for handler + cross-stack callers.")
        else:
            parts.append("hint: use oumv(action='brief', target=...) or smart_read_file(path=...).")
    except Exception as exc:
        _ts_record_swallowed("oumv_intent", exc)

    out = _truncate_to_tokens("\n".join(parts), max(60, int(budget_tokens)))
    return out
