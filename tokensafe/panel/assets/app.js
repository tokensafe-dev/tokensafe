/* TokenSafe Control Panel — vanilla ES2020, no build step.
   Everything rendered into the DOM goes through esc(); server payloads are
   data, never markup. */

const token = document.querySelector('meta[name="panel-token"]').content;
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const TAU = Math.PI * 2;

const state = {
  overview: null,
  team: null,
  config: null,
  mcp: null,
  mcpPending: null,
  projects: [],
  commands: [],
  doctor: {},
  doctorPending: new Set(),
  drawerId: null,
  drawerData: null,
  run: null,
  runTimer: null,
  palette: { open: false, items: [], index: 0, query: "", armed: null, armTimer: null, param: null },
  pending: new Set(),
  projectsHash: "",
  connected: null,
  nextHidden: "",
  nextSignature: "",
  nextRendered: "",
  platformForm: { projectId: null, platform: "github" },
};

/* --------------------------------------------------------------------- utils */

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

function fmtInt(value) {
  const n = Number(value) || 0;
  return n.toLocaleString("en-US");
}

function fmtTokens(value) {
  const n = Number(value) || 0;
  const abs = Math.abs(n);
  if (abs >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (abs >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (abs >= 1e4) return (n / 1e3).toFixed(1) + "K";
  return fmtInt(n);
}

function fmtUsd(value) {
  const n = Number(value) || 0;
  if (!n) return "$0.00";
  if (n >= 1000) return "$" + fmtTokens(n);
  if (n >= 100) return "$" + n.toFixed(0);
  return "$" + n.toFixed(2);
}

function fmtPct(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return (n >= 10 ? n.toFixed(0) : n.toFixed(1)) + "%";
}

function fmtBytes(value) {
  const n = Number(value) || 0;
  const abs = Math.abs(n);
  if (abs >= 1 << 30) return (n / (1 << 30)).toFixed(1) + " GB";
  if (abs >= 1 << 20) return (n / (1 << 20)).toFixed(1) + " MB";
  if (abs >= 1 << 10) return (n / (1 << 10)).toFixed(1) + " KB";
  return fmtInt(n) + " B";
}

function fmtDate(iso) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
  if (!match) return "—";
  const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return date.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

function dayLetter(iso) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
  if (!match) return "·";
  const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return ["S", "M", "T", "W", "T", "F", "S"][date.getDay()];
}

function timeAgo(value) {
  let ts = Number(value) || 0;
  if (!ts && typeof value === "string" && value.trim()) {
    ts = Date.parse(value.replace(" ", "T")) / 1000;
    if (!Number.isFinite(ts)) ts = 0;
  }
  if (!ts) return "never";
  const diff = Math.max(0, Date.now() / 1000 - ts);
  if (diff < 90) return "just now";
  if (diff < 3600) return Math.round(diff / 60) + "m ago";
  if (diff < 86400) return Math.round(diff / 3600) + "h ago";
  return Math.round(diff / 86400) + "d ago";
}

function shortPath(path) {
  const text = String(path || "");
  const home = text.replace(/^\/(?:Users|home)\/[^/]+/, "~");
  return home.length > 58 ? "…" + home.slice(-57) : home;
}

function animateNumber(node, to, formatter) {
  const target = Number(to) || 0;
  const from = Number(node.dataset.value || 0);
  node.dataset.value = String(target);
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduce || from === target) {
    node.textContent = formatter(target);
    return;
  }
  const start = performance.now();
  const duration = 720;
  const step = (now) => {
    const t = Math.min(1, (now - start) / duration);
    const eased = 1 - Math.pow(1 - t, 3);
    node.textContent = formatter(from + (target - from) * eased);
    if (t < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/* ----------------------------------------------------------------------- api */

async function api(path, options = {}) {
  const init = { method: options.method || "GET", headers: { "X-Panel-Token": token } };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (err) {
    setConnected(false);
    throw new Error("panel is unreachable");
  }
  let payload = null;
  try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok) {
    throw new Error((payload && payload.error) || `request failed (${response.status})`);
  }
  setConnected(true);
  return payload;
}

function setConnected(ok) {
  const conn = $("#conn");
  if (state.connected === ok) return;
  state.connected = ok;
  conn.classList.toggle("offline", !ok);
  $("span", conn).textContent = ok ? "local" : "offline";
}

/* -------------------------------------------------------------------- toasts */

function toast(message, kind = "") {
  const node = document.createElement("div");
  node.className = "toast" + (kind ? " " + kind : "");
  node.textContent = message;
  $("#toasts").appendChild(node);
  requestAnimationFrame(() => node.classList.add("in"));
  setTimeout(() => {
    node.classList.remove("in");
    setTimeout(() => node.remove(), 320);
  }, 4200);
}

/* ------------------------------------------------------------------- reveal */

function initReveal() {
  const nodes = $$(".reveal, [data-reveal]");
  const io = new IntersectionObserver((entries) => {
    entries.forEach((entry) => {
      if (!entry.isIntersecting) return;
      entry.target.classList.add("is-in");
      io.unobserve(entry.target);
    });
  }, { threshold: 0.1 });
  nodes.forEach((node, index) => {
    node.style.setProperty("--i", String(Math.min(index, 12)));
    io.observe(node);
  });
}

/* ------------------------------------------------------------------ overview */

function renderOverview() {
  const data = state.overview;
  if (!data) return;
  const stats = data.stats || {};
  const versions = data.versions || {};
  const quality = data.quality || {};
  const license = data.license || {};
  const health = data.health || {};

  renderVersionChips(versions);
  renderHero(stats);
  renderWeek(stats);
  renderTax(quality);
  renderCost(data.cost);
  renderSteps(stats);
  renderLicense(license, health);
  renderOumvAdoption(stats.oumv_adoption);
  renderCommandAccuracy(data.command_accuracy || stats.command_accuracy);
  renderVersions(versions, health);

  if (health.data_dir) $("#foot-data").textContent = shortPath(health.data_dir);
  renderNextSteps();
  loadMcp();
}

/* Advice, not decoration: at most three concrete next moves, derived only from
   what the panel can actually measure. Rows disappear as soon as they stop
   being true, so the block never turns into a permanent nag. */
function nextSteps() {
  const data = state.overview || {};
  const stats = data.stats || {};
  const license = data.license || {};
  const versions = data.versions || {};
  const env = (data.quality || {}).environment || {};
  const quota = license.quota || {};
  const steps = [];
  const firstRun = !(Number(stats.events) > 0);

  if (firstRun) {
    steps.push({
      title: "Wire your agents",
      body: "Hooks, rules and the MCP server are what turn savings on; nothing is wired yet.",
      cmd: "tokensafe install --all",
    });
    steps.push({
      title: "Run one agent session",
      body: "Send a normal task in your host. The first recorded turn fills this panel with measured data.",
      cmd: "tokensafe status",
    });
  }
  const update = versions.update || {};
  if (update.state === "available") {
    steps.push({
      title: `Update to ${update.latest_version || "the latest build"}`,
      body: "A newer engine is published; updating also re-syncs the agent configs.",
      cmd: update.update_command || "tokensafe update",
    });
  }
  const limit = Number(quota.monthly_limit) || 0;
  const saved = Number(quota.monthly_saved) || 0;
  if (limit && saved / limit >= 0.8) {
    steps.push({
      title: "Raise the monthly quota",
      body: `${Math.round((saved / limit) * 100)}% of this month's plan is used; optimizers pause at 100%.`,
      cmd: "tokensafe login",
    });
  }
  const tax = Number(env.total_static_tokens_per_turn) || 0;
  if (tax >= 6000) {
    steps.push({
      title: "Cut the context tax",
      body: `~${fmtInt(tax)} tokens are paid on every turn before your prompt. Disabling unused MCP servers and skills is free.`,
      cmd: "tokensafe doctor",
    });
  }
  // Only projects the panel has measured as not ready (blocked or needing
  // setup): an unknown stack or a simply unwired repo must not turn into advice.
  const notReady = state.projects.filter((project) => {
    const payload = state.doctor[project.id];
    const doc = payload && payload.doctor;
    if (!doc || doc.ready_for_agent) return false;
    return Object.values(doc.adapter_readiness || {}).some((item) => item.supported);
  });
  if (notReady.length) {
    steps.push({
      title: `Finish wiring ${notReady[0].name}`,
      body: "The project is registered but not ready for the agent yet — open it to see what is missing.",
      project: notReady[0],
    });
  } else if (!state.projects.length && !firstRun) {
    steps.push({
      title: "Add a project",
      body: "Projects unlock runtime actions: dev server, permissions and Review Gatekeeper.",
      cmd: "tokensafe panel --project <dir>",
    });
  }
  return steps.slice(0, 3);
}

function renderNextSteps() {
  const block = $("#next");
  const list = $("#next-list");
  if (!block || !list) return;
  const steps = nextSteps();
  const signature = steps.map((step) => step.title).join("|");
  if (!steps.length || state.nextHidden === signature) {
    block.hidden = true;
    list.innerHTML = "";
    state.nextRendered = "";
    return;
  }
  if (signature === state.nextRendered) return;  // same advice: keep the DOM (and focus)
  state.nextRendered = signature;
  state.nextSignature = signature;
  block.hidden = false;
  list.innerHTML = steps.map((step) => {
    const copy = step.cmd
      ? `<code class="next-cmd">${esc(step.cmd)}</code>`
      : `<code class="next-cmd dim">${esc(step.project ? shortPath(step.project.path) : "")}</code>`;
    const actions = [
      step.cmd ? `<button class="btn tiny" type="button" data-copy="${esc(step.cmd)}">Copy</button>` : "",
      step.project ? `<button class="btn tiny ghost" type="button" data-open-project="${esc(step.project.id)}">Open</button>` : "",
    ].join("");
    return `<li class="next-item">
      <div class="next-copy"><b>${esc(step.title)}</b><p>${esc(step.body)}</p>${copy}</div>
      <div class="next-actions">${actions}</div>
    </li>`;
  }).join("");
}

async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      // Non-secure contexts (and some embedded webviews) reject the async
      // clipboard API; the textarea fallback still works there.
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(area);
      if (!ok) throw new Error("copy rejected");
    }
    toast(`Copied: ${text}`, "ok");
  } catch {
    toast(`Copy failed — run it yourself: ${text}`, "bad");
  }
}

function initSectionNav() {
  const links = $$("#sectionnav [data-nav]");
  const sections = links.map((link) => document.getElementById(link.dataset.nav)).filter(Boolean);
  if (!sections.length) return;
  // Position-based, not IntersectionObserver: a midpoint band reported the
  // wrong section after an anchor jump landed exactly on a boundary.
  const update = () => {
    const line = window.scrollY + 140;
    let current = sections[0].id;
    sections.forEach((section) => {
      const top = section.getBoundingClientRect().top + window.scrollY;
      if (top <= line) current = section.id;
    });
    links.forEach((link) => {
      const on = link.dataset.nav === current;
      link.classList.toggle("active", on);
      if (on) link.setAttribute("aria-current", "true");
      else link.removeAttribute("aria-current");
    });
  };
  // Capture on document: the page scrolls on <body> (overflow-y), and a plain
  // window listener misses events there in some webviews.
  document.addEventListener("scroll", update, { passive: true, capture: true });
  document.body.addEventListener("scroll", update, { passive: true });
  window.addEventListener("resize", update);
  update();
}

function renderVersionChips(versions) {
  const chips = [];
  chips.push(`<span class="chip accent">v${esc(versions.tokensafe || "?")}</span>`);
  const oumvRelease = versions.oumv && versions.oumv.release;
  if (oumvRelease) chips.push(`<span class="chip">OUMV ${esc(oumvRelease)}</span>`);
  else if (versions.wire) chips.push(`<span class="chip">wire ${esc(versions.wire)}</span>`);
  const update = versions.update || {};
  if (update.state === "available") {
    chips.push(`<span class="chip accent">update ${esc(update.latest_version || "")}</span>`);
  }
  $("#version-chips").innerHTML = chips.join("");
}

function renderHero(stats) {
  const headline = stats.measured_30d != null ? stats.measured_30d : stats.measured || 0;
  animateNumber($("#hero-value"), headline, fmtTokens);
  $("#hero-usd").textContent = "≈ " + fmtUsd(stats.usd_30d != null ? stats.usd_30d : stats.usd_measured || 0);
  $("#hero-retained").textContent = fmtTokens(stats.measured || 0) + " in retained events";
  $("#hero-live").textContent = fmtTokens(stats.measured || 0);
  $("#hero-est").textContent = fmtTokens(stats.estimated || 0);
  $("#hero-legacy").textContent = fmtTokens(stats.legacy || 0);
  $("#hero-reduction").textContent = fmtPct(stats.reduction_pct);
  $("#hero-basis").textContent = "measured";
  renderSpark(stats.daily || []);
}

function renderSpark(daily) {
  const svg = $("#spark");
  const width = 640;
  const height = 132;
  const pad = 8;
  const values = daily.map((point) => Number(point.saved) || 0);
  const max = Math.max(1, ...values);
  const stepX = values.length > 1 ? (width - pad * 2) / (values.length - 1) : 0;
  const points = values.map((value, index) => ({
    x: pad + index * stepX,
    y: height - pad - (value / max) * (height - pad * 2),
  }));

  const line = smoothPath(points);
  const area = points.length
    ? `${line} L ${points[points.length - 1].x.toFixed(1)} ${height - pad} L ${points[0].x.toFixed(1)} ${height - pad} Z`
    : "";
  const last = points[points.length - 1] || { x: pad, y: height - pad };

  svg.innerHTML = `
    <defs>
      <linearGradient id="sparkGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#34d399" stop-opacity="0.26"></stop>
        <stop offset="100%" stop-color="#34d399" stop-opacity="0.01"></stop>
      </linearGradient>
    </defs>
    <line x1="${pad}" y1="${(height / 2).toFixed(1)}" x2="${width - pad}" y2="${(height / 2).toFixed(1)}" stroke="rgba(242, 248, 247, 0.12)" stroke-dasharray="3 4"></line>
    <path d="${area}" fill="url(#sparkGrad)"></path>
    <path d="${line}" fill="none" stroke="#34d399" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"></path>
    <circle cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="3.5" fill="#34d399" stroke="#071214" stroke-width="2"></circle>
  `;
  $("#spark-start").textContent = daily.length ? fmtDate(daily[0].date) : "—";
  $("#spark-end").textContent = "today";
}

function smoothPath(points, minY = 8, maxY = 124) {
  if (!points.length) return "";
  if (points.length < 3) return points.map((p, i) => `${i ? "L" : "M"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(" ");
  const clampY = (y) => Math.max(minY, Math.min(maxY, y));
  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  for (let i = 0; i < points.length - 1; i += 1) {
    const p0 = points[Math.max(0, i - 1)];
    const p1 = points[i];
    const p2 = points[i + 1];
    const p3 = points[Math.min(points.length - 1, i + 2)];
    const c1x = p1.x + (p2.x - p0.x) / 6;
    const c1y = clampY(p1.y + (p2.y - p0.y) / 6);
    const c2x = p2.x - (p3.x - p1.x) / 6;
    const c2y = clampY(p2.y - (p3.y - p1.y) / 6);
    d += ` C ${c1x.toFixed(1)} ${c1y.toFixed(1)}, ${c2x.toFixed(1)} ${c2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
  }
  return d;
}

function renderWeek(stats) {
  const week = stats.week || {};
  const daily = (stats.daily || []).slice(-7);
  const today = stats.today || {};
  const weekSaved = stats.week_saved != null ? stats.week_saved : week.saved_tokens || 0;
  $("#week-value").textContent = fmtTokens(weekSaved);
  $("#week-events").textContent = fmtTokens(Math.round(weekSaved / 7));
  $("#week-usd").textContent = fmtUsd(stats.week_usd != null ? stats.week_usd : week.usd_saved || 0);
  $("#week-today").textContent = fmtInt(today.steps || 0) + " steps";
  $("#week-range").textContent = daily.length
    ? `${fmtDate(daily[0].date)} – ${fmtDate(daily[daily.length - 1].date)}`
    : "";
  const max = Math.max(1, ...daily.map((point) => Number(point.saved) || 0));
  $("#week-bars").innerHTML = daily.map((point, index) => {
    const value = Number(point.saved) || 0;
    const height = Math.max(3, Math.round((value / max) * 100));
    const isToday = index === daily.length - 1;
    return `<div class="bar${isToday ? " today" : ""}" title="${esc(fmtTokens(value))} tokens · ${esc(fmtDate(point.date))}">
      <span class="bar-track"><i style="transform:scaleY(${(height / 100).toFixed(3)})"></i></span><span>${esc(dayLetter(point.date))}</span>
    </div>`;
  }).join("");
}

function renderTax(quality) {
  const env = quality.environment || {};
  const total = Number(env.total_static_tokens_per_turn) || 0;
  $("#tax-total").textContent = total ? "~" + fmtTokens(total) : "0";
  $("#tax-mcp").textContent = `${fmtInt(env.total_tools || 0)} tools · ${fmtTokens(env.mcp_tokens_per_turn || 0)}`;
  $("#tax-skills").textContent = `${fmtInt(env.total_skills || 0)} · ${fmtTokens(env.skills_tokens_per_turn || 0)}`;
  const rulesIssues = Number(env.rules_issues || 0);
  $("#tax-rules").textContent = rulesIssues ? `${rulesIssues} issues` : "ok";
  const grade = quality.grade || "?";
  const hasGrade = grade !== "?" && quality.score != null;
  const basis = $("#tax-basis");
  basis.textContent = hasGrade ? (quality.grade_basis || quality.measurement || "measured") : "static";
  basis.className = "tag" + (hasGrade && ["S", "A"].includes(grade) ? " ok" : hasGrade && grade === "F" ? " bad" : "");
  $("#tax-note").textContent = hasGrade
    ? `Environment grade ${grade} · ${fmtPct(quality.headroom_pct)} window headroom (${quality.label || ""})`
    : "Static tax is measured locally. Headroom and grade appear after the host reports a prompt size for a session.";
  renderTaxServers();
}

/* One row per (server, host): the host is part of the identity, because the
   disable action edits exactly that config file and nothing else. */
function renderTaxServers() {
  const list = $("#tax-servers");
  if (!list) return;
  const payload = state.mcp || {};
  const servers = payload.servers || [];
  if (!servers.length) {
    list.innerHTML = '<div><dt>No MCP servers configured</dt><dd>—</dd></div>';
    return;
  }
  const model = payload.model ? `priced for ${payload.model}` : "list prices";
  list.innerHTML = servers.slice(0, 10).map((server) => {
    const name = esc(server.name || "");
    const host = esc(server.host || "");
    const tokens = Number(server.tokens_per_turn) || 0;
    const source = server.source === "live" ? "live" : "est.";
    const state_ = server.disabled
      ? '<span class="dim">disabled</span>'
      : `~${fmtTokens(tokens)}/turn <span class="dim">${source}</span>`;
    const button = server.disabled || server.configurable === false
      ? ""
      : `<button class="btn quiet tiny" data-mcp-disable="${name}" data-host="${host}" title="${esc(model)}">Disable</button>`;
    return `<div><dt>${name} <span class="dim">${host}</span></dt><dd>${state_}</dd>${button}</div>`;
  }).join("");
}

function renderCost(cost) {
  const data = cost || {};
  $("#cost-usd").textContent = fmtUsd(data.usd_api_equiv);
  $("#cost-basis").textContent = data.pricing_snapshot ? `list ${data.pricing_snapshot}` : "list prices";
  $("#cost-fresh").textContent = fmtTokens(data.fresh || 0);
  $("#cost-cached").textContent = fmtTokens(data.cache_read || 0);
  $("#cost-output").textContent = fmtTokens(data.output || 0);
  const unpriced = Number(data.unpriced_tokens) || 0;
  $("#cost-note").textContent = unpriced
    ? `Spend (API-equivalent at list prices). ${fmtTokens(unpriced)} tokens have no list price and are excluded from dollars.`
    : `Spend (API-equivalent at list prices) · ${fmtPct(data.cache_hit_pct)} cache hit.`;
}

function openMcpDisable(name, host) {
  const payload = state.mcp || {};
  const server = (payload.servers || []).find(
    (row) => row.name === name && row.host === host,
  );
  state.mcpPending = { name, host };
  $("#mcp-title").textContent = `Disable ${name} on ${host}?`;
  if (server && Number(server.tokens_per_turn) > 0) {
    const hundred = Number(server.tokens_per_turn) * 100;
    $("#mcp-impact").textContent =
      `Saves ~${fmtTokens(server.tokens_per_turn)} tokens every turn (~${fmtTokens(hundred)} per 100 turns), ` +
      `about ${fmtUsd(server.usd_per_100_turns_cached)} cached / ${fmtUsd(server.usd_per_100_turns_cold)} cold at list prices.`;
    $("#mcp-path").textContent = `${server.config_path || ""} · ${server.tools || 0} tools`;
  } else {
    $("#mcp-impact").textContent = "This server is not currently charged any schema tokens; disabling it changes the config only.";
    $("#mcp-path").textContent = (server && server.config_path) || "";
  }
  showOverlay("#mcp-layer");
}

async function confirmMcpDisable() {
  const pending = state.mcpPending;
  if (!pending) return;
  const button = $("#mcp-disable-confirm");
  button.disabled = true;
  try {
    const result = await api("/api/mcp/disable", {
      method: "POST",
      body: { name: pending.name, host: pending.host },
    });
    hideOverlay("#mcp-layer");
    const backup = result.backup_path ? ` Backup: ${shortPath(result.backup_path)}` : "";
    toast(result.ok
      ? `${pending.name} disabled on ${pending.host}.${backup}`
      : `Nothing changed for ${pending.name}.`, result.ok ? "ok" : "bad");
    await Promise.all([loadMcp(), refreshAll()]);
  } catch (err) {
    toast(err.message, "bad");
  } finally {
    button.disabled = false;
  }
}

async function loadMcp() {
  if (state.mcpLoading) return;
  state.mcpLoading = true;
  try {
    state.mcp = await api("/api/mcp");
    renderTaxServers();
  } catch {
    // The tax card still renders from the audit; the per-server table is bonus.
  } finally {
    state.mcpLoading = false;
  }
}

function renderOumvAdoption(adoption) {
  const data = adoption || {};
  const share = $("#oumv-share");
  if (!share) return;
  const pct = (value) => (value == null ? "—" : `${(value * 100).toFixed(1)}%`);
  share.textContent = pct(data.oumv_call_share);
  // The share divides by calls made where an adapter exists, so the counts
  // beside it must use the same denominator or the card reads as a mismatch.
  const inScope = `${fmtInt(data.oumv_calls_in_oumv_scope)} / ${fmtInt(data.tool_calls_in_oumv_scope)}`;
  $("#oumv-tag").textContent = data.tool_calls ? inScope : "no data";
  $("#oumv-calls").textContent = data.tool_calls ? inScope : "—";
  $("#oumv-follow").textContent = data.supported_edit_sessions ? pct(data.oumv_followthrough) : "—";
  $("#oumv-backed").textContent = data.supported_edits ? `${fmtInt(data.oumv_backed_edits)} / ${fmtInt(data.supported_edits)}` : "—";
  $("#oumv-note").textContent = data.tool_calls_no_adapter
    ? `${fmtInt(data.tool_calls_no_adapter)} calls in workspaces without an OUMV adapter (excluded)`
    : (data.note || "Edits with static graph impact.");
}

function renderCommandAccuracy(acc) {
  const data = acc || {};
  const score = $("#acc-score");
  if (!score) return;
  score.textContent = data.accuracy == null ? "—" : `${(data.accuracy * 100).toFixed(1)}%`;
  $("#acc-tag").textContent = data.tool_calls ? `${fmtInt(data.tool_calls)} calls` : "no data";
  $("#acc-repairs").textContent = fmtInt(data.repairs || 0);
  $("#acc-input-err").textContent = fmtInt(data.input_errors || 0);
  $("#acc-dedupes").textContent = fmtInt(data.read_dedupes || 0);
}

function renderTeam() {
  const team = state.team;
  const stateEl = $("#team-state");
  const hitEl = $("#team-hit");
  const rowsEl = $("#team-rows");
  const noteEl = $("#team-note");
  if (!stateEl || !rowsEl) return;

  if (!team || !team.available) {
    stateEl.textContent = "local only";
    stateEl.className = "tag";
    hitEl.textContent = "—";
    const reason = team && team.reason ? team.reason : "no team data";
    const local = (team && team.local) || [];
    rowsEl.innerHTML = local.length
      ? local.slice(0, 5).map((row) => `
          <div><span>${esc(row.cache_type)} · this machine</span><b>${fmtPct((Number(row.hit_rate) || 0) * 100)} · ${Math.round(Number(row.avg_latency_ms) || 0)} ms · ${fmtBytes(row.bytes)}</b></div>
        `).join("")
      : `<div><span>${esc(reason)}</span><b>—</b></div>`;
    noteEl.textContent = "Server breakdown needs a team license; local counters stay on this machine.";
    return;
  }

  stateEl.textContent = "live";
  stateEl.className = "tag accent";
  const traffic = Array.isArray(team.traffic) ? team.traffic : [];
  const byType = Array.isArray(team.by_type) ? team.by_type : [];
  const totalHits = traffic.reduce((sum, row) => sum + (Number(row.hits) || 0), 0);
  const totalMisses = traffic.reduce((sum, row) => sum + (Number(row.misses) || 0), 0);
  const lookups = totalHits + totalMisses;
  hitEl.textContent = lookups ? fmtPct((totalHits / lookups) * 100) : "—";

  const entriesByType = new Map(byType.map((row) => [row.cache_type, row]));
  const types = new Set([...traffic.map((row) => row.cache_type), ...byType.map((row) => row.cache_type)]);
  const rows = [...types].map((cacheType) => {
    const seen = traffic.find((row) => row.cache_type === cacheType) || {};
    const stored = entriesByType.get(cacheType) || {};
    return {
      cacheType,
      gets: Number(seen.gets) || 0,
      hitRate: Number(seen.hit_rate) || 0,
      avgMs: Number(seen.avg_latency_ms) || 0,
      bytes: Number(seen.bytes) || 0,
      entries: Number(stored.entries) || 0,
      storedBytes: Number(stored.bytes) || 0,
    };
  }).sort((a, b) => (b.bytes || b.storedBytes || 0) - (a.bytes || a.storedBytes || 0));

  if (!rows.length) {
    rowsEl.innerHTML = `<div><span>No team cache entries yet</span><b>—</b></div>`;
  } else {
    rowsEl.innerHTML = rows.slice(0, 5).map((row) => `
        <div><span>${esc(row.cacheType)} · ${fmtInt(row.entries)} entr${row.entries === 1 ? "y" : "ies"}</span><b>${fmtPct(row.hitRate * 100)} · ${Math.round(row.avgMs)} ms · ${fmtBytes(row.bytes || row.storedBytes)}</b></div>
      `).join("");
  }
  const storedTotal = byType.reduce((sum, row) => sum + (Number(row.bytes) || 0), 0);
  const cloud = team.cloud || {};
  const cloudPrefix = cloud.supported && cloud.configured
    ? `Team Cloud ${cloud.enabled ? (cloud.opt_out ? "device opted out" : "on") : "off by owner"} · `
    : "";
  noteEl.textContent = `${cloudPrefix}${fmtInt(byType.length)} types · ${fmtBytes(storedTotal)} stored · ${team.traffic_window_days || 7}-day client traffic · ${fmtInt(byType.reduce((sum, row) => sum + (Number(row.entries) || 0), 0))} entries`;
}

function renderSteps(stats) {
  const today = stats.today || {};
  animateNumber($("#today-steps"), today.steps || 0, (n) => fmtInt(Math.round(n)));
  $("#today-saved").textContent = fmtTokens(today.saved || 0);
  $("#sessions").textContent = fmtInt(stats.sessions || 0);
  $("#all-events").textContent = fmtInt(stats.events || 0);
  $("#steps-note").textContent = today.steps
    ? `${fmtTokens(today.saved || 0)} measured tokens saved today.`
    : "Measured, positive-savings events since midnight.";
}

function renderLicense(license, health) {
  const tier = license.tier || "guest";
  const tag = $("#tier-tag");
  tag.textContent = tier;
  tag.className = "tag" + (["solo", "team", "enterprise"].includes(tier) ? " ok" : "");
  $("#oumv-profile").textContent = license.oumv_profile || "read-only";
  const quota = license.quota || {};
  const limit = quota.monthly_limit;
  const saved = Number(quota.monthly_saved) || 0;
  const meter = $("#quota-meter");
  if (limit) {
    meter.hidden = false;
    const pct = Math.max(0, Math.min(100, (saved / limit) * 100));
    const fill = $("#quota-fill");
    fill.style.transform = "scaleX(" + (pct / 100).toFixed(4) + ")";
    fill.className = "meter-fill" + (pct >= 100 ? " bad" : pct >= 70 ? " warn" : "");
    $("#quota-note").textContent = `${fmtTokens(saved)} / ${fmtTokens(limit)} tokens this month`;
  } else {
    meter.hidden = true;
    $("#quota-note").textContent = "Unlimited local optimization on this tier.";
  }
  const sync = health.sync || {};
  $("#sync-state").textContent = sync.last_synced_at ? timeAgo(sync.last_synced_at) : "not synced";
  $("#sync-pending").textContent = fmtInt(sync.pending_events || 0);
}

function renderVersions(versions, health) {
  const rows = [];
  const add = (label, value, accent = false) => {
    if (!value) return;
    rows.push(`<div><dt>${esc(label)}</dt><dd${accent ? ' class="accent"' : ""}>${accent ? "<em>" + esc(value) + "</em>" : esc(value)}</dd></div>`);
  };
  add("TokenSafe", versions.tokensafe);
  if (versions.oumv && versions.oumv.release) add("OUMV release", versions.oumv.release);
  add("OUMV wire", versions.wire);
  if (versions.client_protocol) add("Client protocol", versions.client_protocol);
  const pins = versions.pins || {};
  const pinText = [pins.node && `node ${pins.node}`, pins.go && `go ${pins.go}`, pins.dotnet && `dotnet ${pins.dotnet}`]
    .filter(Boolean).join(" · ");
  if (pinText) add("Adapter pins", pinText);
  $("#version-rows").innerHTML = rows.join("");

  const update = versions.update || {};
  const note = $("#update-note");
  if (update.state === "available") {
    note.innerHTML = `${esc(update.message || "A newer version is available.")} <kbd>${esc(update.update_command || "tokensafe update")}</kbd>`;
  } else if (update.state === "current") {
    const source = update.source ? ` · ${esc(update.source)}` : "";
    note.textContent = `Up to date · checked ${timeAgo(update.checked_at)}${source}`;
  } else if (update.state === "offline" || update.state === "error") {
    note.textContent = "Update check failed (offline?) — press Check to retry.";
  } else {
    note.textContent = "No update cache yet — press Check.";
  }
}

/* ------------------------------------------------------------------ projects */

function projectById(id) {
  return state.projects.find((project) => project.id === id);
}

function ensureDoctor(projectId) {
  if (state.doctor[projectId] || state.doctorPending.has(projectId)) return;
  state.doctorPending.add(projectId);
  api(`/api/projects/${projectId}/oumv`)
    .then((payload) => {
      state.doctor[projectId] = payload;
      renderProjects();
      if (state.drawerId === projectId) renderDrawer(payload);
    })
    .catch(() => {
      setTimeout(() => ensureDoctor(projectId), 8000);
    })
    .finally(() => state.doctorPending.delete(projectId));
}

function adapterMeta(project) {
  const doctor = state.doctor[project.id];
  if (!doctor || !doctor.doctor) return project.pending ? "detecting…" : "";
  const items = Object.values(doctor.doctor.adapter_readiness || {});
  if (!items.length) return "no supported adapter";
  const ready = items.filter((item) => item.ready).length;
  const unsupported = items.filter((item) => !item.supported).length;
  const parts = [`${ready}/${items.length} adapters ready`];
  const autoLive = items.some((item) => item.auto_live && !item.live && !item.installed);
  if (autoLive) parts.push("auto-live");
  if (unsupported) parts.push(`${unsupported} unsupported`);
  const denials = Object.keys(doctor.doctor.policy_denials || {});
  if (denials.length) parts.push("deny " + denials.join(", "));
  const manifests = (project.inject && project.inject.manifests) || 0;
  if (manifests) parts.push(`${manifests} manifests`);
  return parts.join(" · ");
}

function projectStatus(project) {
  const doctor = state.doctor[project.id];
  if (doctor && doctor.doctor) {
    const doc = doctor.doctor;
    if (doc.ready_for_agent) return { level: "ok", label: "ready" };
    const items = Object.values(doc.adapter_readiness || {});
    if (!items.length) return { level: "", label: "no stack" };
    if (!items.some((item) => item.supported)) return { level: "", label: "unsupported" };
    const oumvDisabled = Boolean(doc.config && doc.config.oumv && doc.config.oumv.enabled === false);
    const observeDenied = Boolean(doc.policy_denials && doc.policy_denials.observe)
      || Boolean(doc.permissions && doc.permissions.observe === false);
    if (oumvDisabled || observeDenied) return { level: "warn", label: "blocked" };
    if (items.some((item) => item.stale)) return { level: "warn", label: "stale" };
    return { level: "warn", label: "needs setup" };
  }
  if (project.inject && project.inject.wired) return { level: "ok", label: "wired" };
  if (project.config_present) return { level: "warn", label: "config only" };
  return { level: "", label: "not wired" };
}

function renderProjects() {
  const hash = JSON.stringify(state.projects.map((p) => {
    const doctor = state.doctor[p.id];
    return [
      p.id,
      p.inject && p.inject.wired,
      p.dev && p.dev.running,
      p.permissions,
      p.review,
      p.pending,
      p.stack,
      doctor && doctor.doctor ? [doctor.doctor.ready_for_agent, doctor.doctor.runtimes, doctor.doctor.blocking, doctor.doctor.policy_denials] : null,
    ];
  }).concat([Array.from(state.pending).sort()]));
  if (hash === state.projectsHash && $("#project-grid").children.length === state.projects.length) {
    updateProjectLiveBits();
    return;
  }
  state.projectsHash = hash;
  const grid = $("#project-grid");
  $("#project-count").textContent = String(state.projects.length);
  $("#projects-empty").hidden = state.projects.length > 0;
  if (!state.projects.length) {
    grid.innerHTML = "";
    return;
  }
  grid.innerHTML = state.projects.map((project) => projectCard(project)).join("");
  state.projects.forEach((project, index) => {
    setTimeout(() => ensureDoctor(project.id), Math.min(index, 9) * 150);
  });
}

function updateProjectLiveBits() {
  state.projects.forEach((project) => {
    const card = $(`[data-project-card="${project.id}"]`);
    if (!card) return;
    const doctor = state.doctor[project.id];
    const runtimes = $("[data-runtimes]", card);
    if (runtimes && doctor) runtimes.innerHTML = runtimePills(project, doctor);
    const dev = project.dev || {};
    const devBtn = $('[data-action="dev"]', card);
    if (devBtn) {
      devBtn.textContent = dev.running ? "Stop dev" : "Start dev";
      devBtn.dataset.running = dev.running ? "1" : "";
    }
  });
}

function runtimePills(project, doctor) {
  const pills = [];
  const runtimes = (doctor && doctor.doctor && doctor.doctor.runtimes) || {};
  Object.entries(runtimes).forEach(([kind, runtime]) => {
    if (!runtime || runtime.state === "absent") return;
    const live = runtime.state === "live";
    const where = String(runtime.url || "").replace(/^https?:\/\//, "");
    pills.push(`<span class="rt ${live ? "live" : "stale"}"><i></i>${esc(kind)} ${live ? "live" : "stale"}${where ? " · " + esc(where) : ""}</span>`);
  });
  const dev = project.dev || {};
  if (dev.running) {
    const label = dev.url ? dev.url.replace(/^https?:\/\//, "") : "dev server";
    pills.push(`<span class="rt live"><i></i>${esc(label)}</span>`);
  }
  return pills.join("");
}

function stackChips(project) {
  if (project.pending) return `<span class="chip">detecting…</span>`;
  const stack = project.stack || {};
  const chips = [];
  ["frontend", "backend"].forEach((slot) => {
    const entry = stack[slot];
    if (!entry) return;
    const framework = entry.framework || entry.provider || slot;
    const provider = entry.provider && entry.provider !== framework ? ` · ${entry.provider}` : "";
    chips.push(`<span class="chip">${esc(framework)}${esc(provider)}</span>`);
  });
  if (!chips.length) chips.push(`<span class="chip">no OUMV stack</span>`);
  return chips.join("");
}

function toggleHtml(project, permission) {
  const info = (project.permissions || {})[permission] || {};
  const pending = state.pending.has(`${project.id}:${permission}`);
  const enabled = Boolean(info.enabled);
  const advisory = permission === "observe";
  return `<div class="toggle">
    <button class="switch" role="switch" aria-checked="${enabled}" aria-label="${permission}"
      data-action="perm" data-perm="${permission}" ${pending ? "disabled" : ""}></button>
    <span class="toggle-label"><b>${advisory ? "Observe" : "Mutate"}</b><span>${advisory ? "advisory" : "enforced"}</span></span>
  </div>`;
}

function projectCard(project) {
  const status = projectStatus(project);
  const dev = project.dev || {};
  const wired = project.inject && project.inject.wired;
  const manual = project.manual;
  const meta = adapterMeta(project);
  return `<div class="project-bezel">
    <article class="project" data-project-card="${esc(project.id)}">
      <div class="project-head">
        <div class="project-name">
          <h3><span class="dot ${status.level}"></span>${esc(project.name)}</h3>
          <p class="project-path" title="${esc(project.path)}">${esc(shortPath(project.path))}</p>
        </div>
        <span class="tag ${status.level === "ok" ? "ok" : status.level === "warn" ? "warn" : ""}">${esc(status.label)}</span>
      </div>
      <div class="stack">${stackChips(project)}</div>
      <div class="runtimes" data-runtimes>${runtimePills(project, state.doctor[project.id])}</div>
      ${meta ? `<p class="project-meta" data-meta>${esc(meta)}</p>` : ""}
      ${(project.review && project.review.allowed && project.review.runs)
        ? `<p class="project-meta" data-review-roi>Tier 0 ${project.review.tier0_pct}% · est. saved ${project.review.saved_hours}h · ${project.review.auto_merge_tier0 ? "auto-merge on" : "auto-merge off"}${project.review.stats && project.review.stats.tier_0_merged ? ` · precision ${(project.review.stats.tier_0_precision * 100).toFixed(1)}% (N=${project.review.stats.tier_0_merged})` : ""}</p>`
        : ""}
      <div class="toggles">
        ${toggleHtml(project, "observe")}
        ${toggleHtml(project, "mutate")}
      </div>
      <div class="project-actions">
        <button class="btn tiny" data-action="details">Details</button>
        <button class="btn tiny quiet" data-action="review">Review</button>
        ${(project.review && project.review.allowed)
          ? `<button class="btn tiny quiet" data-action="review-mode" title="Toggle Review Gatekeeper dry_run/enforce">${project.review.mode === "enforce" ? "Gate: Enforce" : "Gate: Dry-Run"}</button>
             <button class="btn tiny quiet" data-action="review-stage" title="Cycle rollout stage: report → approval → full">Stage: ${esc((project.review.stage || "report").replace(/^./, (c) => c.toUpperCase()))}</button>
             <button class="btn tiny quiet ${project.review.freeze ? "danger" : ""}" data-action="review-freeze" title="Freeze auto-merge (checks keep running)">${project.review.freeze ? "Frozen" : "Freeze"}</button>
             <button class="btn tiny quiet" data-action="review-auto-merge" title="Toggle Tier 0 auto-merge (only applies in the full stage)">Auto-merge: ${project.review.auto_merge_tier0 ? "On" : "Off"}</button>`
          : ""}
        <button class="btn tiny quiet" data-action="doctor">Doctor</button>
        ${wired
          ? `<button class="btn tiny quiet" data-action="revert">Revert</button>`
          : `<button class="btn tiny quiet" data-action="inject">Inject</button>`}
        ${(project.dev_available || dev.running)
          ? `<button class="btn tiny quiet" data-action="dev" data-running="${dev.running ? "1" : ""}">${dev.running ? "Stop dev" : "Start dev"}</button>`
          : ""}
        ${manual ? `<button class="btn tiny quiet" data-action="remove" title="Remove from panel list">Remove</button>` : ""}
      </div>
    </article>
  </div>`;
}

/* -------------------------------------------------------------------- drawer */

function openDrawer(project) {
  state.drawerId = project.id;
  state.drawerData = state.doctor[project.id] || null;
  $("#drawer-title").textContent = project.name;
  $("#drawer-path").textContent = project.path;
  $("#drawer-eyebrow").textContent = project.source === "cwd" ? "current project" : project.manual ? "added project" : "discovered project";
  $("#drawer-body").innerHTML = `<p class="note dim">Reading OUMV state — adapters, runtimes and permissions…</p>`;
  showOverlay("#drawer-layer");
  loadDoctor(project.id);
}

function showOverlay(selector) {
  const layer = $(selector);
  layer.hidden = false;
  requestAnimationFrame(() => layer.classList.add("open"));
}

function hideOverlay(selector) {
  const layer = $(selector);
  layer.classList.remove("open");
  setTimeout(() => { if (!layer.classList.contains("open")) layer.hidden = true; }, 380);
}

async function loadDoctor(projectId, force = false) {
  try {
    const query = force ? "?force=1" : "";
    const payload = await api(`/api/projects/${projectId}/oumv${query}`);
    state.doctor[projectId] = payload;
    if (state.drawerId === projectId) renderDrawer(payload);
    renderProjects();
  } catch (err) {
    if (state.drawerId === projectId) {
      $("#drawer-body").innerHTML = `<p class="note">Could not read OUMV state: ${esc(err.message)}</p>`;
    }
  }
}

function renderRepoBind(platforms) {
  const data = platforms || {};
  const remote = data.remote || {};
  const gh = data.github || {};
  const gl = data.gitlab || {};
  const ghRow = `<div class="repo-row">
    <div class="repo-head"><span class="repo-kind">GitHub</span><span class="tag ${gh.repo ? "ok" : ""}">${gh.repo ? "connected" : "not connected"}</span></div>
    <div class="repo-name">${esc(gh.repo || "no repository bound")}</div>
    <div class="repo-hint">${esc(gh.repo
      ? (gh.token_present ? `token from ${gh.token_env}` : `no ${gh.token_env} in this environment — public repos only until it is set`)
      : "PR checks, sticky brief and Tier-0 merge gating")}</div>
    <div class="drawer-actions">
      <button class="btn tiny quiet" type="button" data-repo-action="connect" data-platform="github">${gh.repo ? "Change" : "Connect"}</button>
      ${gh.repo ? `<button class="btn tiny quiet" type="button" data-repo-action="test" data-platform="github">Test</button>
        <button class="btn tiny quiet" type="button" data-repo-action="clear" data-platform="github">Clear</button>` : ""}
    </div>
  </div>`;
  const glBound = Boolean(gl.project || gl.project_id);
  const glRow = `<div class="repo-row">
    <div class="repo-head"><span class="repo-kind">GitLab</span><span class="tag ${glBound ? "ok" : ""}">${glBound ? "connected" : "not connected"}</span></div>
    <div class="repo-name">${esc(gl.project || (gl.project_id ? `id ${gl.project_id}` : "no project bound"))}</div>
    <div class="repo-hint">${esc(glBound
      ? `${gl.base_url} · ${gl.token_present ? `token from ${gl.token_env}` : `no ${gl.token_env} in this environment — public projects only`}`
      : "commit statuses, MR notes and reviewer routing")}</div>
    <div class="drawer-actions">
      <button class="btn tiny quiet" type="button" data-repo-action="connect" data-platform="gitlab">${glBound ? "Change" : "Connect"}</button>
      ${glBound ? `<button class="btn tiny quiet" type="button" data-repo-action="test" data-platform="gitlab">Test</button>
        <button class="btn tiny quiet" type="button" data-repo-action="clear" data-platform="gitlab">Clear</button>` : ""}
    </div>
  </div>`;
  const hint = remote.project
    ? `<div class="repo-detected"><span>Detected <b>${esc(remote.host || "")}</b> · ${esc(remote.project)}</span><button class="btn tiny" type="button" data-repo-action="use-remote">Use</button></div>`
    : `<div class="repo-detected"><span>No git <span class="mono">origin</span> remote — bind manually.</span></div>`;
  return `<div class="repo-bind">
    <h4>Repositories</h4>
    ${hint}
    ${ghRow}
    ${glRow}
    <p class="note dim">GitHub App installations still need <span class="mono">tokensafe review link --installation-id N</span> to receive webhooks from TokenSafe Cloud. GitLab publishing reads the base URL and token variable from this binding; tokens themselves stay in the environment.</p>
  </div>`;
}

function openPlatformModal(project, platforms, platform) {
  const data = platforms || {};
  const remote = data.remote || {};
  const gh = data.github || {};
  const gl = data.gitlab || {};
  state.platformForm = { projectId: project.id, platform: platform || "github" };
  $("#pf-gh-repo").value = gh.repo || (remote.platform === "github" ? remote.project : "") || "";
  $("#pf-gh-install").value = gh.installation_id || "";
  $("#pf-gh-env").value = gh.token_env && gh.token_env !== "GITHUB_TOKEN" ? gh.token_env : "";
  $("#pf-gl-base").value = gl.base_url || "https://gitlab.com";
  $("#pf-gl-project").value = gl.project || (remote.platform === "gitlab" ? remote.project : "") || "";
  $("#pf-gl-id").value = gl.project_id || "";
  $("#pf-gl-env").value = gl.token_env && gl.token_env !== "GITLAB_TOKEN" ? gl.token_env : "";
  setPlatformTab(state.platformForm.platform);
  showOverlay("#platform-layer");
}

function setPlatformTab(platform) {
  state.platformForm.platform = platform;
  $$(".platform-tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.platform === platform));
  $("#pf-fields-github").hidden = platform !== "github";
  $("#pf-fields-gitlab").hidden = platform !== "gitlab";
}

async function submitPlatform() {
  const form = state.platformForm;
  if (!form.projectId) return;
  const values = form.platform === "github"
    ? {
      repo: $("#pf-gh-repo").value.trim(),
      installation_id: $("#pf-gh-install").value.trim(),
      token_env: $("#pf-gh-env").value.trim(),
    }
    : {
      base_url: $("#pf-gl-base").value.trim(),
      project: $("#pf-gl-project").value.trim(),
      project_id: $("#pf-gl-id").value.trim(),
      token_env: $("#pf-gl-env").value.trim(),
    };
  hideOverlay("#platform-layer");
  await runAction(form.projectId, "review_platform_set", { platform: form.platform, ...values });
}

async function handleRepoAction(action, platform) {
  const projectId = state.drawerId;
  if (!projectId) return;
  const payload = state.doctor[projectId] || {};
  const platforms = (payload.review && payload.review.platforms) || {};
  const project = projectById(projectId) || payload.project;
  if (action === "connect") { openPlatformModal(project, platforms, platform); return; }
  if (action === "use-remote") { openPlatformModal(project, platforms, (platforms.remote && platforms.remote.platform) || "github"); return; }
  if (action === "clear") { await runAction(projectId, "review_platform_clear", { platform }); return; }
  if (action === "test") { await runAction(projectId, "review_platform_test", { platform }); }
}

function renderDrawer(payload) {
  if (!payload) return;
  const doctor = payload.doctor || {};
  const plan = payload.plan || {};
  const gateway = payload.gateway || {};
  const policy = payload.policy || {};
  const review = payload.review || {};
  const project = payload.project || {};
  $("#drawer-title").textContent = project.name || "Project";
  $("#drawer-path").textContent = project.path || "";

  const readiness = doctor.adapter_readiness || {};
  const adapterRows = Object.entries(readiness).map(([slot, item]) => {
    const chips = [];
    if (item.installed) chips.push(`<span class="tag ok">installed</span>`);
    if (item.live) chips.push(`<span class="tag ok">live</span>`);
    if (item.auto_live && !item.live) chips.push(`<span class="tag ok">auto-live</span>`);
    if (item.stale) chips.push(`<span class="tag warn">stale</span>`);
    if (!item.supported) chips.push(`<span class="tag">unsupported</span>`);
    return `<div class="adapter-row">
      <div class="adapter-top">
        <b>${esc(slot)} · ${esc(item.provider || "?")}/${esc(item.framework || "?")}</b>
        <span>${chips.join(" ")}</span>
      </div>
      <div class="adapter-evidence">${esc(item.evidence || "")}</div>
    </div>`;
  }).join("") || `<div class="adapter-row"><div class="adapter-evidence">No supported adapter detected in this project.</div></div>`;

  const blocking = (doctor.blocking || []).map((line) => `<li class="warn">${esc(line)}</li>`).join("");
  const planRows = (plan.actions || []).map((action) => `<li>
      <b>${esc(action.kind || "action")}</b>${action.app && action.app !== "." ? " · " + esc(action.app) : ""}
      <span class="dim"> — ${esc(action.status || (action.writes_repo ? "writes repo" : "zero repo footprint"))}</span>
      ${action.run ? `<div class="adapter-evidence">${esc(action.run)}</div>` : ""}
      ${action.reason ? `<div class="adapter-evidence">${esc(action.reason)}</div>` : ""}
    </li>`).join("");

  const runtimes = doctor.runtimes || {};
  const runtimeRows = Object.entries(runtimes).map(([kind, runtime]) => `<div>
      <dt>${esc(kind)}</dt>
      <dd>${runtime.state === "live" ? "live · " + esc(runtime.url || "") : esc(runtime.state || "absent") + (runtime.reason ? " · " + esc(runtime.reason) : "")}</dd>
    </div>`).join("") || `<div><dt>runtime</dt><dd>offline</dd></div>`;

  const dev = payload.dev || {};
  $("#drawer-body").innerHTML = `
    <section class="drawer-section">
      <h4>Readiness</h4>
      <div class="kv">
        <div><dt>Ready for agent</dt><dd>${doctor.ready_for_agent ? "yes" : "no"}</dd></div>
        <div><dt>Config</dt><dd>${doctor.config_present ? esc(".tokensafe/oumv.json") : "not present (zero-footprint)"}</dd></div>
        <div><dt>Gateway mode</dt><dd>${esc(gateway.mode || "static")}</dd></div>
        <div><dt>Profiles</dt><dd>${esc((plan.profiles || []).join(", ") || "none")}</dd></div>
      </div>
      ${blocking ? `<ul class="list-flat" style="margin-top:10px">${blocking}</ul>` : ""}
    </section>

    <section class="drawer-section">
      <h4>Adapters</h4>
      <div class="kv">${adapterRows}</div>
    </section>

    <section class="drawer-section">
      <h4>Wiring</h4>
      <div class="kv">
        <div><dt>State</dt><dd>${payload.inject && payload.inject.wired ? "wired" : "not wired"}</dd></div>
        <div><dt>Manifests</dt><dd>${fmtInt((payload.inject && payload.inject.manifests) || 0)}</dd></div>
        <div><dt>Python autoload</dt><dd>${plan.python_autoload_present ? "installed" : "not installed"}</dd></div>
        <div><dt>Revertable</dt><dd>${plan.revertable ? "yes" : "no"}</dd></div>
      </div>
      ${planRows ? `<ul class="list-flat" style="margin-top:10px">${planRows}</ul>` : ""}
      <div class="drawer-actions" style="margin-top:12px">
        <button class="btn tiny primary" data-drawer-action="inject_apply">Apply wiring</button>
        <button class="btn tiny" data-drawer-action="inject_revert">Revert wiring</button>
        <button class="btn tiny quiet" data-drawer-action="dev_prune">Prune stale runtimes</button>
      </div>
    </section>

    <section class="drawer-section">
      <h4>Permissions</h4>
      <div class="toggles" style="border-top:0;padding-top:0">
        ${toggleHtml({ id: project.id, permissions: payload.permissions, path: project.path }, "observe")}
        ${toggleHtml({ id: project.id, permissions: payload.permissions, path: project.path }, "mutate")}
      </div>
      <div class="kv" style="margin-top:12px">
        <div><dt>Repo config</dt><dd>${esc(policy.repo && policy.repo.present ? "present" : "absent")}</dd></div>
        <div><dt>Authoritative policy</dt><dd>${esc(policy.authoritative && policy.authoritative.present ? "present" : "absent")}</dd></div>
        <div><dt>Denials</dt><dd>${esc(Object.keys(doctor.policy_denials || {}).join(", ") || "none")}</dd></div>
        <div><dt>Policy path</dt><dd>${esc(shortPath((policy.authoritative && policy.authoritative.path) || ""))}</dd></div>
      </div>
      <p class="note dim">“Off” is written to the out-of-repo policy, which fails closed and leaves the project untouched. Mutate is enforced by the gateway; observe is advisory (doctor readiness).</p>
    </section>

    <section class="drawer-section">
      <h4>Review Gatekeeper</h4>
      ${review.allowed
        ? `<div class="kv">
        <div><dt>Stage</dt><dd>${esc(review.stage || "report")}</dd></div>
        <div><dt>Auto-merge</dt><dd>${review.freeze ? "frozen" : (review.auto_merge_tier0 ? "enabled" : "off")}${review.freeze_reason ? ` — ${esc(review.freeze_reason)}` : ""}</dd></div>
        <div><dt>Tier 0 precision</dt><dd>${review.stats && review.stats.tier_0_merged ? `${(review.stats.tier_0_precision * 100).toFixed(1)}% (N=${review.stats.tier_0_merged})` : "no merged data yet"}</dd></div>
        <div><dt>False escalation</dt><dd>${review.stats && review.stats.tier_1_2_merged ? `${(review.stats.false_escalation_rate * 100).toFixed(1)}% of ${review.stats.tier_1_2_merged}` : "no data"}</dd></div>
        <div><dt>ROI basis</dt><dd>${esc((review.stats && review.stats.roi && review.stats.roi.basis) || "estimated")} · ${esc(String((review.stats && review.stats.roi && review.stats.roi.minutes_saved_per_pr) || 0))} min/PR</dd></div>
        <div><dt>Audit chain</dt><dd>${review.chain_ok ? "ok" : "BROKEN"} ${esc(review.chain_head || "")}</dd></div>
        <div><dt>Waivers</dt><dd>${Number(review.waivers || 0)}</dd></div>
      </div>
      <div class="drawer-actions" style="margin-top:12px">
        <button class="btn tiny quiet" data-drawer-action="review_stage_cycle">Cycle stage</button>
        <button class="btn tiny ${review.freeze ? "danger" : "quiet"}" data-drawer-action="review_freeze_toggle">${review.freeze ? "Unfreeze" : "Freeze"}</button>
      </div>
      ${renderRepoBind(review.platforms)}`
        : `<p class="note dim">Review Gatekeeper requires a Team or Enterprise license.</p>`}
    </section>

    <section class="drawer-section">
      <h4>Runtime</h4>
      <div class="kv">${runtimeRows}</div>
      <div class="drawer-actions" style="margin-top:12px">
        <button class="btn tiny ${dev.running ? "danger" : "primary"}" data-drawer-action="${dev.running ? "dev_stop" : "dev_start"}" ${payload.dev_available === false && !dev.running ? "disabled" : ""}>${dev.running ? "Stop dev server" : "Start dev server"}</button>
        <button class="btn tiny quiet" data-drawer-action="reload">Refresh</button>
      </div>
      <pre class="log-box" id="drawer-log">${esc(dev.running ? "Loading log…" : "No dev server running.")}</pre>
    </section>
  `;
  if (dev.running) loadDevLog(project.id);
}

async function loadDevLog(projectId) {
  try {
    const payload = await api(`/api/projects/${projectId}/dev/log`);
    const box = $("#drawer-log");
    if (box) box.textContent = payload.log || "(empty log)";
  } catch {
    /* the drawer may have been closed */
  }
}

/* ---------------------------------------------------------------- actions */

async function runAction(projectId, action, params = {}) {
  const project = projectById(projectId);
  if (!project) return;
  try {
    const payload = await api(`/api/projects/${projectId}/actions`, {
      method: "POST",
      body: { action, params },
    });
    const message = resultMessage(action, payload.result);
    const failed = action === "review_platform_test" && payload.result && payload.result.ok === false;
    toast(message, failed ? "bad" : "ok");
    state.doctor[projectId] = null;
    await refreshAll();
    if (state.drawerId === projectId) loadDoctor(projectId, true);
  } catch (err) {
    toast(err.message, "bad");
  }
}

function resultMessage(action, result) {
  if (!result) return "Done.";
  if (action === "permissions_set") return `${result.permission} ${result.enabled ? "enabled" : "disabled (deny written out-of-repo)"}.`;
  if (action === "oumv_enabled_set") return `OUMV ${result.enabled ? "enabled" : "disabled"} (advisory).`;
  if (action === "inject_apply") {
    const actions = result.actions || [];
    return actions.length ? `Wired ${actions.length} adapter action(s).` : "No adapter actions were needed.";
  }
  if (action === "inject_revert") {
    const actions = (result.actions || []).filter((row) => row.status && row.status !== "nothing-to-revert");
    return actions.length ? `Reverted ${actions.length} adapter action(s).` : "Nothing to revert.";
  }
  if (action === "dev_start") return result.running ? "Dev server started." : "Dev server did not start — check the log.";
  if (action === "dev_stop") return "Dev server stopped.";
  if (action === "dev_prune") return `Removed ${(result.removed || []).length} stale descriptor(s).`;
  if (action === "review_mode_set") return `Review mode set to ${result.mode}.`;
  if (action === "review_stage_cycle") return `Rollout stage: ${result.stage}.`;
  if (action === "review_freeze_toggle") return result.freeze ? "Auto-merge frozen." : "Auto-merge unfrozen.";
  if (action === "review_waive_revoke") return result.ok ? "Waiver revoked." : "Waiver not found.";
  if (action === "review_platform_set") return result.ok ? "Repository binding saved." : "Binding not saved.";
  if (action === "review_platform_clear") return "Repository binding removed.";
  if (action === "review_platform_test") return result.ok ? `Reachable: ${result.message}` : `Test failed: ${result.message}`;
  return "Done.";
}

async function togglePermission(projectId, permission) {
  const project = projectById(projectId) || (state.drawerData && state.drawerData.project);
  const info = ((project && project.permissions) || {})[permission] || {};
  const key = `${projectId}:${permission}`;
  state.pending.add(key);
  renderProjects();
  try {
    await runAction(projectId, "permissions_set", { permission, enabled: !info.enabled });
  } finally {
    state.pending.delete(key);
    renderProjects();
  }
}

/* ------------------------------------------------------------------- console */

function runConsoleNode() {
  return $("#console");
}

function showConsole(label) {
  const node = runConsoleNode();
  $("#console-label").textContent = label;
  $("#console-status").textContent = "starting…";
  $("#console-out").textContent = "";
  $("#console-spin").hidden = false;
  $("#console-cancel").hidden = false;
  node.hidden = false;
  requestAnimationFrame(() => node.classList.add("open"));
}

function hideConsole() {
  const node = runConsoleNode();
  node.classList.remove("open");
  stopRunPolling();
  setTimeout(() => { if (!node.classList.contains("open")) node.hidden = true; }, 460);
}

async function runCommand(commandId, project, params = {}) {
  const command = state.commands.find((entry) => entry.id === commandId);
  const label = (command ? command.label : commandId) + (project ? " · " + project.name : "");
  showConsole(label);
  try {
    const payload = await api("/api/runs", {
      method: "POST",
      body: { id: commandId, project: project ? project.id : null, params },
    });
    state.run = payload.run;
    appendConsole(payload.run.output || "");
    updateRunStatus(payload.run);
    startRunPolling();
  } catch (err) {
    appendConsole(`failed: ${err.message}\n`);
    $("#console-status").textContent = "failed";
    $("#console-spin").hidden = true;
    $("#console-cancel").hidden = true;
  }
}

function appendConsole(text) {
  if (!text) return;
  const out = $("#console-out");
  const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 8;
  const fragment = document.createDocumentFragment();
  text.split("\n").forEach((line, index, lines) => {
    if (index === lines.length - 1 && line === "") return;
    const span = document.createElement("span");
    if (/^\s*[✔✓]|^\s*\[DRY-RUN\]|passed|✔/.test(line)) span.className = "ok";
    else if (/^\s*[✖✗]|error|failed|traceback|exception/i.test(line)) span.className = "err";
    span.textContent = line + "\n";
    fragment.appendChild(span);
  });
  out.appendChild(fragment);
  if (atBottom) out.scrollTop = out.scrollHeight;
}

function updateRunStatus(run) {
  if (!run) return;
  const status = run.status;
  $("#console-status").textContent = status + (run.exit_code != null ? ` · exit ${run.exit_code}` : "");
  const done = ["done", "failed", "cancelled"].includes(status);
  $("#console-spin").hidden = done;
  $("#console-cancel").hidden = done;
  if (done) {
    stopRunPolling();
    refreshAll();
    if (state.drawerId) loadDoctor(state.drawerId, true);
  }
}

function startRunPolling() {
  stopRunPolling();
  state.runTimer = setInterval(async () => {
    if (!state.run) return;
    try {
      const payload = await api(`/api/runs/${state.run.id}?since=${state.run.offset || 0}`);
      state.run = payload;
      appendConsole(payload.output || "");
      updateRunStatus(payload);
    } catch {
      stopRunPolling();
    }
  }, 650);
}

function stopRunPolling() {
  if (state.runTimer) clearInterval(state.runTimer);
  state.runTimer = null;
}

/* ------------------------------------------------------------------ palette */

function paletteItems() {
  const query = state.palette.query.trim().toLowerCase();
  const project = state.drawerId
    ? projectById(state.drawerId)
    : state.projects[0] || null;
  const items = [];
  state.commands.forEach((command) => {
    if (command.group === "project" && !project) return;
    items.push({
      kind: "command",
      id: command.id,
      label: command.label,
      detail: command.group === "project" ? `${command.description} · ${project.name}` : command.description,
      command,
      project: command.group === "project" ? project : null,
    });
  });
  state.projects.forEach((entry) => {
    items.push({ kind: "project", id: entry.id, label: entry.name, detail: shortPath(entry.path), project: entry });
  });
  const filtered = query
    ? items.filter((item) => (item.label + " " + item.detail + " " + item.id).toLowerCase().includes(query))
    : items;
  return filtered.slice(0, 40);
}

function openPalette() {
  state.palette.open = true;
  state.palette.query = "";
  state.palette.index = 0;
  state.palette.armed = null;
  state.palette.param = null;
  const input = $("#palette-input");
  input.value = "";
  input.placeholder = "Run a command or jump to a project…";
  renderPalette();
  showOverlay("#palette-layer");
  setTimeout(() => input.focus(), 30);
  if (!state.commands.length) loadCommands().then(renderPalette);
}

function closePalette() {
  state.palette.open = false;
  state.palette.armed = null;
  state.palette.param = null;
  $("#palette-input").placeholder = "Run a command or jump to a project…";
  hideOverlay("#palette-layer");
}

function renderPalette() {
  const items = paletteItems();
  state.palette.items = items;
  if (state.palette.index >= items.length) state.palette.index = Math.max(0, items.length - 1);
  const list = $("#palette-list");
  if (!items.length) {
    list.innerHTML = `<div class="palette-empty">Nothing matches “${esc(state.palette.query)}”.</div>`;
    return;
  }
  list.innerHTML = items.map((item, index) => {
    const armed = item.kind === "command" && state.palette.armed === item.id;
    const danger = item.kind === "command" && item.command.destructive;
    const label = armed ? `Press ↵ again to run ${item.label}` : item.label;
    return `<div class="palette-row${index === state.palette.index ? " selected" : ""}" data-index="${index}" role="option">
      <span class="p-kind ${item.kind === "command" ? (danger ? "careful" : "cmd") : ""}">${item.kind === "command" ? (danger ? "careful" : "run") : "open"}</span>
      <span class="p-label"><b>${esc(label)}</b><span>${esc(item.detail || "")}</span></span>
    </div>`;
  }).join("");
  const selected = $(".palette-row.selected", list);
  if (selected) selected.scrollIntoView({ block: "nearest" });
}

function paletteMove(delta) {
  const count = state.palette.items.length;
  if (!count) return;
  state.palette.index = (state.palette.index + delta + count) % count;
  renderPalette();
}

function paletteActivate() {
  const item = state.palette.items[state.palette.index];
  if (!item) return;
  if (item.kind === "project") {
    closePalette();
    const project = projectById(item.id) || item.project;
    if (project) openDrawer(project);
    return;
  }
  const command = item.command;
  if (command.destructive && state.palette.armed !== item.id) {
    state.palette.armed = item.id;
    renderPalette();
    clearTimeout(state.palette.armTimer);
    state.palette.armTimer = setTimeout(() => {
      state.palette.armed = null;
      if (state.palette.open) renderPalette();
    }, 3200);
    return;
  }
  if (command.params && Object.keys(command.params).length) {
    state.palette.param = { command, project: item.project || null };
    const input = $("#palette-input");
    input.value = "";
    input.placeholder = `locale tag for ${command.label} (e.g. ru, de)`;
    $("#palette-list").innerHTML = `<div class="palette-empty">Enter a locale tag — letters, digits, “-” or “_”.</div>`;
    input.focus();
    return;
  }
  closePalette();
  runCommand(command.id, item.project || null, {});
}

function submitPaletteParam() {
  const param = state.palette.param;
  if (!param) return;
  const value = $("#palette-input").value.trim();
  if (!/^[A-Za-z][A-Za-z0-9_-]{0,15}$/.test(value)) {
    toast("Invalid locale tag.", "bad");
    return;
  }
  const { command, project } = param;
  closePalette();
  runCommand(command.id, project, { locale: value });
}

/* ----------------------------------------------------------------- settings */

function renderSettings() {
  const envRows = (state.config && state.config.env_overrides) || [];
  const cfg = (state.config && state.config.config) || {};
  const envWins = (key) => envRows.some((row) => row.key === key && row.wins);

  const enforcement = $("#cfg-enforcement");
  if (enforcement) {
    enforcement.value = cfg.mcp_enforcement || "";
    enforcement.disabled = envWins("mcp_enforcement");
  }
  const verify = $("#cfg-verify");
  if (verify) {
    verify.value = cfg.verify_default || "";
    verify.disabled = envWins("verify_default");
  }
  $("#env-rows").innerHTML = envRows.map((row) => {
    const value = row.value ? esc(row.value) : "—";
    const wins = row.wins ? " · env wins" : "";
    return `<div><span>${esc(row.var)}</span><b${row.wins ? ' class="accent"' : ""}>${value}${wins}</b></div>`;
  }).join("");
}

async function saveSettings(event) {
  event.preventDefault();
  const body = {
    mcp_enforcement: $("#cfg-enforcement").value,
    verify_default: $("#cfg-verify").value,
  };
  const button = $("#settings-save");
  button.disabled = true;
  try {
    const payload = await api("/api/config", { method: "PUT", body });
    state.config = payload;
    renderSettings();
    toast("Settings saved.", "ok");
  } catch (err) {
    toast(err.message, "bad");
  } finally {
    button.disabled = false;
  }
}

/* ------------------------------------------------------------------ actions */

async function refreshAll(force = false) {
  const overviewPromise = api("/api/overview");
  const teamPromise = api(force ? "/api/team?force=1" : "/api/team");
  const projectsPromise = api(force ? "/api/projects?force=1" : "/api/projects");

  // Paint numbers as soon as they arrive: project discovery scans each repo and
  // must not hold the overview hostage on a cold cache.
  try {
    const overview = await overviewPromise;
    state.overview = overview;
    renderOverview();
    setConnected(true);
  } catch {
    setConnected(false);
  }
  try {
    const team = await teamPromise;
    state.team = team;
    renderTeam();
    setConnected(true);
  } catch {
    state.team = { available: false, reason: "panel offline" };
    renderTeam();
  }
  try {
    const config = await api("/api/config");
    state.config = config;
    renderSettings();
    setConnected(true);
  } catch {
    setConnected(false);
  }
  try {
    const projects = await projectsPromise;
    state.projects = projects.projects || [];
    renderProjects();
    renderNextSteps();
    setConnected(true);
  } catch {
    setConnected(false);
  }
}

async function loadCommands() {
  if (state.commands.length) return;
  try {
    const payload = await api("/api/commands");
    state.commands = payload.commands || [];
  } catch {
    state.commands = [];
  }
}

function openAddProject() {
  $("#add-path").value = "";
  showOverlay("#add-layer");
  setTimeout(() => $("#add-path").focus(), 30);
}

async function submitAddProject() {
  const path = $("#add-path").value.trim();
  if (!path) return;
  const button = $("#add-submit");
  button.disabled = true;
  try {
    await api("/api/projects", { method: "POST", body: { path } });
    hideOverlay("#add-layer");
    toast("Project added.", "ok");
    await refreshAll();
  } catch (err) {
    toast(err.message, "bad");
  } finally {
    button.disabled = false;
  }
}

async function removeProject(projectId) {
  const project = projectById(projectId);
  if (!project) return;
  try {
    await api(`/api/projects/${projectId}`, { method: "DELETE" });
    toast(`${project.name} removed from the panel list.`, "ok");
    if (state.drawerId === projectId) hideOverlay("#drawer-layer");
    await refreshAll();
  } catch (err) {
    toast(err.message, "bad");
  }
}

async function checkUpdate() {
  const button = $("#check-update");
  button.disabled = true;
  try {
    const payload = await api("/api/update-check", { method: "POST", body: {} });
    const update = payload.update || {};
    if (update.state === "error" || update.state === "offline") {
      toast("Update check failed (offline?) — retry when back online.", "bad");
    } else {
      toast(update.message || (update.state === "available" ? "Update available." : "TokenSafe is up to date."),
        update.state === "available" ? "" : "ok");
    }
    state.overview = state.overview || {};
    state.overview.versions = payload.versions;
    renderVersions(payload.versions, (state.overview.health || {}));
  } catch (err) {
    toast(err.message, "bad");
  } finally {
    button.disabled = false;
  }
}

/* -------------------------------------------------------------------- events */

function bindEvents() {
  $("#refresh").addEventListener("click", async () => {
    $("#refresh").classList.add("busy");
    await refreshAll(true);
    if (state.drawerId) loadDoctor(state.drawerId, true);
  });

  $("#palette-open").addEventListener("click", openPalette);
  $("#glossary-open").addEventListener("click", () => showOverlay("#glossary-layer"));
  $("#next-dismiss").addEventListener("click", () => {
    // Hide until the set of suggestions changes; a dismissed tip must not
    // reappear on the next 5-second poll.
    state.nextHidden = state.nextSignature || "";
    renderNextSteps();
  });
  $("#next-list").addEventListener("click", (event) => {
    const copy = event.target.closest("[data-copy]");
    if (copy) { copyText(copy.dataset.copy); return; }
    const open = event.target.closest("[data-open-project]");
    if (open) {
      const project = projectById(open.dataset.openProject);
      if (project) openDrawer(project);
    }
  });
  $("#add-project").addEventListener("click", openAddProject);
  $("#add-submit").addEventListener("click", submitAddProject);
  $("#add-path").addEventListener("keydown", (event) => {
    if (event.key === "Enter") submitAddProject();
  });
  $("#check-update").addEventListener("click", checkUpdate);
  $("#settings-form").addEventListener("submit", saveSettings);
  $("#mcp-disable-confirm").addEventListener("click", confirmMcpDisable);
  $("#tax-servers").addEventListener("click", (event) => {
    const button = event.target.closest("[data-mcp-disable]");
    if (!button) return;
    openMcpDisable(button.dataset.mcpDisable, button.dataset.host);
  });
  $("#pf-save").addEventListener("click", submitPlatform);
  $$(".platform-tab").forEach((tab) => tab.addEventListener("click", () => setPlatformTab(tab.dataset.platform)));

  $("#palette-input").addEventListener("input", (event) => {
    if (state.palette.param) return;
    state.palette.query = event.target.value;
    state.palette.index = 0;
    state.palette.armed = null;
    renderPalette();
  });
  $("#palette-input").addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown") { event.preventDefault(); paletteMove(1); }
    else if (event.key === "ArrowUp") { event.preventDefault(); paletteMove(-1); }
    else if (event.key === "Enter") {
      event.preventDefault();
      state.palette.param ? submitPaletteParam() : paletteActivate();
    } else if (event.key === "Escape") { event.preventDefault(); closePalette(); }
  });
  $("#palette-list").addEventListener("click", (event) => {
    const row = event.target.closest(".palette-row");
    if (!row) return;
    state.palette.index = Number(row.dataset.index);
    paletteActivate();
  });

  $("#project-grid").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const card = event.target.closest("[data-project-card]");
    if (!card) return;
    const projectId = card.dataset.projectCard;
    const project = projectById(projectId);
    if (!project) return;
    const action = button.dataset.action;
    if (action === "details") openDrawer(project);
    else if (action === "review") runCommand("review-gate", project);
    else if (action === "review-mode") {
      const cur = (project.review && project.review.mode) || "dry_run";
      runAction(projectId, "review_mode_set", { mode: cur === "enforce" ? "dry_run" : "enforce" });
    } else if (action === "review-auto-merge") {
      const review = project.review || {};
      runAction(projectId, "review_mode_set", {
        mode: review.mode || "dry_run",
        auto_merge_tier0: !review.auto_merge_tier0,
      });
    } else if (action === "review-stage") {
      runAction(projectId, "review_stage_cycle");
    } else if (action === "review-freeze") {
      runAction(projectId, "review_freeze_toggle");
    } else if (action === "doctor") runCommand("oumv-doctor", project);
    else if (action === "inject") runAction(projectId, "inject_apply");
    else if (action === "revert") runAction(projectId, "inject_revert");
    else if (action === "dev") {
      runAction(projectId, project.dev && project.dev.running ? "dev_stop" : "dev_start");
    } else if (action === "remove") removeProject(projectId);
    else if (action === "perm") togglePermission(projectId, button.dataset.perm);
  });

  $("#drawer-body").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-drawer-action]");
    if (button && !button.disabled) {
      const action = button.dataset.drawerAction;
      if (action === "reload") { loadDoctor(state.drawerId, true); return; }
      if (!state.drawerId) return;
      await runAction(state.drawerId, action);
      return;
    }
    const perm = event.target.closest('[data-action="perm"]');
    if (perm && state.drawerId) togglePermission(state.drawerId, perm.dataset.perm);
    const repoBtn = event.target.closest("[data-repo-action]");
    if (repoBtn) handleRepoAction(repoBtn.dataset.repoAction, repoBtn.dataset.platform);
  });

  ["#add-layer", "#drawer-layer", "#palette-layer", "#glossary-layer", "#platform-layer", "#mcp-layer"].forEach((selector) => {
    const layer = $(selector);
    layer.addEventListener("click", (event) => {
      if (event.target === layer) hideOverlay(selector);
    });
  });
  $$("[data-close]").forEach((node) => node.addEventListener("click", () => {
    const layer = node.closest(".overlay");
    if (layer) hideOverlay("#" + layer.id);
  }));

  $("#console-close").addEventListener("click", hideConsole);
  $("#console-cancel").addEventListener("click", async () => {
    if (!state.run) return;
    try { await api(`/api/runs/${state.run.id}/cancel`, { method: "POST", body: {} }); }
    catch (err) { toast(err.message, "bad"); }
  });

  document.addEventListener("keydown", (event) => {
    const meta = event.metaKey || event.ctrlKey;
    if (meta && event.key.toLowerCase() === "k") {
      event.preventDefault();
      state.palette.open ? closePalette() : openPalette();
      return;
    }
    // `?` opens the legend from anywhere except a text field.
    if (event.key === "?" && !meta) {
      const tag = (event.target.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select" || event.target.isContentEditable) return;
      if (state.palette.open) return;
      event.preventDefault();
      showOverlay("#glossary-layer");
      return;
    }
    if (event.key === "Escape") {
      if (state.palette.open) { closePalette(); return; }
      if (!$("#glossary-layer").hidden) { hideOverlay("#glossary-layer"); return; }
      if (!$("#mcp-layer").hidden) { hideOverlay("#mcp-layer"); return; }
      if (!$("#platform-layer").hidden) { hideOverlay("#platform-layer"); return; }
      if (!$("#add-layer").hidden) { hideOverlay("#add-layer"); return; }
      if (!$("#drawer-layer").hidden) { hideOverlay("#drawer-layer"); return; }
      if (!$("#console").hidden) { hideConsole(); }
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshAll();
  });
}

/* ---------------------------------------------------------------------- boot */

async function boot() {
  initReveal();
  initSectionNav();
  bindEvents();
  await Promise.allSettled([loadCommands(), refreshAll()]);
  setInterval(() => { if (!document.hidden) refreshAll(); }, 5000);
}

boot();
