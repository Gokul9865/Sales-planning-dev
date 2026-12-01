// Planning assistant view: sessions & scenarios (left), conversation (center), active scenario (right).
// The frontend never changes planning state itself: every action is a chat message validated by the backend.
import { api, esc, fmt, renderTable, renderText } from "./api.js";

const USER_ID = "user_01";
const EXAMPLES = [
  "Create a FY27 Water Level scenario with a target of 4,890K units",
  "Increase FY27 ST revenue by 12% for Lenovo and Dell across all regions",
  "Create a FY27 scenario to maximize gross margin",
  "What is the FY27 sell-in and gross margin by region?",
  "Compare Water Level Plan and Best Case for APeJ Lenovo",
];
const $ = (id) => document.getElementById(id);
let current = { sessionId: null, status: null, busy: false };

// ------------------------------------------------------------------ sessions & scenarios
async function loadSessions() {
  const sessions = await api(`/api/sessions?user_id=${USER_ID}`);
  $("session-list").innerHTML = sessions.map((s) => `
    <li data-id="${s.session_id}" class="${s.session_id === current.sessionId ? "active" : ""}">
      <div style="min-width:0"><div class="title">${esc(s.title)}</div>
      <div class="sub">#${s.session_id} \u00b7 ${esc(s.workflow_stage || "")}</div></div>
    </li>`).join("") || `<li class="muted">No conversations yet</li>`;
  $("session-list").querySelectorAll("li[data-id]").forEach((li) => (li.onclick = () => openSession(+li.dataset.id)));
  return sessions;
}

async function loadScenarios() {
  const rows = await api("/api/scenarios");
  const active = current.status?.scenario?.scenario_id;
  const cls = { APPROVED: "good", COMPLETED: "", READY: "", DRAFT: "warn", FAILED: "bad", RUNNING: "warn" };
  $("scenario-list").innerHTML = rows.slice().reverse().map((s) => `
    <li data-id="${s.scenario_id}" class="${s.scenario_id === active ? "active" : ""}" title="Switch to this scenario">
      <div style="min-width:0"><div class="title">${esc(s.name)}</div>
      <div class="sub">#${s.scenario_id} \u00b7 v${s.version} \u00b7 ${s.type === "BOTTOM_UP_FORECAST" ? "Bottom-up" : "Water Level"}</div></div>
      <span class="tag ${cls[s.status] ?? ""}">${esc(s.status === "APPROVED" ? "FINAL" : s.status)}</span>
      ${s.status === "APPROVED" || s.status === "RUNNING" ? "" :
        `<button class="del-btn" data-del="${s.scenario_id}" data-name="${esc(s.name)}" title="Delete this scenario">Delete</button>`}
    </li>`).join("");
  $("scenario-list").querySelectorAll("li[data-id]").forEach((li) =>
    (li.onclick = () => send(`Switch to scenario ${li.dataset.id}`)));
  $("scenario-list").querySelectorAll("[data-del]").forEach((b) => (b.onclick = async (ev) => {
    ev.stopPropagation();   // deleting must not also switch to the scenario
    if (!confirm(`Delete scenario ${b.dataset.del} '${b.dataset.name}'?\n\nIts parameters, optimizer runs and results are removed permanently.`)) return;
    try {
      await api(`/api/scenarios/${b.dataset.del}`, { method: "DELETE" });
      await openSession(current.sessionId);          // refresh panel, list and suggestions
    } catch (e) {
      alert(e.message.replace(/^\d+: /, ""));
    }
  }));
}

async function newSession() {
  const s = await api("/api/sessions", { method: "POST", body: { user_id: USER_ID } });
  await openSession(s.session_id);
}

async function openSession(id) {
  current.sessionId = id;
  localStorage.setItem("sp.session", id);
  const [messages, status] = await Promise.all([api(`/api/sessions/${id}/messages`), api(`/api/chat/${id}/status`)]);
  $("messages").innerHTML = "";
  messages.forEach((m) => addMessage(m.role, m.content, m.cards, false));
  current.status = status;
  renderScenario(status);
  renderSuggestions(status, messages.length === 0);
  await Promise.all([loadSessions(), loadScenarios()]);
  scrollDown();
}

// ------------------------------------------------------------------ messages & cards
function addMessage(role, text, cards = [], scroll = true, extraClass = "") {
  const div = document.createElement("div");
  div.className = `msg ${role} ${extraClass}`;
  div.innerHTML = `<div class="bubble">${role === "user" ? `<p>${esc(text)}</p>` : renderText(text)}${(cards || []).map(renderCard).join("")}</div>`;
  $("messages").appendChild(div);
  if (scroll) scrollDown();
  return div;
}
const scrollDown = () => ($("messages").scrollTop = $("messages").scrollHeight);

const RESULT_COLS = ["group", "baseline_SI_QTY", "plan_SI_QTY", "delta_SI_QTY", "delta_pct_SI_QTY",
  "baseline_ST_QTY", "plan_ST_QTY", "delta_ST_QTY", "delta_pct_ST_QTY", "plan_SI_REVENUE",
  "baseline_GM_PCT", "plan_GM_PCT", "baseline_EOH", "plan_EOH", "plan_WOI", "plan_SI_SHARE"];
const LABELS = { group: "", baseline_SI_QTY: "Base SI", plan_SI_QTY: "Plan SI", delta_SI_QTY: "\u0394 SI", delta_pct_SI_QTY: "\u0394 SI %",
  baseline_ST_QTY: "Base ST", plan_ST_QTY: "Plan ST", delta_ST_QTY: "\u0394 ST", delta_pct_ST_QTY: "\u0394 ST %",
  plan_SI_REVENUE: "SI $", baseline_GM_PCT: "Base GM%", plan_GM_PCT: "Plan GM%", baseline_EOH: "Base EOH", plan_EOH: "Plan EOH", plan_WOI: "WOI",
  plan_SI_SHARE: "SI share", SI_QTY: "SI", ST_QTY: "ST", SO_QTY: "SO", SI_REVENUE: "SI $", ST_REVENUE: "ST $",
  SO_REVENUE: "SO $", GM_PCT: "GM%", FUNDING: "Funding", SI_SHARE: "SI share", ST_SHARE: "ST share", WOI: "WOI",
  SI_SHARE_OF_PLAN: "SI share of plan", scenario: "Scenario" };

// Rule values: money for revenue/funding/GM$, 2 decimals for ratios, units otherwise.
function ruleValue(rule, v) {
  if (v == null) return "\u2014";
  if (/REVENUE|FUNDING|GM \$|gross margin \$|funding|revenue/i.test(rule)) return fmt.money(v);
  if (/GM%|share|weeks of inventory/i.test(rule)) return Number(v).toFixed(2);
  return fmt.units(v);
}

function renderCard(c) {
  if (c.type === "scenario_preview") {
    const s = c.scenario, ctx = c.context || {}, b = ctx.totals || {};
    const rules = (ctx.rules || []).map((r) => `<tr><td>${esc(r.rule.split(" -> ")[0])}</td><td>${ruleValue(r.rule, r.baseline)}</td><td><strong>${ruleValue(r.rule, r.target)}</strong></td></tr>`).join("");
    return `<div class="card"><h4>Optimizer input preview \u00b7 ${esc(s.name)} v${s.version}</h4>
      <div class="kv">
        <span class="k">Method</span><span>${esc(s.type)} \u00b7 ${esc(s.planning_year)}</span>
        <span class="k">Objective</span><span>${esc(s.objective)}</span>
        <span class="k">Total volume</span><span>${esc(s.target || s.volume_anchor || "follows the rules")}</span>
        <span class="k">Scope</span><span>${esc(s.scope || "\u2014")}${s.exclusions.length ? " \u00b7 excluding " + esc(s.exclusions.join(", ")) : ""}</span>
        <span class="k">Baseline (FY27)</span><span>SI ${fmt.units(b.SI_QTY)} \u00b7 ST ${fmt.units(b.ST_QTY)} \u00b7 SI ${fmt.money(b.SI_REVENUE)} \u00b7 GM ${fmt.pct(b.GM_PCT)} \u00b7 EOH ${fmt.units(b.EOH)} \u00b7 WOI ${fmt.weeks(b.WOI)} wk</span>
      </div>
      ${rules ? `<table class="grid" style="margin-top:8px"><thead><tr><th>Rule sent to optimizer</th><th>Baseline</th><th>Target</th></tr></thead><tbody>${rules}</tbody></table>` : ""}
      <p class="muted small">Required context retrieved: ${(ctx.required_metrics || []).map((m) => `\u2713 ${esc(m)}`).join(" \u00b7 ")}</p>
      ${(c.warnings || []).map((w) => `<p class="tag warn">${esc(w)}</p>`).join(" ")}
      ${(c.suggestions || []).length ? `<p class="muted small">Optional guardrails: ${c.suggestions.map(esc).join("; ")}</p>` : ""}
      <details><summary>Optimizer request (JSON)</summary><pre class="code">${esc(JSON.stringify(c.request, null, 1))}</pre></details>
      <p class="muted small">${(c.notes || []).map(esc).join(" \u00b7 ")} \u00b7 ${esc(ctx.source || "")}</p></div>`;
  }
  if (c.type === "result_summary") {
    const t = c.total || {};
    const row = (k, l, f) => `<tr><td>${l}</td><td>${f(t["baseline_" + k])}</td><td>${f(t["plan_" + k])}</td><td class="${(t["delta_" + k] || 0) >= 0 ? "pos" : "neg"}">${f(t["delta_" + k])}</td></tr>`;
    const rules = (c.rules || []).filter((r) => r.target != null).map((r) => `<tr><td>${esc((r.rule || "").split(" -> ")[0])}</td><td><span class="tag ${r.status === "NOT_MET" ? "bad" : "good"}">${esc(r.status)}</span></td><td>${ruleValue(r.rule || "", r.target)}</td><td>${ruleValue(r.rule || "", r.achieved)}</td></tr>`).join("");
    return `<div class="card"><h4>Run ${c.execution_id} result ${c.synthetic ? '<span class="tag warn">synthetic data</span>' : ""}</h4>
      <table class="grid"><thead><tr><th>Metric (FY27)</th><th>Baseline</th><th>Plan</th><th>\u0394</th></tr></thead><tbody>
      ${row("SI_QTY", "SI units", fmt.units)}${row("ST_QTY", "ST units", fmt.units)}${row("SI_REVENUE", "SI revenue", fmt.money)}${"plan_ST_REVENUE" in t ? row("ST_REVENUE", "ST revenue", fmt.money) : ""}
      ${row("GM_PCT", "GM %", fmt.pct)}${row("EOH", "Ending inventory", fmt.units)}${row("WOI", "End WOI (wk)", fmt.weeks)}
      </tbody></table>
      ${rules ? `<table class="grid" style="margin-top:8px"><thead><tr><th>Rule</th><th>Status</th><th>Target</th><th>Achieved</th></tr></thead><tbody>${rules}</tbody></table>` : ""}
      ${(c.warnings || []).length ? `<p class="tag warn">${c.warnings.length} warning(s): ${esc(c.warnings[0].message)}</p>` : ""}</div>`;
  }
  if (c.type === "trace") {
    return `<div class="trace" title="Agents and tools engaged in this turn (* = LLM)">${c.steps.map((s, i) =>
      `${i ? '<span class="arrow">\u2192</span>' : ""}<span class="step ${s.kind === "LLM" ? "llm" : ""}" title="${esc(s.detail || "")}${s.model ? " \u00b7 " + esc(s.model) : ""}">${esc(s.agent)} \u00b7 ${(s.ms / 1000).toFixed(1)}s</span>`).join("")}</div>`;
  }
  if (c.type === "code") {
    return `<details class="card"><summary>${esc(c.title)}</summary><pre class="code">${esc(c.code)}</pre></details>`;
  }
  if (c.type === "table") {
    const isResult = c.rows.length && "plan_SI_QTY" in c.rows[0];
    const cols = isResult ? RESULT_COLS.filter((k) => k in c.rows[0]) : undefined;
    return `<div class="card"><h4>${esc(c.title)}</h4>${renderTable(c.rows, { columns: cols, labels: LABELS })}</div>`;
  }
  if (c.type === "comparison") {
    return `<div class="card"><h4>${esc(c.title)}</h4>${renderTable(c.rows, {
      columns: ["scenario", "SI_QTY", "ST_QTY", "SI_REVENUE", "GM_PCT", "SI_SHARE_OF_PLAN", "EOH", "WOI"], labels: LABELS, totalKey: "none" })}</div>`;
  }
  if (c.type === "diagnostics") {
    return `<div class="card"><h4>Optimizer diagnostics (run ${c.execution_id})</h4><ul>${c.diagnostics.map((d) => `<li><code>${esc(d.code)}</code> ${esc(d.message)}</li>`).join("")}</ul></div>`;
  }
  return "";
}

// ------------------------------------------------------------------ right panel
function field(label, value, pendingText = "Pending") {
  const v = value === null || value === undefined || value === "" || (Array.isArray(value) && !value.length);
  return `<div class="row"><div class="label">${label}</div>${v ? `<span class="pending">${pendingText}</span>` : value}</div>`;
}

function renderScenario(status) {
  const s = status?.scenario;
  if (!s) { $("scenario-panel").innerHTML = `<p class="muted">No active scenario. Create one or pick one from the list.</p>`; return; }
  const st = s.state;
  // Members named anywhere in the scenario (scope, exclusions, rules) per dimension.
  const names = (dim) => [...new Set([
    ...((st.include_scope || {})[dim] || []).map((m) => (m.name ?? m)),
    ...st.exclusions.flatMap((x) => (x[dim] || []).map((m) => `excl. ${m.name ?? m}`)),
    ...st.rules.flatMap((r) => (r.scope[dim] || []).map((m) => (m.name ?? m)))])].map(esc);
  const scopes = (lvl) => names({ REGION: "regions", CUSTOMER: "customers", PRODUCT: "products", BRAND: "brands",
    FAMILY: "families", PARTNER: "partners", TIER: "partner_tiers", SEGMENT: "segments", MEGA: "mega_regions" }[lvl]);
  const regions = s.scope ? [s.scope, ...names("regions").filter((n) => !s.scope.includes(n))].join(", ") : (names("regions").join(", ") || null);
  const quarters = (st.horizon || []).map((q) => `FY${String(q).slice(2, 4)} Q${String(q).slice(-1)}`).join(", ");
  const measure = st.target?.metric ? (st.target.metric === "SI_QTY" ? "SI (sell-in)" : "ST (sell-through)") : null;
  const pend = status.pending;
  $("scenario-panel").innerHTML = `
    ${field("Scenario", `<strong>${esc(s.name)}</strong> <span class="muted">#${s.scenario_id}</span>`)}
    ${field("Type", esc(s.type === "BOTTOM_UP_FORECAST" ? "Bottom-up forecast" : s.type === "TOP_DOWN_ALLOCATION" ? "Water Level (top-down)" : ""))}
    ${field("Planning year", esc(s.planning_year))}
    ${field("Planning quarters", esc(quarters))}
    ${field("Objective", esc(s.objective))}
    ${field("Total volume target", st.target?.value ? fmt.units(st.target.value) + " units" : esc(s.volume_anchor || ""), s.type === "BOTTOM_UP_FORECAST" ? "Not used (bottom-up)" : "Not set")}
    ${st.target?.value ? field("Target measure", esc(measure)) : ""}
    ${field("Regions", regions || "", s.type === "BOTTOM_UP_FORECAST" ? "All (forecast)" : "Pending")}
    ${field("Customers", scopes("CUSTOMER").join(", "), "Not specified")}
    ${field("Products / brands", [...scopes("FAMILY"), ...scopes("BRAND"), ...scopes("PRODUCT")].join(", "), "Not specified")}
    ${field("Distributors", [...scopes("TIER"), ...scopes("PARTNER")].join(", "), "All")}
    ${s.levers ? field("May change", esc(s.levers)) : ""}
    ${s.distribution ? field("Distribution", esc(s.distribution)) : ""}
    ${field("Rules (targets & guardrails)", s.rules.length ? `<ul>${s.rules.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : "", "None")}
    ${field("Version / status", `v${s.version} \u00b7 <span class="tag">${esc(s.status)}</span>`)}
    ${field("Workflow", `<span class="tag">${esc(status.workflow_stage || "")}</span>`)}
    ${s.missing.length ? field("Missing inputs", `<span class="pending">${s.missing.map((m) => esc(m.field)).join(", ")}</span>`) : ""}
    ${pend ? field("Waiting for", `<span class="pending">${esc(pend.kind === "CONFIRMATION" ? "your confirmation" : "your answer")}</span>`) : ""}`;
}

function renderSuggestions(status, firstTime) {
  const p = status?.pending;
  let html = "";
  if (p && p.kind === "CONFIRMATION") {
    html = `<button class="btn primary" data-say="yes">${p.action === "APPROVE" ? "Approve" : p.action === "CLONE_AND_APPLY" ? "Create copy" : "Confirm & run optimizer"}</button>
            <button class="btn danger" data-say="no">Cancel</button>`;
  } else if (p && p.options && p.options.length) {
    html = p.options.slice(0, 6).map((o) => `<button class="chip" data-say="${esc(o)}">${esc(o)}</button>`).join("");
  } else if (firstTime) {
    html = EXAMPLES.map((e) => `<button class="chip" data-say="${esc(e)}">${esc(e)}</button>`).join("");
  }
  $("suggestions").innerHTML = html;
  $("suggestions").querySelectorAll("[data-say]").forEach((b) => (b.onclick = () => send(b.dataset.say)));
}

// ------------------------------------------------------------------ send
async function send(text) {
  if (current.busy || !text.trim()) return;
  if (!current.sessionId) await newSession();
  current.busy = true;
  $("send-btn").disabled = true;
  addMessage("user", text);
  $("suggestions").innerHTML = "";
  const typing = addMessage("assistant", "Working on it\u2026", [], true, "typing");
  try {
    const r = await api("/api/chat", { method: "POST", body: { session_id: current.sessionId, message: text, user_id: USER_ID } });
    typing.remove();
    addMessage("assistant", r.reply, r.cards, true, r.status === "error" ? "error" : "");
    current.status = r;
    renderScenario(r);
    renderSuggestions(r, false);
    loadSessions(); loadScenarios();
  } catch (e) {
    typing.remove();
    addMessage("assistant", `Request failed: ${e.message}`, [], true, "error");
  } finally {
    current.busy = false;
    $("send-btn").disabled = false;
    $("chat-input").focus();
  }
}

export async function initChat() {
  $("new-chat").onclick = newSession;
  $("chat-form").onsubmit = (e) => { e.preventDefault(); const v = $("chat-input").value; $("chat-input").value = ""; send(v); };
  $("chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("chat-form").requestSubmit(); }
  });
  const sessions = await loadSessions();
  const saved = +localStorage.getItem("sp.session");
  const target = sessions.find((s) => s.session_id === saved) || sessions.find((s) => s.session_status === "ACTIVE");
  if (target) await openSession(target.session_id); else await newSession();
}
