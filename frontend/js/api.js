// Thin fetch wrapper + shared formatting helpers. All data comes from the backend APIs.

export async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : res.statusText;
    throw new Error(`${res.status}: ${detail}`);
  }
  return data;
}

export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

export const fmt = {
  units: (v) => (v == null ? "\u2014" : Math.abs(v) >= 10000 ? `${(v / 1000).toLocaleString(undefined, { maximumFractionDigits: 0 })}K` : Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 })),
  money: (v) => (v == null ? "\u2014" : Math.abs(v) >= 1e9 ? `$${(v / 1e9).toFixed(2)}B` : Math.abs(v) >= 1e6 ? `$${(v / 1e6).toFixed(1)}M` : `$${Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}`),
  pct: (v) => (v == null ? "\u2014" : `${Number(v).toFixed(1)}%`),
  weeks: (v) => (v == null ? "\u2014" : `${Number(v).toFixed(1)}`),
  num: (v) => (v == null ? "\u2014" : typeof v === "number" ? v.toLocaleString(undefined, { maximumFractionDigits: 4 }) : esc(v)),
};

// Column -> formatter for metric tables returned by the query service.
export function metricFormatter(col) {
  if (/delta_pct/.test(col)) return fmt.pct;          // before the _QTY test: "delta_pct_SI_QTY" is a %, not units
  if (/(^|_)(SI|ST|SO)_QTY$|(^|_)(BOH|EOH)$/.test(col)) return fmt.units;
  if (/REVENUE|FUNDING|COGS/.test(col)) return fmt.money;
  if (/GM_PCT|SHARE|delta_pct/.test(col)) return fmt.pct;
  if (/WOI/.test(col)) return fmt.weeks;
  return fmt.num;
}

// Minimal "markdown": escape, then turn "- " lines into lists and newlines into paragraphs.
export function renderText(text) {
  const lines = esc(text).split("\n");
  let html = "", inList = false;
  for (const line of lines) {
    const m = line.match(/^\s*-\s+(.*)/);
    if (m) { if (!inList) { html += "<ul>"; inList = true; } html += `<li>${m[1]}</li>`; continue; }
    if (inList) { html += "</ul>"; inList = false; }
    if (line.trim()) html += `<p>${line}</p>`;
  }
  return html + (inList ? "</ul>" : "");
}

// Generic table renderer for arrays of row objects.
export function renderTable(rows, { columns, labels = {}, totalKey = "group" } = {}) {
  if (!rows || !rows.length) return `<p class="muted">No rows.</p>`;
  const cols = columns || Object.keys(rows[0]);
  const head = cols.map((c) => `<th>${esc(labels[c] || c)}</th>`).join("");
  const body = rows.map((r) => {
    const cls = r[totalKey] === "Total" ? "total" : "";
    const tds = cols.map((c) => {
      const v = r[c];
      const f = metricFormatter(c);
      const signCls = c.startsWith("delta") && typeof v === "number" ? (v > 0 ? "pos" : v < 0 ? "neg" : "") : "";
      return `<td class="${signCls}">${typeof v === "number" ? f(v) : esc(v ?? "\u2014")}</td>`;
    }).join("");
    return `<tr class="${cls}">${tds}</tr>`;
  }).join("");
  return `<div class="scroll-x"><table class="grid"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
