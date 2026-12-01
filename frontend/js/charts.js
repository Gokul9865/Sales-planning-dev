// Dependency-free SVG bar charts (vertical grouped bars and horizontal bars).
import { esc } from "./api.js";

const PALETTE = ["#0f7c8c", "#14234b", "#d98c2b", "#7a5fb5", "#2f9e5b", "#c0392b"];

export function groupedBars(el, { title, note, labels, series, format }) {
  const W = 560, H = 260, pad = { l: 64, r: 10, t: 10, b: 46 };
  const max = Math.max(1, ...series.flatMap((s) => s.values.map((v) => v || 0)));
  const cw = (W - pad.l - pad.r) / Math.max(labels.length, 1);
  const bw = Math.min(28, (cw * 0.8) / series.length);
  let bars = "";
  labels.forEach((lab, i) => {
    series.forEach((s, j) => {
      const v = s.values[i] || 0;
      const h = (v / max) * (H - pad.t - pad.b);
      const x = pad.l + i * cw + (cw - bw * series.length) / 2 + j * bw;
      bars += `<rect x="${x}" y="${H - pad.b - h}" width="${bw - 2}" height="${h}" fill="${s.color || PALETTE[j]}"><title>${esc(lab)} \u00b7 ${esc(s.name)}: ${format(v)}</title></rect>`;
    });
    bars += `<text x="${pad.l + i * cw + cw / 2}" y="${H - pad.b + 14}" font-size="10" text-anchor="middle" fill="#6b7486">${esc(lab.length > 14 ? lab.slice(0, 13) + "\u2026" : lab)}</text>`;
  });
  let axis = "";
  for (let k = 0; k <= 4; k++) {
    const v = (max * k) / 4, y = H - pad.b - (k / 4) * (H - pad.t - pad.b);
    axis += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${y}" y2="${y}" stroke="#eef1f6"/><text x="${pad.l - 6}" y="${y + 3}" font-size="10" text-anchor="end" fill="#6b7486">${format(v)}</text>`;
  }
  const legend = series.map((s, j) => `<span><i style="background:${s.color || PALETTE[j]}"></i>${esc(s.name)}</span>`).join("");
  el.innerHTML = `<h4>${esc(title)}</h4>${note ? `<div class="note">${esc(note)}</div>` : ""}
    <svg viewBox="0 0 ${W} ${H}" width="100%">${axis}${bars}</svg><div class="legend">${legend}</div>`;
}

export function horizontalBars(el, { title, note, rows, format, color = PALETTE[0] }) {
  const W = 560, rowH = 22, pad = { l: 150, r: 70 };
  const H = rows.length * rowH + 10;
  const max = Math.max(1, ...rows.map((r) => r.value || 0));
  const bars = rows.map((r, i) => {
    const w = ((r.value || 0) / max) * (W - pad.l - pad.r);
    const y = 5 + i * rowH;
    return `<text x="${pad.l - 8}" y="${y + 14}" font-size="11" text-anchor="end" fill="#1b2333">${esc(r.label)}</text>
      <rect x="${pad.l}" y="${y + 3}" width="${w}" height="${rowH - 8}" rx="3" fill="${color}"><title>${esc(r.label)}: ${format(r.value)}</title></rect>
      <text x="${pad.l + w + 6}" y="${y + 14}" font-size="11" fill="#6b7486">${format(r.value)}${r.extra ? " \u00b7 " + esc(r.extra) : ""}</text>`;
  }).join("");
  el.innerHTML = `<h4>${esc(title)}</h4>${note ? `<div class="note">${esc(note)}</div>` : ""}<svg viewBox="0 0 ${W} ${H}" width="100%">${bars}</svg>`;
}
