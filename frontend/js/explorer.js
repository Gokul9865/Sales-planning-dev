// Synthetic Data Explorer: summary, paginated table browser, charts and FK relationships.
// Everything is fetched from /api/data/* (server-side pagination; nothing hardcoded).
import { api, esc, fmt, renderTable } from "./api.js";
import { groupedBars, horizontalBars } from "./charts.js";

const $ = (id) => document.getElementById(id);
const state = { table: null, page: 1, pageSize: 50, sort: null, order: "asc", filterCol: "", filterVal: "", total: 0 };
let dims = null, loaded = false;

export async function initExplorer() {
  if (loaded) return;
  loaded = true;
  document.querySelectorAll(".tab").forEach((t) => (t.onclick = () => showTab(t.dataset.tab)));
  $("filter-apply").onclick = () => { state.filterCol = $("filter-col").value; state.filterVal = $("filter-val").value; state.page = 1; loadRecords(); };
  $("filter-clear").onclick = () => { state.filterVal = ""; $("filter-val").value = ""; state.page = 1; loadRecords(); };
  $("page-prev").onclick = () => { if (state.page > 1) { state.page--; loadRecords(); } };
  $("page-next").onclick = () => { if (state.page * state.pageSize < state.total) { state.page++; loadRecords(); } };
  await Promise.all([loadSummary(), loadTableList()]);
}

function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  ["tables", "charts", "relationships"].forEach((n) => $("tab-" + n).classList.toggle("hidden", n !== name));
  if (name === "charts") initCharts();
  if (name === "relationships") loadRelationships();
}

async function loadSummary() {
  const s = await api("/api/data/summary");
  const cards = [["Tables", s.tables], ["Total records", s.total_records.toLocaleString()], ["Fiscal quarters", s.fiscal_quarters.length],
    ["Regions", s.regions], ["Customers", s.customers], ["Products", s.products], ["Baseline versions", s.baseline_versions],
    ["Scenarios", s.scenarios], ["Optimizer executions", s.executions]];
  $("summary-cards").innerHTML = cards.map(([l, v]) => `<div class="stat"><div class="v">${esc(v)}</div><div class="l">${esc(l)}</div></div>`).join("")
    + `<div class="stat"><div class="l">Quarters</div><div style="font-size:12px">${s.fiscal_quarters.map(esc).join(", ")}</div></div>`;
}

async function loadTableList() {
  const tables = await api("/api/data/tables");
  const groups = {};
  tables.forEach((t) => (groups[t.group] = groups[t.group] || []).push(t));
  $("table-list").innerHTML = Object.entries(groups).map(([g, ts]) => `<h3>${esc(g)}</h3><ul class="list">${ts.map((t) =>
    `<li data-t="${t.table}" title="${esc((t.description_lines || []).join("\n"))}"><span class="title">${esc(t.table)}</span><span class="sub">${t.rows.toLocaleString()}</span></li>`).join("")}</ul>`).join("");
  $("table-list").querySelectorAll("li[data-t]").forEach((li) => (li.onclick = () => selectTable(li.dataset.t)));
  selectTable("FACT_BASELINE_PLANNING");
}

async function selectTable(name) {
  Object.assign(state, { table: name, page: 1, sort: null, order: "asc", filterCol: "", filterVal: "" });
  $("filter-val").value = "";
  $("table-list").querySelectorAll("li").forEach((li) => li.classList.toggle("active", li.dataset.t === name));
  const meta = await api(`/api/data/tables/${name}/metadata`);
  $("filter-col").innerHTML = meta.columns.map((c) => `<option>${esc(c.name)}</option>`).join("");
  $("table-meta").innerHTML = `<h3 style="margin-top:0">${esc(meta.table)} \u00b7 ${meta.rows.toLocaleString()} rows</h3>` +
    ((meta.description_lines || []).length ? `<p class="table-desc">${meta.description_lines.map(esc).join("<br>")}</p>` : "") + renderTable(
    meta.columns.map((c) => ({ column: c.name, type: c.type, key: c.primary_key ? "PK" : "", references: c.foreign_keys.join(", "), nullable: c.nullable ? "yes" : "no" })),
    { totalKey: "none" });
  loadRecords();
}

async function loadRecords() {
  const q = new URLSearchParams({ page: state.page, page_size: state.pageSize, order: state.order });
  if (state.sort) q.set("sort", state.sort);
  if (state.filterCol && state.filterVal) { q.set("filter_column", state.filterCol); q.set("filter_value", state.filterVal); }
  try {
    const r = await api(`/api/data/tables/${state.table}/records?${q}`);
    state.total = r.total;
    $("page-info").textContent = `Page ${r.page} of ${Math.max(1, Math.ceil(r.total / r.page_size))} \u00b7 ${r.total.toLocaleString()} rows`;
    $("table-records").innerHTML = renderTable(r.rows.map((row) => Object.fromEntries(Object.entries(row).map(([k, v]) => [k, typeof v === "number" ? v : v]))), { totalKey: "none" });
    $("table-records").querySelectorAll("th").forEach((th) => (th.onclick = () => {
      const col = th.textContent;
      state.order = state.sort === col && state.order === "asc" ? "desc" : "asc";
      state.sort = col; loadRecords();
    }));
  } catch (e) {
    $("table-records").innerHTML = `<p class="tag bad">${esc(e.message)}</p>`;
  }
}

async function loadRelationships() {
  const rels = await api("/api/data/relationships");
  $("relationships").innerHTML = renderTable(rels, { totalKey: "none" });
}

// ------------------------------------------------------------------ charts
async function initCharts() {
  if (!dims) {
    dims = await api("/api/data/dimensions");
    const sc = await api("/api/data/scenarios");
    dims.executions = sc.executions;
    const opt = (rows, v, l) => rows.map((r) => `<option value="${r[v]}">${esc(l(r))}</option>`).join("");
    $("chart-filters").innerHTML = `
      <label>Baseline version<select id="f-bv">${opt(dims.baseline_versions, "baseline_version_id", (r) => `${r.baseline_name} (${r.baseline_status})`)}</select></label>
      <label>Planning year<select id="f-year"><option value="">All 6 quarters</option><option value="FY27">FY27</option><option value="FY26">FY26</option></select></label>
      <label>Quarter<select id="f-q"><option value="">All</option>${opt(dims.fiscal_quarters, "quarter_key", (r) => r.quarter_name)}</select></label>
      <label>Region<select id="f-r"><option value="">All</option>${opt(dims.regions, "region_key", (r) => r.region_name)}</select></label>
      <label>Customer<select id="f-c"><option value="">All</option>${opt(dims.customers.filter((c) => c.customer_key > 0), "customer_key", (r) => r.customer_name)}</select></label>
      <label>Product<select id="f-p"><option value="">All</option>${opt(dims.products.filter((p) => p.product_key > 0), "product_key", (r) => r.product_name)}</select></label>
      <label>Scenario execution<select id="f-e">${opt(dims.executions.filter((e) => e.execution_status === "COMPLETED").reverse(), "execution_id", (r) => `Run ${r.execution_id} \u00b7 scenario ${r.scenario_id} v${r.scenario_version}`)}</select></label>`;
    $("f-bv").value = dims.baseline_versions.find((b) => b.baseline_status === "ACTIVE")?.baseline_version_id;
    $("chart-filters").querySelectorAll("select").forEach((s) => (s.onchange = drawCharts));
  }
  drawCharts();
}

function filterParams() {
  const p = new URLSearchParams();
  const v = (id) => $(id).value;
  if (v("f-bv")) p.set("baseline_version_id", v("f-bv"));
  if (v("f-q")) p.set("quarters", v("f-q")); else if (v("f-year")) p.set("fiscal_year", v("f-year"));
  if (v("f-r")) p.set("region_keys", v("f-r"));
  if (v("f-c")) p.set("customer_keys", v("f-c"));
  if (v("f-p")) p.set("product_keys", v("f-p"));
  return p;
}

async function drawCharts() {
  const base = filterParams();
  const get = (g) => api(`/api/data/baseline?${new URLSearchParams([...base, ["group_by", g]])}`);
  const exec = $("f-e").value;
  const resParams = new URLSearchParams([["execution_id", exec], ["group_by", "region"]]);
  ["f-q", "f-r", "f-c", "f-p"].forEach((id, i) => { const v = $(id).value; if (v) resParams.set(["quarters", "region_keys", "customer_keys", "product_keys"][i], v); });
  const [byQ, byR, byC, res, sc] = await Promise.all([get("quarter"), get("region"), get("customer"),
    exec ? api(`/api/data/results?${resParams}`) : null, api("/api/data/summary")]);
  const noTotal = (rows) => rows.filter((r) => r.group !== "Total");
  const qs = noTotal(byQ.rows);
  $("charts").innerHTML = ["c1", "c2", "c3", "c4", "c5", "c6"].map((id) => `<div class="chart" id="${id}"></div>`).join("");
  groupedBars($("c1"), { title: "Baseline SI vs ST volume by quarter", note: byQ.source, labels: qs.map((r) => r.group),
    series: [{ name: "SI (sell-in)", values: qs.map((r) => r.SI_QTY) }, { name: "ST (sell-through)", values: qs.map((r) => r.ST_QTY) }, { name: "SO (sell-out)", values: qs.map((r) => r.SO_QTY) }], format: fmt.units });
  groupedBars($("c2"), { title: "Baseline ending inventory (EOH) by quarter",
    note: "WOI per quarter: " + qs.map((r) => `${r.group} ${fmt.weeks(r.WOI)} wk`).join(" \u00b7 "), labels: qs.map((r) => r.group),
    series: [{ name: "EOH", values: qs.map((r) => r.EOH) }], format: fmt.units });
  horizontalBars($("c3"), { title: "Regional SI distribution", note: `${byR.period} \u00b7 share recalculated at this scope`,
    rows: noTotal(byR.rows).map((r) => ({ label: r.group, value: r.SI_QTY, extra: fmt.pct(r.SI_SHARE) })), format: fmt.units });
  horizontalBars($("c4"), { title: "Customer SI distribution", note: byC.period,
    rows: noTotal(byC.rows).map((r) => ({ label: r.group, value: r.SI_QTY, extra: `GM ${fmt.pct(r.GM_PCT)}` })), format: fmt.units, color: "#14234b" });
  if (res) {
    const rr = noTotal(res.rows);
    groupedBars($("c5"), { title: "Baseline vs optimized SI by region", note: res.source, labels: rr.map((r) => r.group),
      series: [{ name: "Baseline", values: rr.map((r) => r.baseline_SI_QTY), color: "#9aa6bd" }, { name: "Optimized", values: rr.map((r) => r.plan_SI_QTY) }], format: fmt.units });
  } else $("c5").innerHTML = `<h4>Baseline vs optimized</h4><p class="muted">No completed execution.</p>`;
  const st = Object.entries(sc.execution_status);
  horizontalBars($("c6"), { title: "Optimizer execution status", note: "All scenarios", rows: st.map(([k, v]) => ({ label: k, value: v })), format: (v) => String(v ?? 0), color: "#d98c2b" });
}
