// Entry point: hash router between the chat, scenarios and data explorer views, plus system badges.
import { api, esc } from "./api.js";
import { initChat } from "./chat.js";
import { initExplorer } from "./explorer.js";
import { initScenarios } from "./scenarios.js";

const VIEWS = ["chat", "scenarios", "explorer"];

async function route() {
  const view = VIEWS.includes(location.hash.slice(1)) ? location.hash.slice(1) : "chat";
  VIEWS.forEach((v) => document.getElementById(`view-${v}`).classList.toggle("hidden", v !== view));
  document.querySelectorAll(".nav-link").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
  if (view === "explorer") await initExplorer();
  if (view === "scenarios") await initScenarios();
}

async function badges() {
  try {
    const s = await api("/api/system");
    document.getElementById("system-badges").innerHTML =
      [`LLM: ${s.llm_provider}`, `Optimizer: ${s.optimizer}`, s.synthetic_data ? "Synthetic data" : ""]
        .filter(Boolean).map((b) => `<span class="badge">${esc(b)}</span>`).join("");
  } catch { /* badges are informational only */ }
}

window.addEventListener("hashchange", route);
badges();
initChat();
route();
