// Scenarios view: comparison cards (filter by region / customer) + Plan Breakdown grid
// (Quarter / Customer / Region / Brand, period selector, export). All numbers come from
// /api/scenarios/cards and /api/scenarios/{id|baseline}/breakdown - nothing is hardcoded.
import { api, esc, fmt } from "./api.js";

const $ = (id) => document.getElementById(id);
const state = { selected: "baseline", view: "quarter", period: "FY27", dims: null, loaded: false, floor: 6 };

export async function initScenarios() {
  if (!state.loaded) {
    state.loaded = true;
    state.dims = await api("/api/data/dimensions");
    const opt = (rows, v, l) => rows.map((r) => `<option value="${r[v]}">${esc(r[l])}</option>`).join("");
    $("sc-region").innerHTML = `<option value="">All regions</option>` + opt(state.dims.regions, "region_key", "region_name");
    $("sc-customer").innerHTML = `<option value="">All customers</option>` +
      opt(state.dims.customers.filter((c) => c.customer_key > 0), "customer_key", "customer_name");
    $("sc-period").innerHTML = `<option value="FY27">FY27 total</option><option value="6Q">6 quarters</option>` +
      state.dims.fiscal_quarters.map((q) => `<option value="${q.quarter_key}">${esc(q.quarter_name)}</option>`).join("");
    ["sc-region", "sc-customer"].forEach((id) => ($(id).onchange = () => { loadCards(); loadBreakdown(); }));
    $("sc-clear").onclick = () => { $("sc-region").value = ""; $("sc-customer").value = ""; loadCards(); loadBreakdown(); };
    $("sc-period").onchange = () => { state.period = $("sc-period").value; loadBreakdown(); };
    document.querySelectorAll("#sc-views button").forEach((b) => (b.onclick = () => {
      state.view = b.dataset.view;
      document.querySelectorAll("#sc-views button").forEach((x) => x.classList.toggle("active", x === b));
      loadBreakdown();
    }));
    $("sc-export").onclick = exportCsv;
  }
  await loadCards();
  await loadBreakdown();
}

function filterQuery() {
  const q = new URLSearchParams();
  if ($("sc-region").value) q.set("region_keys", $("sc-region").value);
  if ($("sc-customer").value) q.set("customer_keys", $("sc-customer").value);
  return q;
}

function filterLabel() {
  const r = $("sc-region").selectedOptions[0], c = $("sc-customer").selectedOptions[0];
  const parts = [r && r.value ? r.text : null, c && c.value ? c.text : null].filter(Boolean);
  return parts.length ? `Scoped to ${parts.join(" \u00b7 ")}` : "All regions \u00b7 all customers";
}

async function loadCards() {
  $("sc-scope").textContent = filterLabel();
  const { cards } = await api(`/api/scenarios/cards?${filterQuery()}`);
  const stat = (label, v) => `<div class="kpi"><div class="kpi-l">${label}</div><div class="kpi-v">${v}</div></div>`;
  $("sc-cards").innerHTML = cards.map((c) => {
    const id = c.scenario_id ?? "baseline";
    const final = c.status === "APPROVED";
    const tag = c.scenario_id == null ? "" : `<span class="tag ${final ? "good" : ""}">${final ? "FINAL" : esc(c.status)}</span>`;
    const rules = (c.rules || []).slice(0, 4).map((r) => `<span class="chip small" title="${esc(r)}">${esc(r.length > 38 ? r.slice(0, 37) + "\u2026" : r)}</span>`).join("");
    const del = c.scenario_id == null || final ? "" :
      `<button class="del-btn" data-del="${c.scenario_id}" data-name="${esc(c.scenario)}" title="Delete this scenario">Delete</button>`;
    return `<div class="sc-card ${String(id) === String(state.selected) ? "selected" : ""} ${final ? "final" : ""}" data-id="${id}">
      <div class="sc-head"><span class="sc-name">${esc(c.scenario)}</span>${tag}${del}</div>
      ${c.execution_id ? `<div class="muted small">Run ${c.execution_id}${c.version ? ` \u00b7 v${c.version}` : ""}</div>` : `<div class="muted small">${c.scenario_id == null ? "Active baseline" : "No completed run"}</div>`}
      <div class="kpis">${stat("SI REV", fmt.money(c.SI_REVENUE))}${stat("GM%", fmt.pct(c.GM_PCT))}${stat("ST UNITS", fmt.units(c.ST_QTY))}
        ${stat("SI SHARE", fmt.pct(c.SI_SHARE))}${stat("WOI", c.WOI == null ? "\u2014" : fmt.weeks(c.WOI) + " wk")}${stat("SI UNITS", fmt.units(c.SI_QTY))}</div>
      <div class="rules">${rules || '<span class="muted small">No rules</span>'}</div>
    </div>`;
  }).join("") || `<p class="muted">No scenarios with completed runs yet.</p>`;
  $("sc-cards").querySelectorAll(".sc-card").forEach((el) => (el.onclick = () => {
    state.selected = el.dataset.id;
    $("sc-cards").querySelectorAll(".sc-card").forEach((x) => x.classList.toggle("selected", x === el));
    loadBreakdown();
  }));
  bindDelete($("sc-cards"));
  loadAll();
}

// Every scenario (drafts have no card because they have no results yet), each with a delete button.
async function loadAll() {
  const rows = await api("/api/scenarios");
  $("sc-all").innerHTML = rows.length ? `<div class="scroll-x"><table class="grid"><thead><tr><th>ID</th><th>Name</th><th>Status</th>
    <th>Version</th><th>Last run</th><th>Created from</th><th></th></tr></thead><tbody>${rows.map((r) => `<tr>
    <td>${r.scenario_id}</td><td>${esc(r.name)}</td><td>${esc(r.status === "APPROVED" ? "FINAL" : r.status)}</td><td>v${r.version}</td>
    <td>${r.latest_execution_id ? `${r.latest_execution_id} ${esc(r.latest_execution_status)}` : "\u2014"}</td>
    <td>${r.parent_scenario_id ?? "\u2014"}</td>
    <td>${r.status === "APPROVED" || r.status === "RUNNING" ? "" : `<button class="btn small" data-del="${r.scenario_id}" data-name="${esc(r.name)}">Delete</button>`}</td>
    </tr>`).join("")}</tbody></table></div>` : `<p class="muted">No scenarios.</p>`;
  bindDelete($("sc-all"));
}

function bindDelete(root) {
  root.querySelectorAll("[data-del]").forEach((b) => (b.onclick = async (ev) => {
    ev.stopPropagation();   // a click on the card's delete button must not select the card
    const id = b.dataset.del;
    if (!confirm(`Delete scenario ${id} '${b.dataset.name}'?\n\nIts parameters, optimizer runs and results are removed permanently.`)) return;
    try {
      const r = await api(`/api/scenarios/${id}`, { method: "DELETE" });
      $("sc-msg").className = "small good-text"; $("sc-msg").textContent = r.message;
      if (String(state.selected) === String(id)) { state.selected = "baseline"; loadBreakdown(); }
      loadCards();
    } catch (e) {
      $("sc-msg").className = "small bad-text"; $("sc-msg").textContent = e.message.replace(/^\d+: /, "");
    }
  }));
}

const COLS = {
  quarter: [["group", "Quarter"], ["phase", "Phase"], ["BOH", "BOH k units"], ["SI_QTY", "SI k units"], ["ST_QTY", "ST k units"],
    ["DELTA_ST", "\u0394 ST vs baseline"], ["EOH", "EOH k units"], ["WOI", "WOI weeks"], ["SI_REVENUE", "SI $"], ["GM_PCT", "GM %"]],
  customer: [["group", "Customer"], ["BOH", "BOH start, k"], ["SI_QTY", "SI k units"], ["ST_QTY", "ST k units"], ["DELTA_ST", "\u0394 ST k units"],
    ["DELTA_ST_PCT", "\u0394 ST %"], ["EOH", "EOH end, k"], ["WOI", "WOI end, weeks"], ["SI_REVENUE", "SI $"], ["GM_PCT", "GM %"], ["SI_SHARE", "SI share %"]],
};
COLS.region = COLS.customer.map(([k, l]) => [k, k === "group" ? "Region" : l]);
COLS.brand = COLS.customer.map(([k, l]) => [k, k === "group" ? "Brand" : l]);
COLS.family = COLS.customer.map(([k, l]) => [k, k === "group" ? "Product family" : l]);
// Distributors hold the channel inventory (EOH = BOH + SI - ST); the tag next to the name is the tier
COLS.distributor = COLS.customer.map(([k, l]) => [k, k === "group" ? "Distributor" : l]);

function cell(key, v, row) {
  if (key === "group") return `${esc(v)}${row.segment ? ` <span class="seg">${esc(row.segment)}</span>` : ""}`;
  if (key === "phase") return v ? `<span class="phase ${v.toLowerCase()}">${esc(v)}</span>` : "";
  if (v == null) return "\u2014";
  if (["BOH", "SI_QTY", "ST_QTY", "EOH", "DELTA_ST"].includes(key)) {
    const s = (Math.abs(v) / 1000).toLocaleString(undefined, { maximumFractionDigits: 0 });
    return key === "DELTA_ST" ? `<span class="${v > 0 ? "pos" : v < 0 ? "neg" : ""}">${v > 0 ? "+" : v < 0 ? "-" : ""}${s}</span>` : s;
  }
  if (key === "DELTA_ST_PCT") return `<span class="${v > 0 ? "pos" : v < 0 ? "neg" : ""}">${v > 0 ? "+" : ""}${v.toFixed(1)}%</span>`;
  if (key === "WOI") return `<span class="${v < state.floor ? "neg strong" : ""}">${v.toFixed(1)}</span>`;
  if (["SI_REVENUE", "FUNDING"].includes(key)) return fmt.money(v);
  if (["GM_PCT", "SI_SHARE"].includes(key)) return `${v.toFixed(1)}`;
  return esc(v);
}

let lastRows = [], lastCols = [];
async function loadBreakdown() {
  const q = filterQuery();
  q.set("view", state.view);
  q.set("period", state.view === "quarter" && state.period === "FY27" ? "6Q" : state.period);
  try {
    const r = await api(`/api/scenarios/${state.selected}/breakdown?${q}`);
    state.floor = (r.meta && r.meta.woi_floor) || 6;
    const cols = COLS[state.view] || COLS.customer;
    lastRows = r.rows; lastCols = cols;
    const head = cols.map(([, l]) => { const [a, b] = l.split(/ (?=k units|weeks|start|end|%|\$|vs)/); return `<th>${esc(a)}${b ? `<br><small>${esc(b)}</small>` : ""}</th>`; }).join("");
    const body = r.rows.map((row) => `<tr class="${row.group === "Total" ? "total" : ""}">${cols.map(([k]) => `<td>${cell(k, row[k], row)}</td>`).join("")}</tr>`).join("");
    $("sc-breakdown").innerHTML = `<table class="grid breakdown"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
    const sel = $("sc-cards").querySelector(".sc-card.selected .sc-name");
    $("sc-note").innerHTML = `<strong>${esc(sel ? sel.textContent : "Baseline")}</strong> \u00b7 ${esc(r.source)} \u00b7 ${esc(r.period)}.<br>` +
      (state.view === "quarter" ? "Sell-in, beginning on-hand and ending on-hand are by quarter for the whole BU; the FY total takes BOH from the first and EOH/WOI from the last quarter."
        : `Customer is the level where SISO balances: each ending on-hand = BOH + SI \u2212 ST. WOI in red is below the ${state.floor}-week customer floor.`);
  } catch (e) {
    $("sc-breakdown").innerHTML = `<p class="tag bad">${esc(e.message)}</p>`;
    lastRows = [];
  }
}

function exportCsv() {
  if (!lastRows.length) return;
  const lines = [lastCols.map(([, l]) => `"${l}"`).join(",")].concat(
    lastRows.map((r) => lastCols.map(([k]) => (r[k] == null ? "" : typeof r[k] === "number" ? r[k] : `"${String(r[k]).replace(/"/g, '""')}"`)).join(",")));
  const blob = new Blob([lines.join("\n")], { type: "text/csv" });
  const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(blob), download: `plan_breakdown_${state.selected}_${state.view}.csv` });
  a.click();
  URL.revokeObjectURL(a.href);
}
