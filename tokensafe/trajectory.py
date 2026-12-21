"""Session trajectory recorder (`tokensafe.trajectory` v1) and offline HTML viewer.

Consolidates agent transcripts, SQLite savings metrics, Review Gatekeeper
decisions, and eval study runs into one versioned JSON document, and renders a
self-contained single-file HTML timeline/comparison viewer (zero external assets).
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import datetime
import hashlib
import html as html_lib
import json
import os
import time
from typing import Any, Dict, List, Optional, Sequence

from tokensafe import __version__ as TOKENSAFE_VERSION
from tokensafe.atomic_io import write_text_atomic

TRAJECTORY_KIND = "tokensafe.trajectory"
SCHEMA_VERSION = 1


class TrajectoryError(ValueError):
    """Raised when loading, merging, or following a trajectory fails."""


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_ts(raw: Any) -> Optional[str]:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _seconds_between(start_iso: Optional[str], end_iso: Optional[str]) -> float:
    if not start_iso or not end_iso:
        return 0.0
    try:
        t0 = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        t1 = datetime.datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        return round(max(0.0, (t1 - t0).total_seconds()), 2)
    except ValueError:
        return 0.0


def _extract_transcript_steps(transcript_path: str) -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = []
    totals = {
        "turns": 0,
        "tool_calls": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "peak_context_tokens": 0,
        "errors": 0,
    }
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    agent = "unknown"

    with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh, 1):
            raw = line.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            ts = _parse_ts(
                rec.get("timestamp")
                or rec.get("created_at")
                or rec.get("startedAt")
                or rec.get("completedAt")
            )
            if ts:
                first_ts = first_ts or ts
                last_ts = ts

            rtype = str(rec.get("type") or "")
            if rtype == "PLANNER_RESPONSE" or ("input_tokens" in rec and "output_tokens" in rec):
                agent = "antigravity" if rtype == "PLANNER_RESPONSE" else agent
                inp = int(rec.get("input_tokens") or 0)
                cr = int(rec.get("cache_read_tokens") or 0)
                out = int(rec.get("output_tokens") or 0)
                totals["turns"] += 1
                totals["input_tokens"] += inp
                totals["cache_read_tokens"] += cr
                totals["output_tokens"] += out
                totals["peak_context_tokens"] = max(totals["peak_context_tokens"], inp + cr)
                steps.append({
                    "n": len(steps) + 1,
                    "kind": "llm_turn",
                    "at": ts,
                    "actor": agent,
                    "tool": "",
                    "status": "ok",
                    "tokens": {"input": inp, "cache_read": cr, "output": out},
                    "detail": f"Turn {totals['turns']} (in={inp}, cache={cr}, out={out})",
                })
                for tc in rec.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        tname = str(tc.get("name") or tc.get("tool_name") or "tool")
                        totals["tool_calls"] += 1
                        steps.append({
                            "n": len(steps) + 1,
                            "kind": "tool_call",
                            "at": ts,
                            "actor": agent,
                            "tool": tname,
                            "status": "ok",
                            "tokens": {},
                            "detail": f"Called {tname}",
                        })
            elif rtype == "model_io" or ("request" in rec and "response" in rec):
                agent = "zcode"
                resp = rec.get("response") or {}
                u = resp.get("usage") or {}
                inp = int(u.get("inputTokens") or u.get("input_tokens") or 0)
                cr = int(u.get("cacheReadTokens") or u.get("cache_read_input_tokens") or 0)
                out = int(u.get("outputTokens") or u.get("output_tokens") or 0)
                totals["turns"] += 1
                totals["input_tokens"] += inp
                totals["cache_read_tokens"] += cr
                totals["output_tokens"] += out
                totals["peak_context_tokens"] = max(totals["peak_context_tokens"], inp + cr)
                steps.append({
                    "n": len(steps) + 1,
                    "kind": "llm_turn",
                    "at": ts,
                    "actor": "zcode",
                    "tool": "",
                    "status": "ok",
                    "tokens": {"input": inp, "cache_read": cr, "output": out},
                    "detail": f"Model turn {totals['turns']}",
                })
                for tc in resp.get("toolCalls") or []:
                    if isinstance(tc, dict):
                        tname = str(tc.get("toolName") or tc.get("name") or "tool")
                        totals["tool_calls"] += 1
                        steps.append({
                            "n": len(steps) + 1,
                            "kind": "tool_call",
                            "at": ts,
                            "actor": "zcode",
                            "tool": tname,
                            "status": "ok",
                            "tokens": {},
                            "detail": f"Called {tname}",
                        })
            elif rtype in ("TOOL_CALL", "tool_use", "tool_result"):
                tname = str(rec.get("tool") or rec.get("name") or "tool")
                is_err = bool(rec.get("error") or rec.get("is_error"))
                if is_err:
                    totals["errors"] += 1
                totals["tool_calls"] += 1
                steps.append({
                    "n": len(steps) + 1,
                    "kind": "error" if is_err else "tool_call",
                    "at": ts,
                    "actor": agent,
                    "tool": tname,
                    "status": "error" if is_err else "ok",
                    "tokens": {},
                    "detail": str(rec.get("error") or f"Tool {tname}"),
                })

    return {
        "agent": agent,
        "steps": steps,
        "totals": totals,
        "first_ts": first_ts,
        "last_ts": last_ts,
    }


def _load_metrics_steps(db_path: Optional[str], session_id: Optional[str], limit: int = 200) -> Dict[str, Any]:
    if not db_path or not os.path.isfile(db_path):
        return {"status": "missing", "steps": [], "saved_measured": 0, "saved_estimated": 0, "cost_usd": 0.0}
    try:
        from tokensafe.metrics import MetricsTracker, USD_PER_TOKEN, resolve_measurement

        tracker = MetricsTracker(db_path=db_path)
        with tracker._get_connection() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT event_type, original_tokens, optimized_tokens, saved_tokens, timestamp, details, measurement "
                    "FROM events WHERE session_id = ? OR conversation_id = ? ORDER BY id ASC LIMIT ?",
                    (session_id, session_id, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT event_type, original_tokens, optimized_tokens, saved_tokens, timestamp, details, measurement "
                    "FROM events ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
                rows = list(reversed(rows))
        steps: List[Dict[str, Any]] = []
        measured = 0
        estimated = 0
        for r in rows:
            ev_type, orig_t, opt_t, saved_t, ts_raw, details_raw, meas = r
            saved = int(saved_t or 0)
            basis = resolve_measurement(str(ev_type or ""), meas)
            if basis == "measured":
                measured += saved
            else:
                estimated += saved
            tool_name = ""
            if details_raw:
                try:
                    tool_name = str(json.loads(details_raw).get("tool") or "")
                except Exception:
                    tool_name = ""
            steps.append({
                "kind": "saving",
                "at": _parse_ts(ts_raw),
                "actor": "tokensafe",
                "tool": tool_name or str(ev_type or ""),
                "status": "ok",
                "tokens": {
                    "original": int(orig_t or 0),
                    "optimized": int(opt_t or 0),
                    "saved": saved,
                    "basis": basis,
                },
                "detail": f"{tool_name or ev_type}: saved {saved} ({basis})",
            })
        return {
            "status": "ok",
            "steps": steps,
            "saved_measured": measured,
            "saved_estimated": estimated,
            "cost_usd": round((measured + estimated) * USD_PER_TOKEN, 4),
        }
    except Exception as exc:
        return {"status": "unreadable", "reason": str(exc), "steps": [], "saved_measured": 0, "saved_estimated": 0, "cost_usd": 0.0}


def _load_study_summary(study_dir: Optional[str]) -> Dict[str, Any]:
    if not study_dir or not os.path.isdir(study_dir):
        return {"status": "missing"}
    report_path = os.path.join(study_dir, "report.json")
    if not os.path.isfile(report_path):
        return {"status": "missing"}
    try:
        with open(report_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return {"status": "ok", "report": data}
    except Exception as exc:
        return {"status": "unreadable", "reason": str(exc)}


def load_trajectory(path: str) -> Dict[str, Any]:
    """Load and validate a `tokensafe.trajectory` JSON document."""
    with open(path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict) or doc.get("kind") != TRAJECTORY_KIND:
        raise TrajectoryError(f"{path}: not a {TRAJECTORY_KIND} file")
    ver = int(doc.get("schema_version") or 0)
    if ver > SCHEMA_VERSION or ver < 1:
        raise TrajectoryError(f"{path}: unsupported trajectory schema_version {ver}")
    return doc


def record_trajectory(
    *,
    transcript_path: Optional[str] = None,
    metrics_db_path: Optional[str] = None,
    session_id: Optional[str] = None,
    study_dir: Optional[str] = None,
    project: str = "",
    label: str = "",
    output_path: Optional[str] = None,
    site_path: Optional[str] = None,
    complete: bool = True,
) -> Dict[str, Any]:
    """Assemble (or incrementally update) a `tokensafe.trajectory` document."""
    now = _utc_now()
    sources: Dict[str, str] = {}
    all_steps: List[Dict[str, Any]] = []
    totals: Dict[str, Any] = {
        "wall_seconds": 0.0,
        "turns": 0,
        "tool_calls": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "peak_context_tokens": 0,
        "saved_measured_tokens": 0,
        "saved_estimated_tokens": 0,
        "cost_saved_usd": 0.0,
        "errors": 0,
    }
    unknowns: List[Dict[str, str]] = []
    limitations: List[str] = []

    run_seed = "|".join([
        os.path.abspath(transcript_path) if transcript_path else "",
        os.path.abspath(metrics_db_path) if metrics_db_path else "",
        session_id or "",
        os.path.abspath(study_dir) if study_dir else "",
    ])
    run_id = hashlib.sha256(run_seed.encode("utf-8")).hexdigest()[:16]

    agent_name = "unknown"
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None

    if transcript_path:
        if os.path.isfile(transcript_path):
            try:
                parsed = _extract_transcript_steps(transcript_path)
                sources["transcript"] = "ok"
                agent_name = parsed["agent"]
                all_steps.extend(parsed["steps"])
                t = parsed["totals"]
                for k in ("turns", "tool_calls", "input_tokens", "cache_read_tokens", "output_tokens", "peak_context_tokens", "errors"):
                    totals[k] += int(t[k])
                first_ts = parsed["first_ts"]
                last_ts = parsed["last_ts"]
            except Exception as exc:
                sources["transcript"] = "unreadable"
                unknowns.append({"area": "transcript", "reason": str(exc), "requires": "valid_transcript"})
        else:
            sources["transcript"] = "missing"
    else:
        sources["transcript"] = "missing"

    if metrics_db_path is None:
        try:
            from tokensafe.paths import resolve_data_dir
            default_db = os.path.join(resolve_data_dir(), "metrics.db")
            if os.path.isfile(default_db):
                metrics_db_path = default_db
        except Exception as _ts_exc:
            _ts_record_swallowed('trajectory', _ts_exc)

    m_res = _load_metrics_steps(metrics_db_path, session_id)
    sources["metrics_db"] = m_res["status"]
    if m_res["status"] == "ok":
        all_steps.extend(m_res["steps"])
        totals["saved_measured_tokens"] = m_res["saved_measured"]
        totals["saved_estimated_tokens"] = m_res["saved_estimated"]
        totals["cost_saved_usd"] = m_res["cost_usd"]
    elif m_res["status"] == "unreadable":
        unknowns.append({"area": "metrics_db", "reason": m_res.get("reason", "unreadable"), "requires": "sqlite_db"})

    st_res = _load_study_summary(study_dir)
    sources["study"] = st_res["status"]
    study_payload = st_res.get("report")

    if sources["transcript"] != "ok":
        limitations.append("No host transcript attached; LLM turn tokens and wall-clock intervals are absent.")
    if sources["metrics_db"] != "ok":
        limitations.append("No TokenSafe metrics.db attached; per-tool savings events are absent.")

    # Chronological merge keeping relative order when timestamps match or are None.
    all_steps.sort(key=lambda s: (s.get("at") or "9999", s.get("n") or 0))
    for i, st in enumerate(all_steps, 1):
        st["n"] = i

    totals["wall_seconds"] = _seconds_between(first_ts, last_ts)

    existing_snapshots = 0
    first_recorded = now
    samples: List[Dict[str, Any]] = []
    final_label = label

    if output_path and os.path.isfile(output_path):
        prev = load_trajectory(output_path)
        if prev.get("run_id") and prev.get("run_id") != run_id:
            raise TrajectoryError(
                f"{output_path} belongs to run_id={prev.get('run_id')}, refusing to overwrite with {run_id}"
            )
        rec_meta = prev.get("recorder") or {}
        existing_snapshots = int(rec_meta.get("snapshots") or 0)
        first_recorded = str(rec_meta.get("first_recorded_at") or now)
        samples = list(prev.get("samples") or [])
        if not final_label:
            final_label = str(prev.get("label") or "")

    sample = {
        "at": now,
        "steps": len(all_steps),
        "turns": totals["turns"],
        "input_tokens": totals["input_tokens"],
        "saved_tokens": totals["saved_measured_tokens"] + totals["saved_estimated_tokens"],
        "peak_context_tokens": totals["peak_context_tokens"],
    }
    if not samples or (
        samples[-1].get("steps") != sample["steps"]
        or samples[-1].get("input_tokens") != sample["input_tokens"]
        or samples[-1].get("saved_tokens") != sample["saved_tokens"]
    ):
        samples.append(sample)

    doc: Dict[str, Any] = {
        "kind": TRAJECTORY_KIND,
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "project": project or os.path.basename(os.getcwd()) or "workspace",
        "label": final_label or agent_name,
        "agent": agent_name,
        "recorder": {
            "tokensafe": TOKENSAFE_VERSION,
            "recorded_at": now,
            "first_recorded_at": first_recorded,
            "snapshots": existing_snapshots + 1,
            "complete": bool(complete),
        },
        "sources": sources,
        "totals": totals,
        "steps": all_steps,
        "samples": samples,
        "unknowns": unknowns,
        "limitations": limitations,
    }
    if study_payload:
        doc["study"] = {
            "arms": study_payload.get("arms"),
            "comparisons": study_payload.get("comparisons"),
        }

    if output_path:
        write_text_atomic(output_path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    if site_path:
        html_text = render_trajectory_html([doc], title=f"{doc['project']} — {doc['label']}")
        write_text_atomic(site_path, html_text)
    return doc


def follow_trajectory(
    *,
    output_path: str,
    interval: float = 5.0,
    max_seconds: float = 60.0,
    site_path: Optional[str] = None,
    **record_kwargs: Any,
) -> Dict[str, Any]:
    """Poll sources until `max_seconds` elapses, updating `output_path` incrementally."""
    deadline = time.monotonic() + max(0.1, float(max_seconds))
    sleep_s = max(0.2, float(interval))
    doc = record_trajectory(output_path=output_path, site_path=site_path, complete=False, **record_kwargs)
    while time.monotonic() < deadline:
        time.sleep(min(sleep_s, max(0.05, deadline - time.monotonic())))
        doc = record_trajectory(output_path=output_path, site_path=site_path, complete=False, **record_kwargs)
    return record_trajectory(output_path=output_path, site_path=site_path, complete=True, **record_kwargs)


def render_trajectory_html(trajectories: Sequence[Dict[str, Any]], title: str = "TokenSafe Trajectory") -> str:
    """Render 0, 1, or N trajectories into a self-contained offline HTML viewer."""
    safe_title = html_lib.escape(title or "TokenSafe Trajectory")
    raw_json = json.dumps(list(trajectories), ensure_ascii=False).replace("</", "<\\/")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{safe_title}</title>
<style>
:root {{
  --canvas: #fafafa; --surface: #ffffff; --surface-2: #f2f6f5; --line: #dbe4e2;
  --ink: #0b1214; --ink-2: #3a494e; --ink-3: #55656a; --accent: #047857;
  --accent-soft: #e2f5ee; --info: #0369a1; --info-soft: #e0f2fe;
  --warn: #9a4107; --warn-soft: #fef3c7; --danger: #be123c; --danger-soft: #ffe4e6;
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--canvas); color: var(--ink); line-height: 1.5; }}
header {{ background: var(--surface); border-bottom: 1px solid var(--line); padding: 18px 28px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }}
header h1 {{ margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.01em; }}
.badge {{ display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: var(--accent-soft); color: var(--accent); }}
main {{ max-width: 1220px; margin: 0 auto; padding: 24px 28px 60px; display: grid; gap: 20px; }}
.card {{ background: var(--surface); border: 1px solid var(--line); border-radius: 16px; padding: 18px 20px; box-shadow: 0 12px 28px -22px rgba(11,18,20,0.22); }}
.kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }}
.kpi {{ background: var(--surface-2); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }}
.kpi .label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--ink-3); }}
.kpi .val {{ font-size: 22px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line); font-variant-numeric: tabular-nums; }}
th {{ color: var(--ink-3); font-size: 12px; font-weight: 600; }}
.scrubber {{ display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }}
input[type=range] {{ flex: 1; min-width: 200px; accent-color: var(--accent); }}
.steps {{ max-height: 440px; overflow: auto; border: 1px solid var(--line); border-radius: 10px; }}
.step {{ display: grid; grid-template-columns: 52px 92px 140px 1fr; gap: 10px; padding: 8px 12px; border-bottom: 1px solid var(--line); font-size: 12.5px; align-items: center; }}
.step.err {{ background: var(--danger-soft); }}
.step.dim {{ opacity: 0.35; }}
.pill {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; padding: 2px 7px; border-radius: 6px; background: var(--surface-2); color: var(--ink-2); text-align: center; }}
.pill.saving {{ background: var(--accent-soft); color: var(--accent); }}
.pill.error {{ background: var(--danger-soft); color: var(--danger); }}
.pill.llm_turn {{ background: var(--info-soft); color: var(--info); }}
.dropzone {{ border: 2px dashed var(--line); border-radius: 14px; padding: 28px; text-align: center; color: var(--ink-3); background: var(--surface-2); }}
</style>
</head>
<body>
<header>
  <div>
    <h1>{safe_title}</h1>
    <div style="font-size:12px;color:var(--ink-3)">Offline TokenSafe Trajectory Viewer · schema v{SCHEMA_VERSION}</div>
  </div>
  <div style="display:flex;gap:10px;align-items:center">
    <label class="badge" style="cursor:pointer">Load JSON <input id="fileInput" type="file" multiple accept=".json" style="display:none" /></label>
  </div>
</header>
<main id="app"></main>
<script>
const INITIAL = {raw_json};
let runs = Array.isArray(INITIAL) ? INITIAL : [];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}})[c]);
const fmt = (n) => Number(n || 0).toLocaleString();

function render() {{
  const root = document.getElementById("app");
  if (!runs.length) {{
    root.innerHTML = `<div class="card dropzone">No trajectory embedded. Choose one or more <code>trajectory.json</code> files via <b>Load JSON</b> to inspect or compare runs offline.</div>`;
    return;
  }}
  let html = "";
  if (runs.length > 1) {{
    html += `<div class="card"><h2 style="margin:0 0 10px;font-size:15px">Side-by-Side Comparison</h2><table><thead><tr><th>Run / Label</th><th>Agent</th><th>Turns</th><th>Tool Calls</th><th>Input Tokens</th><th>Cache Read</th><th>Output</th><th>Saved (M+E)</th><th>Wall (s)</th><th>Errors</th></tr></thead><tbody>`;
    for (const r of runs) {{
      const t = r.totals || {{}};
      const saved = (t.saved_measured_tokens || 0) + (t.saved_estimated_tokens || 0);
      html += `<tr><td><b>${{esc(r.label || r.project)}}</b></td><td>${{esc(r.agent)}}</td><td>${{fmt(t.turns)}}</td><td>${{fmt(t.tool_calls)}}</td><td>${{fmt(t.input_tokens)}}</td><td>${{fmt(t.cache_read_tokens)}}</td><td>${{fmt(t.output_tokens)}}</td><td style="color:var(--accent);font-weight:600">${{fmt(saved)}}</td><td>${{t.wall_seconds ?? 0}}</td><td>${{fmt(t.errors)}}</td></tr>`;
    }}
    html += `</tbody></table></div>`;
  }}
  runs.forEach((r, idx) => {{
    const t = r.totals || {{}};
    const steps = Array.isArray(r.steps) ? r.steps : [];
    const maxN = Math.max(1, steps.length);
    const saved = (t.saved_measured_tokens || 0) + (t.saved_estimated_tokens || 0);
    const unks = (r.unknowns || []).concat((r.limitations || []).map(x => ({{area: "limitation", reason: x}})));
    html += `<div class="card" data-run="${{idx}}">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:12px">
        <div><b>${{esc(r.project)}}</b> · <span class="badge">${{esc(r.label)}}</span></div>
        <div style="font-size:12px;color:var(--ink-3)">recorded ${{esc((r.recorder||{{}}).recorded_at)}} · snapshots ${{esc((r.recorder||{{}}).snapshots)}}</div>
      </div>
      <div class="kpis">
        <div class="kpi"><div class="label">Turns / Tools</div><div class="val">${{fmt(t.turns)}} / ${{fmt(t.tool_calls)}}</div></div>
        <div class="kpi"><div class="label">Input / Cache</div><div class="val">${{fmt(t.input_tokens)}} / ${{fmt(t.cache_read_tokens)}}</div></div>
        <div class="kpi"><div class="label">Peak Context</div><div class="val">${{fmt(t.peak_context_tokens)}}</div></div>
        <div class="kpi"><div class="label">Tokens Saved</div><div class="val" style="color:var(--accent)">${{fmt(saved)}}</div></div>
      </div>
      <div class="scrubber" style="margin:14px 0">
        <span style="font-size:12px;font-weight:600">Timeline Step: <span id="pos-${{idx}}">${{steps.length}}</span>/${{steps.length}}</span>
        <input type="range" min="1" max="${{maxN}}" value="${{maxN}}" oninput="scrub(${{idx}}, Number(this.value))" />
      </div>
      <div class="steps" id="steps-${{idx}}">
        ${{steps.map(s => `<div class="step ${{s.status === 'error' ? 'err' : ''}}" data-n="${{s.n}}">
          <span style="color:var(--ink-3)">#${{s.n}}</span>
          <span class="pill ${{esc(s.kind)}}">${{esc(s.kind)}}</span>
          <span style="font-family:ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis">${{esc(s.tool || s.actor)}}</span>
          <span>${{esc(s.detail)}}</span>
        </div>`).join("")}}
      </div>
      ${{unks.length ? `<div style="margin-top:12px;padding:10px 12px;border-radius:10px;background:var(--warn-soft);color:var(--warn);font-size:12.5px"><b>Sources &amp; Limitations:</b> ${{unks.map(u => esc(u.area + ': ' + u.reason)).join(' · ')}}</div>` : ""}}
    </div>`;
  }});
  root.innerHTML = html;
}}

window.scrub = function(runIdx, n) {{
  document.getElementById("pos-" + runIdx).textContent = n;
  const container = document.getElementById("steps-" + runIdx);
  for (const el of container.children) {{
    el.classList.toggle("dim", Number(el.dataset.n) > n);
  }}
}};

document.getElementById("fileInput").addEventListener("change", async (ev) => {{
  const loaded = [];
  for (const f of ev.target.files) {{
    try {{
      const parsed = JSON.parse(await f.text());
      if (parsed && parsed.kind === "{TRAJECTORY_KIND}") loaded.push(parsed);
    }} catch (_) {{}}
  }}
  if (loaded.length) {{ runs = loaded; render(); }}
}});
render();
</script>
</body>
</html>
"""
