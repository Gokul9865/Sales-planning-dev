"""
LangGraph workflow nodes (multi-agent orchestration).

  load_session -> route [Supervisor]
     CREATE / MODIFY  -> extract_parameters [Scenario Parameter agent] -> apply_changes (tool)
                         -> check_scenario [Requirements Checker] -> clarify [Clarifier] | explain_conflicts
                                                                    | prepare_preview [Planning Context]
     EXECUTE          -> prepare_preview
     CONFIRM          -> do_confirmed -> optimizer adapter -> explain_outcome [Result / Infeasibility explainer]
     DATA_QA          -> data_qa [Data Analyst -> Python sandbox -> Data Q&A]   (future: Fabric Data Agent)
     RESULT_QA / COMPARE / APPROVE / SWITCH / SHOW / LIST / HELP / CANCEL
  every branch -> finalize (persist reply, agent trace, session state) -> END or await_user (interrupt)

When a node needs the user (clarification / confirmation) it sets `pending`;
finalize routes to await_user, which pauses with interrupt(). The next message
resumes the SAME checkpointed run with the pending context intact.

LLM agents only route / extract / phrase / explain / write analysis code.
Validation, context retrieval, rule resolution, persistence and execution are
deterministic. Execution needs confirmation of the exact version (params hash).
Every step appends to `trace` (agent, LLM or tool, model, ms) for the UI.
"""
from __future__ import annotations

import difflib
import json
import re
import time
from typing import Any, TypedDict

from langgraph.graph import END
from langgraph.types import Command, interrupt

from app.agents import clarifier, infeasibility, parameter_extractor, result_explainer, scripted_nlu, supervisor
from app.context.fabric_adapter import QuerySpec, RetrievalPlan
from app.context.query_service import QueryError
from app.core.formatting import units
from app.domain.models import ParameterChange
from app.domain.request import build_request
from app.domain.validation import consistency_errors, validate_scenario
from app.llm.client import LLMError
from app.persistence.db import session_scope
from app.persistence.models import ScenarioExecutionLog
from app.scenario.changes import apply_changes, normalise_year
from app.scenario.service import LOCKED_STATUSES, STATUS_LABEL, name_suggestions


class GraphState(TypedDict, total=False):
    session_id: int
    user_id: str
    user_message: str
    history: list
    scenarios: list
    active_scenario_id: int | None
    active_scenario: dict | None
    last_execution_id: int | None
    pending: dict | None          # what we are waiting for (survives the pause)
    route: dict | None            # supervisor output (+ extracted changes)
    clarify: dict | None          # what the clarifier should ask
    outcome: dict | None          # optimizer execution outcome
    reply: str
    cards: list
    status: str                   # ok | awaiting_clarification | awaiting_confirmation | error
    workflow_stage: str
    pending_inputs: list
    trace: list                   # agents / tools engaged in this turn
    edit_mode: dict               # scenario_id -> "MODIFY": user chose to edit it in this chat


INTENT_NODE = {
    "CREATE_SCENARIO": "extract_parameters", "MODIFY_SCENARIO": "extract_parameters",
    "EXECUTE_SCENARIO": "prepare_preview", "DATA_QA": "data_qa", "RESULT_QA": "result_qa",
    "COMPARE_SCENARIOS": "compare", "APPROVE_SCENARIO": "request_approval", "SWITCH_SCENARIO": "switch_scenario",
    "SHOW_SCENARIO": "show_scenario", "LIST_SCENARIOS": "list_scenarios", "HELP": "help", "CANCEL": "cancel",
    "CONFIRM": "do_confirmed",
}
BASELINE_OPTION = "Baseline - start a new scenario from the baseline"
EDITABLE = ("MODIFY", "CREATED")
# "How did this distribution happen?", "explain the allocation", "how was this calculated?"
METHOD_RE = re.compile(r"\bhow\b.{0,40}\b(distribut|allocat|split|spread|calculat|comput|optimi[sz]|arriv|derived?|came)"
                       r"|\b(explain|show|walk)\b.{0,30}\b(distribution|allocation|calculation|math|logic|method|working)", re.I)   # edit_mode values: chosen to modify, or created in this chat
# Breakdown named in a results question, when the Supervisor gave no group_by_hint (first match wins).
GROUP_WORDS = [("customer", re.compile(r"\bcustomers?\b|\bcustomer[- ]level\b|\baccounts?\b", re.I)),
               ("distributor", re.compile(r"\bdistributors?\b|\bpartners?\b", re.I)),
               ("product", re.compile(r"\bproducts?\b|\bsku", re.I)),
               ("brand", re.compile(r"\bbrands?\b", re.I)),
               ("quarter", re.compile(r"\bquarters?\b|\bq[1-4]\b|\bquarterly\b", re.I)),
               ("region", re.compile(r"\bregions?\b|\bregional\b", re.I))]
# Questions that can be asked in the middle of a scenario conversation without losing the open question.
SIDE_INTENTS = {"DATA_QA", "LIST_SCENARIOS", "HELP", "SHOW_SCENARIO", "RESULT_QA", "COMPARE_SCENARIOS"}
# "name this scenario as X", "call it X", "name: X"
NAME_RE = re.compile(r"\b(?:name|call|title)d?\s+(?:(?:this|the|that)\s+(?:new\s+)?scenario|it|this|that)?\s*"
                     r"(?:as|to|:)?\s*[\"'“]?(?P<n>[^\"'”\n]{2,150}?)[\"'”]?\s*[.!]?\s*$", re.I)
START_OVER_RE = re.compile(r"\b(start (over|again|fresh)|from scratch|new (chat|session)|discard|scrap|reset|"
                           r"close (the|this) (session|chat))\b", re.I)
METRIC_WORDS = [(r"\b(st|sell[- ]?through)\s+revenue\b", "ST_REVENUE"), (r"\b(si|sell[- ]?in)\s+revenue\b", "SI_REVENUE"),
                (r"\b(st|sell[- ]?through)\b", "ST_QTY"), (r"\b(si|sell[- ]?in)\b", "SI_QTY")]


def name_from(msg: str) -> str | None:
    m = NAME_RE.search(msg or "")
    return m.group("n").strip().strip(".,;") if m else None


def rule_change(rule, field: str = "ADD_RULE", metric: str | None = None) -> dict:
    """A stored Rule as a ParameterChange dict (names, not keys), optionally with another metric."""
    sc = rule.scope
    return {"field": field, "metric": metric or rule.metric, "operator": rule.operator, "value": rule.value,
            "basis": rule.basis, "quarters": [str(q) for q in rule.quarters] if rule.quarters else None,
            "scope": {"regions": [m.name for m in sc.regions], "customers": [m.name for m in sc.customers],
                      "products": [m.name for m in sc.products], "brands": list(sc.brands)}}


HELP_TEXT = ("I can help you plan FY27 sales. Try:\n"
             "- \"Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline\"\n"
             "- \"Increase FY27 ST revenue by 12% for Lenovo and Dell across all regions\"\n"
             "- \"Create a FY27 scenario to maximize gross margin\"\n"
             "- \"Open FY27 Margin Focus\" then \"Increase gross margin by 20% for Ryzen 7 D770 with a maximum limit of 20%\"\n"
             "- \"What is the FY27 sell-in by region?\"  - \"Compare Water Level Plan and Best Case for APeJ Lenovo\"\n"
             "- \"Run it\", \"Why did EMEA go up?\", \"Approve this scenario\"")


class Nodes:
    def __init__(self, services):
        self.s = services

    # ------------------------------------------------------------------ helpers
    def _step(self, state, agent: str, kind: str, started: float, detail: str = "") -> list:
        """Appends one agent/tool step to the turn's trace (returned as an update)."""
        entry = {"agent": agent, "kind": kind, "ms": int((time.perf_counter() - started) * 1000), "detail": detail[:160]}
        if kind == "LLM":
            entry["model"] = getattr(self.s.llm, "last_model", None)
        return list(state.get("trace") or []) + [entry]

    def _resolve_ref(self, ref: dict | None, scenarios: list[dict]) -> tuple[int | None, list[str]]:
        if not ref:
            return None, []
        ids = {s["scenario_id"] for s in scenarios}
        if ref.get("scenario_id") in ids:
            return ref["scenario_id"], []
        name = (ref.get("name") or "").lower()
        if not name:
            return None, []
        hits = [s for s in scenarios if name in s["name"].lower()]
        if len(hits) == 1:
            return hits[0]["scenario_id"], []
        close = difflib.get_close_matches(name, [s["name"].lower() for s in scenarios], n=4, cutoff=0.4)
        return None, [s["name"] for s in scenarios if s["name"].lower() in close] or [s["name"] for s in hits]

    def _scenario_options(self, scenarios):
        return [f"{s['scenario_id']} - {s['name']} ({s['status']})" for s in scenarios[-20:]
                if s["status"] != "ARCHIVED"]

    def _target_id(self, state) -> int | None:
        sid, _ = self._resolve_ref((state.get("route") or {}).get("scenario_ref"), state.get("scenarios") or [])
        return sid or state.get("active_scenario_id")

    def _load(self, sid):
        with session_scope() as db:
            return self.s.scenarios.load_state(db, sid)

    def _baseline_si(self, st) -> float | None:
        if not st or not st.baseline_version_id or not st.horizon:
            return None
        with session_scope() as db:
            return self.s.execution.start_si_total(db, st)   # baseline, or the starting-point run

    def _ask_scenario(self, state, resume_route: dict, question: str | None = None) -> Command:
        options = self._scenario_options(state.get("scenarios") or [])
        if resume_route.get("intent") in ("MODIFY_SCENARIO", "CREATE_SCENARIO"):
            options = [BASELINE_OPTION] + options
            if question is None:
                question = ("Which scenario should I apply this to?\n- " + BASELINE_OPTION + "\n- "
                            + "\n- ".join(options[1:]) + "\nGive a name or number. Choosing an existing scenario lets "
                            "you modify it, or create a new scenario that starts from its results.")
        return Command(goto="clarify", update={"clarify": {"missing": {
            "field": "SCENARIO_REF", "reason": "No scenario selected", "options": options},
            "resume_route": resume_route, "question": question}})

    def _fail(self, message: str) -> Command:
        return Command(goto="finalize", update={"reply": message, "status": "error"})

    def _ask_edit_or_copy(self, state, st, route: dict | None, extra: str = "") -> Command:
        """Final / completed scenarios can only be used as the basis of a NEW scenario.
        Editable ones: ask once per chat whether to modify them or create a new scenario from them."""
        locked = st.status in LOCKED_STATUSES
        if locked:
            q = (f"'{st.name}' is {STATUS_LABEL.get(st.status, st.status)} and can't be modified. Shall I create a new "
                 f"scenario that starts from its results{' with this change' if route else ''}? (create new / cancel)")
            options = ["Create a new scenario from it", "Cancel"]
        else:
            q = (f"Do you want to modify '{st.name}' itself, or create a new scenario that starts from its results"
                 f"{' with this change' if route else ''}? (modify / create new)")
            options = ["Modify this scenario", "Create a new scenario from it"]
        return Command(goto="finalize", update={
            "reply": (extra + "\n" if extra else "") + q, "active_scenario_id": st.scenario_id,
            "status": "awaiting_clarification", "workflow_stage": "AWAITING_CHOICE",
            "pending": {"kind": "CHOICE", "action": "EDIT_OR_COPY", "scenario_id": st.scenario_id, "locked": locked,
                        "question": q, "options": options, "resume_route": route}})

    @staticmethod
    def _chosen_name(msg: str, suggestions: list[str]) -> str | None:
        """Name from the answer to the naming question: a suggestion number / 'the first one' /
        'yes', or the user's own text. None when the message is something else (e.g. a question)."""
        m = msg.strip()
        low = scripted_nlu.norm(m)
        pick = re.fullmatch(r"(?:option\s*|suggestion\s*|number\s*|#)?([1-9])", low)
        if pick and int(pick.group(1)) <= len(suggestions):
            return suggestions[int(pick.group(1)) - 1]
        for word, i in (("first", 0), ("1st", 0), ("second", 1), ("2nd", 1), ("third", 2), ("3rd", 2)):
            if re.search(rf"\b{word}\b", low) and len(low.split()) <= 6 and i < len(suggestions):
                return suggestions[i]
        if suggestions and len(low.split()) <= 5 and re.match(
                r"^(yes|ok|okay|sure|fine|good|go with (it|that|the suggestion)|use (it|that|the suggestion)|"
                r"that('?s| is) fine|sounds good)\b", low):
            return suggestions[0]
        explicit = name_from(m)
        if explicit:
            return explicit[:150]
        if m.endswith("?") or len(m.split()) > 10:
            return None
        return m.strip("\"'“” ").rstrip(".")[:150] or None

    def _entity_answer(self, msg: str, options: list[str]) -> list[tuple[str, str]]:
        """Answer to 'which X did you mean?': one name, several names, 'all three' / 'all of them'
        (= every option offered), or a family ('all brands starting with Ryzen'). Returns (level, name)."""
        meta = self.s.meta()
        out: list[tuple[str, str]] = []

        def add(level, name):
            if (level, name) not in out:
                out.append((level, name))

        whole = meta.family(msg)
        if whole:
            for n in whole[1]:
                add(whole[0], n)
            return out
        for part in re.split(r",|;|\band\b|\bplus\b|&", msg, flags=re.I):
            p = part.strip()
            if not p:
                continue
            if re.search(r"\b(all|both|every|each|three|four|them)\b", p, re.I) and options and not meta.family(p):
                for n in options:
                    r = meta.resolve(n)
                    if r.scope is not None and r.scope.level != "AMD_TOTAL":
                        add(r.scope.level, r.scope.name)
                continue
            fam = meta.family(p)
            if fam:
                for n in fam[1]:
                    add(fam[0], n)
                continue
            r = meta.resolve(p)
            if r.scope is not None and r.scope.level != "AMD_TOTAL":
                add(r.scope.level, r.scope.name)
        return out

    def _fix_rules(self, state, pending: dict, msg: str) -> Command | None:
        """Deterministic recovery after a validation error. None = let the agents interpret the message
        (the extractor receives the problem rules and replaces them)."""
        sid = pending.get("scenario_id")
        st = self._load(sid) if sid else None
        if st is None:
            return None
        low = scripted_nlu.norm(msg)
        bad = [st.rules[i] for i in pending.get("rule_idx") or [] if i < len(st.rules)]
        if START_OVER_RE.search(low):
            with session_scope() as db:
                if pending.get("created_here"):
                    self.s.scenarios.set_status(db, sid, "ARCHIVED")
                    text = (f"Discarded the draft '{st.name}' (scenario {sid}); nothing was run. Tell me what you'd like "
                            "to plan, or open a new chat with the New chat button.")
                else:
                    st.rules = [r for r in st.rules if r not in bad]
                    st.status = "DRAFT"
                    self.s.scenarios.save(db, st, state["user_id"])
                    text = (f"Removed the rule(s) that couldn't run from '{st.name}'; its other settings are unchanged and "
                            "nothing was run. Tell me what you'd like to do next, or open a new chat with the New chat button.")
            return Command(goto="finalize", update={"pending": None, "reply": text, "active_scenario_id": None,
                                                    "workflow_stage": "IDLE"})
        if not bad:
            return None
        new_metric = next((code for pat, code in METRIC_WORDS if re.search(pat, low)), None)
        changes = None
        if re.search(r"\b(remove|delete|drop|skip|ignore)\b", low) and not new_metric:
            changes = [rule_change(r, "REMOVE_RULE") for r in bad]
        elif new_metric and re.search(r"\b(change|switch|make|use|convert|replace|instead|with|to)\b", low) and \
                not re.search(r"\d", low):
            # "change this to ST": same rule (value, scope, quarters), other metric - the old rule is replaced
            changes = [c for r in bad for c in (rule_change(r, "REMOVE_RULE"), rule_change(r, metric=new_metric))]
        if changes is None:
            return None
        route = {"intent": "MODIFY_SCENARIO", "scenario_ref": {"scenario_id": sid}, "changes": changes}
        return Command(goto="apply_changes", update={"route": route, "pending": None,
                                                     "trace": [{"agent": "Supervisor", "kind": "tool", "ms": 0,
                                                                "detail": "fix rule (rule)"}]})

    # ------------------------------------------------------------------ load & route
    def load_session(self, state: GraphState) -> dict:
        sid = state["session_id"]
        with session_scope() as db:
            sess = self.s.sessions.get(db, sid)
            if sess is None:
                raise ValueError(f"Session {sid} not found")
            active_id = sess["active_scenario_id"]
            st = self.s.scenarios.load_state(db, active_id) if active_id else None
            has_runs = bool(st and self.s.execution.latest_completed(db, active_id))
            scenarios = self.s.scenarios.list(db)
            history = self.s.sessions.messages(db, sid, limit=8)
        # A pending question about a scenario that was deleted meanwhile (dashboard) is dropped.
        pending = state.get("pending") or {}
        stale = pending.get("scenario_id") and pending["scenario_id"] not in {s["scenario_id"] for s in scenarios}
        return {**({"pending": None} if stale else {}), "active_scenario_id": active_id,
                "active_scenario": {**st.summary(), "has_runs": has_runs} if st else None,
                "scenarios": [{k: s[k] for k in ("scenario_id", "name", "type", "status", "version")} for s in scenarios],
                "history": [{"role": m["role"], "content": m["content"][:400]} for m in history[:-1]],
                "last_execution_id": sess["last_execution_id"], "reply": "", "cards": [], "status": "ok",
                "route": None, "clarify": None, "outcome": None, "trace": [],
                "workflow_stage": sess["workflow_stage"] or "IDLE", "pending_inputs": sess["pending_inputs"]}

    def route(self, state: GraphState) -> Command:
        pending = state.get("pending") or {}
        msg = state["user_message"]
        meta = self.s.meta()
        scenarios = state.get("scenarios") or []

        # Deterministic shortcuts for structured clarification answers.
        if pending.get("kind") == "CLARIFICATION" and pending.get("field") == "SCENARIO_REF":
            resume = dict(pending["resume_route"])
            low = msg.lower()
            name = name_from(msg)
            if name:   # "..., name this scenario as change in Q1" - never lose a name given in the answer
                resume["scenario_name"] = name
            refs = scripted_nlu.scenario_refs(re.sub(r"\b(name|call)d?\b.*$", "", low), scenarios)
            ref_id, _ = self._resolve_ref(refs[0], scenarios) if refs else (None, [])
            wants_new = re.search(r"\b(new|create|fresh|copy|based on)\b", low)
            if resume.get("intent") in ("MODIFY_SCENARIO", "CREATE_SCENARIO"):
                if ref_id and wants_new:
                    # "create a new one from Water Level Plan": new scenario starting from its results
                    return Command(goto="do_confirmed", update={"pending": {
                        "kind": "CONFIRMATION", "action": "CLONE_AND_APPLY", "scenario_id": ref_id,
                        "resume_route": {**resume, "intent": "MODIFY_SCENARIO"}}})
                if re.search(r"\bbaseline\b", low) or (wants_new and not ref_id):
                    # baseline / "new scenario": create one for the pending change, from the baseline
                    route = {**resume, "intent": "CREATE_SCENARIO", "scenario_ref": None}
                    nxt = "apply_changes" if route.get("changes") is not None else "extract_parameters"
                    return Command(goto=nxt, update={"route": route, "pending": None})
            sid, _ = (ref_id, []) if ref_id else self._resolve_ref({"name": msg.strip()}, scenarios)
            if sid:
                route = {**resume, "scenario_ref": {"scenario_id": sid}}
                nxt = "apply_changes" if route.get("changes") is not None and route["intent"] in (
                    "CREATE_SCENARIO", "MODIFY_SCENARIO") else INTENT_NODE[route["intent"]]
                return Command(goto=nxt, update={"route": route, "pending": None})
            if refs or len(msg.split()) <= 4:    # looks like an id/name but matches nothing: say so, ask again
                return self._ask_scenario(state, pending["resume_route"],
                                          f"I couldn't find a scenario matching '{msg.strip()}'. Which scenario do you "
                                          f"mean? {'; '.join(self._scenario_options(scenarios))}")
        if pending.get("kind") == "CLARIFICATION" and pending.get("field") == "ENTITY":
            picked = self._entity_answer(msg, pending.get("options") or [])
            if picked:
                route = json.loads(json.dumps(pending["resume_route"]))
                dims = {"REGION": "regions", "CUSTOMER": "customers", "PRODUCT": "products", "BRAND": "brands"}
                for ch in route.get("changes") or []:
                    for key in ("scope", "share_of"):
                        sc = ch.get(key) or {}
                        for lst in ("regions", "customers", "products", "brands", "unknown"):
                            if pending["unresolved_text"] in (sc.get(lst) or []):
                                sc[lst].remove(pending["unresolved_text"])
                                for level, name in picked:
                                    if name not in sc.setdefault(dims[level], []):
                                        sc[dims[level]].append(name)
                route["intent"] = "MODIFY_SCENARIO"
                return Command(goto="apply_changes", update={"route": route, "pending": None})

        # "Only some regions (name them)" / "All except some" picked without names: ask for the names.
        if pending.get("kind") == "CLARIFICATION" and pending.get("field") == "TARGET_SCOPE" and \
                re.search(r"\b(only some|all except|except some)\b", msg.lower()) and not meta.find_mentions(msg):
            excl = "except" in msg.lower()
            q = ("Which regions should be held at baseline (excluded)? For example 'Japan and India'." if excl else
                 "Which regions should the plan cover? For example 'North America and India'. You can also limit it to "
                 "customers or brands, e.g. 'Lenovo and Dell, all Ryzen brands'.")
            return Command(goto="finalize", update={
                "reply": q, "status": "awaiting_clarification", "workflow_stage": "COLLECTING_INPUTS",
                "pending": {**pending, "question": q, "options": [r["name"] for r in meta.regions.values()]}})

        # Answer to "what should I call this scenario?" (suggestions offered; the user decides).
        if pending.get("kind") == "CLARIFICATION" and pending.get("field") == "SCENARIO_NAME":
            name = self._chosen_name(msg, pending.get("options") or [])
            if name:
                route = {"intent": "MODIFY_SCENARIO", "scenario_ref": {"scenario_id": pending["scenario_id"]},
                         "changes": [{"field": "SCENARIO_NAME", "value": name}]}
                return Command(goto="apply_changes", update={"route": route, "pending": None})

        # A rule the optimizer can't take: change it, remove it, or start over (never loop on the same error).
        if pending.get("kind") == "CLARIFICATION" and pending.get("field") == "FIX_RULES":
            cmd = self._fix_rules(state, pending, msg)
            if cmd is not None:
                return cmd

        # Answer to "modify this scenario or create a new one from it?" (deterministic).
        if pending.get("action") == "EDIT_OR_COPY":
            m = scripted_nlu.norm(msg)
            sid = pending["scenario_id"]
            copy = re.search(r"\b(new|copy|create|clone|duplicate|separate|2)\b", m) or (
                pending.get("locked") and scripted_nlu.YES.search(m))
            modify = not pending.get("locked") and re.search(
                r"\b(modify|edit|update|change it|this one|same|existing|itself|1)\b|^(yes|ok|okay|sure)\b", m)
            if copy:
                return Command(goto="do_confirmed", update={"pending": {**pending, "kind": "CONFIRMATION",
                                                                        "action": "CLONE_AND_APPLY"}})
            if modify:
                route = pending.get("resume_route")
                edit_mode = {**(state.get("edit_mode") or {}), str(sid): "MODIFY"}
                if route:
                    return Command(goto="apply_changes", update={"pending": None, "edit_mode": edit_mode,
                                                                 "route": {**route, "scenario_ref": {"scenario_id": sid}}})
                st = self._load(sid)
                return Command(goto="finalize", update={"pending": None, "edit_mode": edit_mode, "active_scenario_id": sid,
                                                        "reply": f"OK - changes will be applied to '{st.name}'. What would you like to change?"})
            if scripted_nlu.NO.search(m):
                return Command(goto="cancel", update={"pending": None})

        # A plain yes / no to an open confirmation needs no LLM (faster, and never misrouted).
        if pending.get("kind") == "CONFIRMATION" and len(msg.split()) <= 4:
            m = scripted_nlu.norm(msg)
            plain = None if re.search(r"\b(also|but|exclude|change|increase|reduce|set|add|remove|keep)\b", m) else \
                ("CONFIRM" if scripted_nlu.YES.search(m) else "CANCEL" if scripted_nlu.NO.search(m) else None)
            if plain:
                route = {"intent": plain, "question": msg}
                return Command(goto=INTENT_NODE[plain], update={"route": route, "pending": pending,
                                                                "trace": [{"agent": "Supervisor", "kind": "tool", "ms": 0,
                                                                           "detail": f"{plain.lower()} (rule)"}]})

        # "How did this distribution happen?" about the open scenario's run: answered from the run's facts.
        if (pending.get("kind") != "CLARIFICATION") and (state.get("active_scenario") or {}).get("has_runs") \
                and METHOD_RE.search(msg):
            return Command(goto="result_qa", update={
                "route": {"intent": "RESULT_QA", "question": msg, "method": True}, "pending": pending or None,
                "trace": [{"agent": "Supervisor", "kind": "tool", "ms": 0, "detail": "how-it-was-distributed (rule)"}]})

        payload = {"message": msg, "pending": {k: v for k, v in pending.items() if k != "resume_route"} or None,
                   "active_scenario": state.get("active_scenario"), "scenarios": scenarios,
                   "vocabulary": meta.vocabulary(), "history": state.get("history")}
        t0 = time.perf_counter()
        try:
            out = supervisor.run(self.s.llm, payload)
        except LLMError as exc:
            return self._fail(f"I could not interpret that message ({exc}). Please rephrase.")
        route = out.model_dump()
        intent = route["intent"]
        trace = self._step(state, "Supervisor", "LLM", t0, f"intent {intent}")
        if pending.get("kind") == "CONFIRMATION" and intent == "EXECUTE_SCENARIO":
            intent = route["intent"] = "CONFIRM"          # "go ahead and run it" while a preview is open
        if intent == "CONFIRM":
            # Safety: execution/approval needs an explicit affirmative. A message that states a change
            # ("Keep GM% above 24%") is a modification, whatever the LLM classified it as.
            m = scripted_nlu.norm(msg)
            changes = [c for c in scripted_nlu.parse_changes(m, meta.vocabulary())
                       if c["field"] not in ("PLANNING_YEAR", "SCENARIO_TYPE")]
            if not scripted_nlu.YES.search(m) or changes or re.search(
                    r"\b(also|but|exclude|change|increase|reduce|keep|set|add|remove|above|below|at least|at most)\b", m):
                intent = route["intent"] = "MODIFY_SCENARIO"
        # Keep a scenario reference only if the user actually named it (id or name in the message);
        # a scenario whose auto-generated name merely resembles the request is not a reference.
        low = msg.lower()

        def named(ref) -> bool:
            if not ref or ref.get("scenario_id") is None or str(ref["scenario_id"]) in low:
                return True
            s_name = next((s["name"] for s in scenarios if s["scenario_id"] == ref["scenario_id"]), "")
            core = re.sub(r"\s+", " ", re.sub(r"\bfy\d{2}\b|·", " ", s_name.lower())).strip()
            return bool(core) and core in low

        if not named(route.get("scenario_ref")):
            route["scenario_ref"] = None
        route["compare_refs"] = [r for r in route.get("compare_refs") or [] if named(r)]
        known = {s["scenario_id"] for s in scenarios}
        bad = [r for r in [route.get("scenario_ref")] + (route.get("compare_refs") or [])
               if r and r.get("scenario_id") is not None and r["scenario_id"] not in known]
        if bad:   # a referenced scenario id that does not exist is reported, never silently replaced
            cmd = self._ask_scenario(state, {**route, "scenario_ref": None, "compare_refs": [], "original_message": msg},
                                     f"Scenario {bad[0]['scenario_id']} doesn't exist. Which scenario do you mean? "
                                     f"{'; '.join(self._scenario_options(scenarios))}")
            cmd.update["trace"] = trace
            return cmd
        if intent in ("CONFIRM", "CANCEL") and pending.get("kind") != "CONFIRMATION":
            intent = route["intent"] = "EXECUTE_SCENARIO" if intent == "CONFIRM" and state.get("active_scenario_id") else "HELP"
        if pending.get("kind") == "CLARIFICATION" and intent == "CREATE_SCENARIO" and pending.get("scenario_id"):
            intent = route["intent"] = "MODIFY_SCENARIO"   # a clarification answer continues the same scenario
        elif intent == "CREATE_SCENARIO" and not pending and not route.get("scenario_ref") and \
                not re.search(r"\b(create|new|build|make|set up|start|fresh)\b", low):
            # "Increase FY27 ST revenue by 12% ..." does not say "new scenario": the user picks where it goes
            # (baseline or any existing scenario) instead of a scenario being created silently.
            intent = route["intent"] = "MODIFY_SCENARIO"
        # A side question ("which regions are there?") answers and then returns to the open question.
        keep = pending if intent in ("CONFIRM", "CANCEL") or (intent in SIDE_INTENTS and pending) else None
        # The extractor needs to know which question is being answered.
        route["answering"] = {k: v for k, v in pending.items() if k != "resume_route"} if pending.get("kind") == "CLARIFICATION" else None
        return Command(goto=INTENT_NODE[intent], update={"route": route, "pending": keep, "trace": trace})

    # ------------------------------------------------------------------ scenario create / modify
    def extract_parameters(self, state: GraphState) -> Command:
        route = dict(state["route"])
        meta = self.s.meta()
        # If we asked "which scenario?" first, extract from the original request, not from the answer.
        message = route.get("original_message") or state["user_message"]
        payload = {"message": message, "intent": route["intent"], "pending": route.get("answering"),
                   "active_scenario": state.get("active_scenario"), "scenarios": state.get("scenarios"),
                   "vocabulary": meta.vocabulary()}
        t0 = time.perf_counter()
        try:
            out = parameter_extractor.run(self.s.llm, payload)
        except LLMError as exc:
            return self._fail(f"I could not extract the scenario parameters ({exc}). Please rephrase.")
        changes = self._option_answer(route.get("answering") or {}, message) or out.changes
        route["changes"] = [c.model_dump(exclude_none=True) for c in changes]
        trace = self._step(state, "Scenario Parameter agent", "LLM", t0, f"{len(changes)} change(s)")
        return Command(goto="apply_changes", update={"route": route, "trace": trace})

    @staticmethod
    def _option_answer(answering: dict, message: str) -> list[ParameterChange] | None:
        """The user answered a lever / distribution question with one of the offered options (often pasting its
        text). Only that choice is applied: the option's description ("sell-through stays at the forecast") is an
        explanation, not an instruction, and must not become a rule."""
        field = answering.get("field")
        if field not in ("LEVERS", "DISTRIBUTION", "RULE_SCOPE"):
            return None
        norm = lambda t: re.sub(r"\s+", " ", re.sub(r"[^\w%+ ]", " ", t.lower())).strip()  # noqa: E731
        m = norm(message)
        picked = [o for o in answering.get("options") or [] if m in (norm(o), norm(o.split(" - ")[0]))]
        if len(picked) != 1:
            return None
        o = picked[0]
        if field == "LEVERS":
            from app.domain.validation import lever_from_option
            value = lever_from_option(o)
        elif field == "RULE_SCOPE":
            from app.domain.validation import RULE_SCOPE_LABELS
            value = "TOTAL" if o.startswith(RULE_SCOPE_LABELS[1]) else "SCOPE"
        else:
            value = "EQUAL" if o.startswith("Equal") else "WEIGHTED"
        return [ParameterChange(field=field, value=value)] if value else None

    def apply_changes(self, state: GraphState) -> Command:
        route = state["route"]
        changes = [ParameterChange.model_validate(c) for c in route.get("changes") or []]
        if route.get("scenario_name") and not any(c.field == "SCENARIO_NAME" for c in changes):
            changes.append(ParameterChange(field="SCENARIO_NAME", value=route["scenario_name"]))
        user, meta = state["user_id"], self.s.meta()
        update: dict[str, Any] = {}
        t0 = time.perf_counter()
        if not changes and route["intent"] == "MODIFY_SCENARIO" and state.get("active_scenario_id") and not route.get("note"):
            # "For specific customers we need to run this" names no customer: ask, never re-show the same preview.
            low = (route.get("original_message") or state["user_message"]).lower()
            dim = next((d for d in ("customer", "brand", "product", "region") if d in low), None)
            ex = {"customer": "'only Lenovo and Dell'", "brand": "'only Ryzen 7 and Ryzen 9' or 'all Ryzen brands'",
                  "product": "'only Ryzen 7 M760'", "region": "'only North America and India'"}
            q = (f"Which {dim}s should the scenario cover? For example {ex[dim]}." if dim else
                 "I didn't find a change in that. What would you like to change? For example 'only Lenovo and Dell', "
                 "'all Ryzen brands', 'ST +10% in FY27 Q2' or 'keep GM% at least 22%'.")
            return Command(goto="finalize", update={
                "reply": q, "status": "awaiting_clarification", "workflow_stage": "COLLECTING_INPUTS",
                "trace": self._step(state, "Scenario Service", "tool", t0, "no change found - asked"),
                "pending": {"kind": "CLARIFICATION", "field": "CHANGE_DETAIL", "question": q, "options": [],
                            "scenario_id": state["active_scenario_id"]}})
        if route["intent"] == "CREATE_SCENARIO":
            # "Create a new scenario from Water Level Plan": start from that scenario's results.
            ref_id, _ = self._resolve_ref(route.get("scenario_ref"), state.get("scenarios") or [])
            if ref_id:
                return Command(goto="do_confirmed", update={"pending": {
                    "kind": "CONFIRMATION", "action": "CLONE_AND_APPLY", "scenario_id": ref_id,
                    "resume_route": {**route, "intent": "MODIFY_SCENARIO"}}})
        with session_scope() as db:
            if route["intent"] == "CREATE_SCENARIO":
                stype = next((c.value for c in changes if c.field == "SCENARIO_TYPE"), None)
                if stype is None and any(c.field in ("ADD_RULE", "OBJECTIVE", "TARGET_VALUE") for c in changes):
                    stype = "TOP_DOWN_ALLOCATION"     # a target/rule/objective implies an optimisation scenario
                year = next((normalise_year(c.value) for c in changes if c.field == "PLANNING_YEAR"), None)
                if year not in meta.vocabulary()["planning_years"]:
                    year = None
                name = next((str(c.value) for c in changes if c.field == "SCENARIO_NAME"), None)
                st = self.s.scenarios.create(db, user, stype, year, name)
                update["active_scenario_id"] = st.scenario_id
                update["edit_mode"] = {**(state.get("edit_mode") or {}), str(st.scenario_id): "CREATED"}
            else:
                sid, cands = self._resolve_ref(route.get("scenario_ref"), state.get("scenarios") or [])
                sid = sid or (None if cands else state.get("active_scenario_id"))
                if sid is None:
                    return self._ask_scenario(state, route)
                st = self.s.scenarios.load_state(db, sid)
                # Final/completed: only a new scenario from it. Editable but not yet chosen in this
                # chat: ask "modify it or create a new one from it?" before touching it.
                if st.status in LOCKED_STATUSES or (state.get("edit_mode") or {}).get(str(sid)) not in EDITABLE:
                    return self._ask_edit_or_copy(state, st, {**route, "intent": "MODIFY_SCENARIO"})
                if sid != state.get("active_scenario_id"):
                    update["active_scenario_id"] = sid
            res = apply_changes(st, changes, meta)
            if route.get("note"):
                res.applied.insert(0, route["note"])
            if res.changed or route["intent"] == "CREATE_SCENARIO":
                new = res.state
                new.status = "READY" if validate_scenario(new, meta, self.s.settings).ready else "DRAFT"
                self.s.scenarios.save(db, new, user)
        update["trace"] = self._step(state, "Scenario Service", "tool", t0,
                                     f"applied {len(res.applied)}, unresolved {len(res.unresolved)}")
        if res.unresolved:
            # Ask about the first unknown name; the whole change list is re-applied once answered.
            update["clarify"] = {"unresolved": res.unresolved[0], "applied": res.applied, "resume_route": route}
            return Command(goto="clarify", update=update)
        return Command(goto="check_scenario", update={**update, "clarify": {"applied": res.applied}})

    def check_scenario(self, state: GraphState) -> Command:
        t0 = time.perf_counter()
        st = self._load(state.get("active_scenario_id"))
        rep = validate_scenario(st, self.s.meta(), self.s.settings, self._baseline_si(st))
        applied = (state.get("clarify") or {}).get("applied") or []
        trace = self._step(state, "Requirements Checker", "tool", t0,
                           f"missing {[m.field for m in rep.missing]}, errors {len(rep.errors)}")
        # Something the optimizer can't take is reported FIRST - before asking for more inputs - so the
        # user can fix it right away instead of answering questions for a scenario that can't run.
        if rep.errors:
            return Command(goto="explain_conflicts", update={"trace": trace, "clarify": {
                "errors": [e.model_dump() for e in rep.errors], "applied": applied}})
        if rep.missing:
            missing = rep.missing[0].model_dump()
            if missing["field"] == "RULE_SCOPE":
                missing = self._rule_scope_question(state, st, missing)
            return Command(goto="clarify", update={
                "clarify": {"missing": missing, "applied": applied},
                "pending_inputs": [m.field for m in rep.missing], "trace": trace})
        return Command(goto="prepare_preview", update={"pending_inputs": [], "trace": trace})

    def _rule_scope_question(self, state, st, missing: dict) -> dict:
        """RULE_SCOPE options with what each choice means, from the reference data: e.g. 'NA +20,829 units, +10.0%'
        versus 'NA +84,632 units, +40.6%' for 'SI +10% in FY27 Q1' when only North America may change."""
        from app.context.planning_context import metric_from_row
        from app.domain.validation import resolve_rule, rule_scope_options, total_rules_in_narrow_scope
        try:
            r = total_rules_in_narrow_scope(st)[0]
            pc, fabric = self.s.planning_context, self.s.fabric(state["session_id"])
            quarters = r.quarters or st.horizon
            row_t, _ = pc._total(fabric, st, r.scope, quarters, state["user_id"], state["session_id"])
            row_s, _ = pc._total(fabric, st, st.include_scope, quarters, state["user_id"], state["session_id"])
            bt, bs = metric_from_row(row_t, r.metric), metric_from_row(row_s, r.metric)
            tt, ts = resolve_rule(r, bt), resolve_rule(r.model_copy(update={"scope": st.include_scope}), bs)
            if None in (bt, bs, tt, ts) or not bs:
                return missing
            nums = {"scope_change": ts - bs, "pct": (ts - bs) / bs * 100, "total_change": tt - bt,
                    "total_change_pct_of_scope": (tt - bt) / bs * 100}
            return {**missing, "options": rule_scope_options(st, nums)}
        except Exception:  # noqa: BLE001 - the question still works without the numbers
            return missing

    def clarify(self, state: GraphState) -> Command:
        c = state.get("clarify") or {}
        st = self._load(state["active_scenario_id"]) if state.get("active_scenario_id") else None
        base_si = self._baseline_si(st)
        payload = {"missing": c.get("missing"), "unresolved": c.get("unresolved"), "applied": c.get("applied") or [],
                   "scenario": st.summary() if st else None, "baseline_si": base_si,
                   "baseline_si_text": f"{units(base_si)} units" if base_si else None,
                   "question_hint": c.get("question")}
        t0 = time.perf_counter()
        if (c.get("missing") or {}).get("field") == "SCENARIO_NAME" and st:
            # Suggestions only - the user chooses the name (never set silently).
            parent = self._load(st.parent_scenario_id).name if st.parent_scenario_id else None
            suggestions = name_suggestions(st, parent)
            c = {**c, "missing": {**c["missing"], "options": suggestions}, "question": (
                ("" if not c.get("applied") else "Noted: " + "; ".join(c["applied"]) + ".\n")
                + "What should I call this scenario? Suggestions:\n"
                + "\n".join(f"{i}. {s}" for i, s in enumerate(suggestions, 1))
                + "\nReply with a number, or type your own name.")}
        if c.get("question"):
            question = c["question"]          # fixed wording (e.g. "scenario 1102 doesn't exist")
        else:
            try:
                question = clarifier.run(self.s.llm, payload).question
            except LLMError:
                question = clarifier.scripted_clarify(payload)["question"]
        field = "ENTITY" if c.get("unresolved") else c["missing"]["field"]
        pending = {"kind": "CLARIFICATION", "field": field, "question": question,
                   "options": (c.get("missing") or {}).get("options") or (c.get("unresolved") or {}).get("candidates") or [],
                   "scenario_id": state.get("active_scenario_id")}
        if c.get("resume_route"):
            pending["resume_route"] = c["resume_route"]
        if c.get("unresolved"):
            pending["unresolved_text"] = c["unresolved"]["text"]
        trace = self._step(state, "Clarifier", "LLM" if not c.get("question") else "tool", t0, f"asks {field}")
        return Command(goto="finalize", update={"reply": question, "pending": pending, "trace": trace,
                                                "status": "awaiting_clarification", "workflow_stage": "COLLECTING_INPUTS"})

    def explain_conflicts(self, state: GraphState) -> Command:
        """Explains why the scenario can't run and WAITS for the fix: the next message changes or
        removes the rule(s) concerned (they are replaced, not added on top) or starts over."""
        sid = state["active_scenario_id"]
        st = self._load(sid)
        errors = state["clarify"]["errors"]
        t0 = time.perf_counter()
        text = infeasibility.run(self.s.llm, {"mode": "VALIDATION", "errors": errors, "scenario": st.summary()})
        idx = sorted({e["rule_idx"] for e in errors if e.get("rule_idx") is not None})
        created_here = (state.get("edit_mode") or {}).get(str(sid)) == "CREATED"
        rules = [st.rules[i].describe(st.ref_word) for i in idx if i < len(st.rules)]
        options = ["Change it (e.g. 'change it to ST')", "Remove that rule",
                   "Start over (discard this draft)" if created_here else "Start over (remove the rule and stop here)"]
        question = ("How would you like to fix it? Tell me the change (e.g. 'change it to ST'), say 'remove that rule', "
                    "or 'start over'" + (" to discard this draft" if created_here else "") + ".")
        pending = {"kind": "CLARIFICATION", "field": "FIX_RULES", "question": question, "options": options,
                   "scenario_id": sid, "rule_idx": idx, "problem_rules": rules, "created_here": created_here,
                   "errors": [e["message"] for e in errors]}
        return Command(goto="finalize", update={
            "reply": text.rstrip() + "\n\n" + question, "workflow_stage": "COLLECTING_INPUTS", "pending": pending,
            "status": "awaiting_clarification", "trace": self._step(state, "Infeasibility Explainer", "LLM", t0)})

    # ------------------------------------------------------------------ preview & confirmation
    def prepare_preview(self, state: GraphState) -> Command:
        sid = self._target_id(state)
        if sid is None:
            return self._ask_scenario(state, {**(state.get("route") or {}), "intent": "EXECUTE_SCENARIO"})
        meta = self.s.meta()
        st = self._load(sid)
        if st.status in LOCKED_STATUSES:
            return Command(goto="finalize", update={
                "active_scenario_id": sid,
                "reply": f"'{st.name}' is {STATUS_LABEL.get(st.status, st.status)}; its results are kept exactly as run. "
                         "Tell me a change and I'll offer to create a new scenario based on it, or ask about its results."})
        rep = validate_scenario(st, meta, self.s.settings, self._baseline_si(st))
        if rep.missing or rep.errors:
            return Command(goto="check_scenario", update={"active_scenario_id": sid})
        # Planning Context agent: required baseline metrics + rule resolution (deterministic).
        t0 = time.perf_counter()
        resolved, ctx = self.s.planning_context.build(st, state["session_id"], state["user_id"])
        trace = self._step(state, "Planning Context", "tool", t0,
                           f"{len(ctx['required_metrics'])} metrics, {len(ctx['rules'])} rule(s) resolved")
        if ctx["missing_metrics"] or ctx["unresolved_rules"]:
            msg = "I can't send this scenario to the optimizer because required context is missing: " + "; ".join(
                [f"metric {m}" for m in ctx["missing_metrics"]] + [f"no baseline for '{r}'" for r in ctx["unresolved_rules"]])
            return Command(goto="finalize", update={"reply": msg, "trace": trace, "active_scenario_id": sid})
        conflicts = consistency_errors(resolved)   # arithmetic conflicts between resolved targets: explain, don't run
        if conflicts:
            with session_scope() as db:            # keep the resolved figures so the explanation and panel match
                self.s.scenarios.save(db, resolved, state["user_id"])
            return Command(goto="explain_conflicts", update={
                "trace": trace, "active_scenario_id": sid,
                "clarify": {"errors": [e.model_dump() for e in conflicts], "applied": []}})
        resolved.status = "READY"
        if resolved.params_hash() != st.params_hash() or st.status != "READY":
            with session_scope() as db:
                self.s.scenarios.save(db, resolved, state["user_id"])
            st = self._load(sid)
        else:
            st = resolved
        request = build_request(st, 0, self.s.execution.business_rules(), self.s.settings.default_target_metric, ctx)
        summary = st.summary()
        card = {"type": "scenario_preview", "scenario": summary, "params_hash": st.params_hash(),
                "context": {k: ctx[k] for k in ("source", "period", "required_metrics", "totals", "by_region", "rules")},
                "warnings": [w.message for w in rep.warnings] + ctx["warnings"] + ctx["issues"],
                "suggestions": rep.suggestions,
                "request": {k: request[k] for k in ("target", "objective", "include_scope", "exclusions", "rules",
                                                    "levers", "distribution", "planning_horizon",
                                                    "baseline_version_id")},
                "notes": [f"Optimizer: Phase 1 engine (Pyomo + HiGHS / Clarabel, {self.s.adapter.name}), synthetic data"]}
        ref = st.ref_word
        lines = [f"Here is '{st.name}' (v{st.scenario_version}) ready for the optimizer:",
                 f"- Method: {summary['type']}, {st.planning_year} ({', '.join(meta.quarter_name(q) for q in st.horizon)}); "
                 + (f"starting point: {st.start_label} - only the changes below are applied on top"
                    if st.start_execution_id else f"baseline v{st.baseline_version_id}"),
                 f"- Objective: {summary['objective']}"]
        if summary["target"]:
            tm = (st.target.metric if st.target else None) or "SI_QTY"
            lines.append(f"- Total target: {summary['target']} ({ref} {tm[:2]} {units(ctx['totals'].get(tm))})")
        if summary["volume_anchor"] and summary["volume_anchor"].startswith("Total SI kept"):
            lines.append(f"- {summary['volume_anchor']} ({units(ctx['totals'].get('SI_QTY'))})")
        lines.append(f"- Scope: {summary['scope']}")
        if summary.get("levers"):
            lines.append(f"- May change: {summary['levers']}")
        if summary.get("distribution"):
            lines.append(f"- Distribution: {summary['distribution']}")
        lines += [f"- Rule: {r['rule']} ({ref} {r['baseline']:,.2f})" if r["baseline"] is not None and r["baseline"] < 1000
                  else f"- Rule: {r['rule']}" + (f" ({ref} {units(r['baseline'])})" if r["baseline"] is not None else "")
                  for r in ctx["rules"]]
        lines += [f"- Excluded (held at baseline): {', '.join(summary['exclusions'])}"] if summary["exclusions"] else []
        lines += [f"- Note: {w}" for w in card["warnings"]]
        if rep.suggestions:
            lines.append(f"- Optional guardrails you could add: {'; '.join(rep.suggestions)}")
        lines.append("Shall I run the optimizer with these settings? (yes to run, or tell me what to change)")
        pending = {"kind": "CONFIRMATION", "action": "EXECUTE", "scenario_id": sid, "question": lines[-1],
                   "scenario_version": st.scenario_version, "params_hash": st.params_hash()}
        return Command(goto="finalize", update={"reply": "\n".join(lines), "cards": [card], "pending": pending,
                                                "active_scenario_id": sid, "status": "awaiting_confirmation",
                                                "workflow_stage": "AWAITING_CONFIRMATION", "trace": trace})

    def do_confirmed(self, state: GraphState) -> Command:
        p = state.get("pending") or {}
        action = p.get("action")
        if action == "EXECUTE":
            st = self._load(p["scenario_id"])
            if st.scenario_version != p["scenario_version"] or st.params_hash() != p["params_hash"]:
                return Command(goto="prepare_preview", update={
                    "pending": None, "route": {"intent": "EXECUTE_SCENARIO", "scenario_ref": {"scenario_id": st.scenario_id}}})
            t0 = time.perf_counter()
            st2, ctx = self.s.planning_context.build(st, state["session_id"], state["user_id"])
            if st2.params_hash() != st.params_hash():     # baseline moved since the preview -> preview again
                return Command(goto="prepare_preview", update={
                    "pending": None, "route": {"intent": "EXECUTE_SCENARIO", "scenario_ref": {"scenario_id": st.scenario_id}}})
            trace = self._step(state, "Planning Context", "tool", t0, "context re-checked (cached)")
            t0 = time.perf_counter()
            outcome = self.s.execution.execute(st, state["session_id"], state["user_id"], ctx)
            trace = self._step({"trace": trace}, f"Optimizer ({self.s.adapter.name})", "tool", t0,
                               f"run {outcome['execution_id']} {outcome['status']}")
            return Command(goto="explain_outcome", update={"outcome": outcome, "pending": None, "trace": trace,
                                                           "last_execution_id": outcome["execution_id"]})
        if action == "APPROVE":
            with session_scope() as db:
                ok, msg = self.s.scenarios.approve(db, p["scenario_id"], state["user_id"])
            return Command(goto="finalize", update={"reply": msg, "pending": None,
                                                    "workflow_stage": "APPROVED" if ok else state.get("workflow_stage")})
        if action == "CLONE_AND_APPLY":
            # New scenario from an existing one. It STARTS FROM the parent's latest results (the parent is
            # its "baseline"); the parent's rules are not re-applied - only the user's new instructions are.
            # A parent without a completed run has no results to start from: its settings are copied instead.
            with session_scope() as db:
                parent = self.s.scenarios.load_state(db, p["scenario_id"])
                ex = self.s.execution.latest_completed(db, parent.scenario_id)
                if ex:
                    clone = self.s.scenarios.derive(db, parent, ex.execution_id, state["user_id"])
                    how = f"starts from the {clone.start_label}; only your new instructions are applied on top"
                else:
                    clone = self.s.scenarios.clone(db, parent, state["user_id"])
                    how = f"copies the settings of '{parent.name}' (it has no completed run to start from)"
            update = {"pending": None, "active_scenario_id": clone.scenario_id,
                      "edit_mode": {**(state.get("edit_mode") or {}), str(clone.scenario_id): "CREATED"},
                      "scenarios": (state.get("scenarios") or []) + [{"scenario_id": clone.scenario_id, "name": clone.name,
                                                                       "type": clone.scenario_type, "status": "DRAFT", "version": 1}]}
            if not p.get("resume_route"):
                return Command(goto="finalize", update={**update, "reply": (
                    f"Created a new scenario (draft {clone.scenario_id}) that {how}. What would you like to change?")})
            route = {**p["resume_route"], "scenario_ref": {"scenario_id": clone.scenario_id},
                     "note": f"New scenario {clone.scenario_id} {how}"}
            return Command(goto="apply_changes", update={**update, "route": route})
        return Command(goto="help", update={"pending": None})

    def cancel(self, state: GraphState) -> Command:
        return Command(goto="finalize", update={
            "pending": None, "reply": "Okay - nothing was run or changed. Tell me what you'd like to adjust.",
            "workflow_stage": "COLLECTING_INPUTS"})

    # ------------------------------------------------------------------ results
    def _result_facts(self, session_id, user_id, execution_id, groups=("region", "customer", "brand")) -> dict:
        fabric = self.s.fabric(session_id)
        specs = [QuerySpec(template="scenario_results", params={"execution_id": execution_id, "group_by": g})
                 for g in ("total",) + tuple(groups)]
        facts = {}
        for i in range(0, len(specs), 4):
            for spec, res in zip(specs[i:i + 4], fabric.retrieve(RetrievalPlan(queries=specs[i:i + 4]), user_id, session_id)):
                g = spec.params["group_by"]
                facts["total" if g == "total" else f"by_{g}"] = res.rows[-1] if g == "total" else res.rows
                facts["source"] = res.source
        return facts

    def _readable_warnings(self, warnings: list) -> list:
        """Optimizer warnings carry keys; show customer / quarter names to the user."""
        meta = self.s.meta()
        out = []
        for w in warnings:
            if w.get("code") == "WOI_BELOW_DISTRIBUTOR_FLOOR":
                d = meta.partners.get(w["partner_key"], {}).get("name", w["partner_key"])
                w = {**w, "message": f"{d} WOI {w['woi']:.1f} wk in {meta.quarter_name(w['quarter_key'])} is below "
                                     f"the {w['floor']:.0f}-week distributor floor"}
            out.append(w)
        return out

    def explain_outcome(self, state: GraphState) -> Command:
        out = dict(state["outcome"])
        out["warnings"] = self._readable_warnings(out.get("warnings") or [])
        st = self._load(out["scenario_id"])
        t0 = time.perf_counter()
        if out["status"] == "COMPLETED":
            facts = self._result_facts(state["session_id"], state["user_id"], out["execution_id"],
                                       ("quarter", "region", "customer", "brand"))
            facts["rules"] = out["summary"].get("rules")
            payload = {"mode": "RESULT", "scenario": st.summary(), "facts": facts, "warnings": out["warnings"],
                       "execution": {"execution_id": out["execution_id"], "scenario_version": out["scenario_version"],
                                     "synthetic": out["synthetic"]}}
            text = result_explainer.run(self.s.llm, payload)
            trace = self._step(state, "Result Explainer", "LLM", t0)
            quarter = facts.get("by_quarter", [])
            cards = [{"type": "result_summary", "execution_id": out["execution_id"], "total": facts["total"],
                      "rules": facts["rules"], "synthetic": out["synthetic"], "warnings": out["warnings"][:10]},
                     {"type": "table", "title": "Result by quarter (baseline vs plan)", "rows": quarter},
                     {"type": "table", "title": "Result by region (baseline vs plan)", "rows": facts.get("by_region", [])}]
            return Command(goto="finalize", update={"reply": text, "cards": cards, "trace": trace,
                                                    "workflow_stage": "RESULTS_REVIEW"})
        if out["status"] == "INFEASIBLE":
            text = infeasibility.run(self.s.llm, {"mode": "OPTIMIZER", "diagnostics": out["diagnostics"],
                                                  "scenario": st.summary(), "execution_id": out["execution_id"]})
            return Command(goto="finalize", update={
                "reply": text, "workflow_stage": "COLLECTING_INPUTS",
                "trace": self._step(state, "Infeasibility Explainer", "LLM", t0),
                "cards": [{"type": "diagnostics", "execution_id": out["execution_id"], "diagnostics": out["diagnostics"]}]})
        err = out.get("error") or {}
        text = (f"Optimizer run {out['execution_id']} for '{st.name}' failed ({err.get('code')}): {err.get('message')}. "
                "No results were saved and earlier runs are unchanged. Say 'run it' to retry.")
        return Command(goto="finalize", update={"reply": text, "workflow_stage": "READY_TO_RUN"})

    def result_qa(self, state: GraphState) -> Command:
        sid = self._target_id(state)
        if sid is None:
            return self._ask_scenario(state, state["route"])
        route = state["route"]
        with session_scope() as db:
            ex = self.s.execution.latest_completed(db, sid)
            st = self.s.scenarios.load_state(db, sid)
        if ex is None:
            return Command(goto="finalize", update={
                "reply": f"'{st.name}' has no completed optimizer run yet. Say 'run it' to execute it first."})
        question = route.get("question") or state["user_message"]
        if route.get("method") or METHOD_RE.search(question):
            return self._explain_method(state, st, ex, question)
        hint = route.get("group_by_hint")
        if not hint or hint == "total":
            hint = next((g for g, rx in GROUP_WORDS if rx.search(question)), None)
        # The asked breakdown first (its table is shown), plus quarters so "why did Q2 go down?" has its facts.
        groups = (hint,) + tuple(g for g in ("quarter", "region", "customer") if g != hint) if hint and hint != "total" \
            else ("region", "quarter", "customer", "brand")
        t0 = time.perf_counter()
        try:
            facts = self._result_facts(state["session_id"], state["user_id"], ex.execution_id, groups)
        except QueryError as exc:
            return self._fail(str(exc))
        trace = self._step(state, "Planning Context", "tool", t0, f"results of run {ex.execution_id}")
        t0 = time.perf_counter()
        text = result_explainer.run(self.s.llm, {
            "mode": "RESULT_QA", "question": route.get("question") or state["user_message"], "scenario": st.summary(),
            "facts": facts, "warnings": [], "execution": {"execution_id": ex.execution_id,
                                                          "scenario_version": ex.scenario_version,
                                                          "synthetic": True}})
        trace = self._step({"trace": trace}, "Result Explainer", "LLM", t0)
        g = groups[0]
        cards = [{"type": "table", "title": f"Run {ex.execution_id}: result by {g}", "rows": facts.get(f"by_{g}", [])}]
        return Command(goto="finalize", update={"reply": text, "cards": cards, "active_scenario_id": sid,
                                                "workflow_stage": "RESULTS_REVIEW", "trace": trace})

    def _explain_method(self, state, st, ex, question: str) -> Command:
        """'How did this distribution happen?': the engine's step log for the run + one combination worked
        through quarter by quarter + the region totals; the Result Explainer writes it in plain words."""
        t0 = time.perf_counter()
        method = self.s.execution.method_facts(ex.execution_id)
        try:
            facts = self._result_facts(state["session_id"], state["user_id"], ex.execution_id, ("region",))
        except QueryError as exc:
            return self._fail(str(exc))
        trace = self._step(state, "Planning Context", "tool", t0, f"method facts of run {ex.execution_id}")
        t0 = time.perf_counter()
        text = result_explainer.run(self.s.llm, {
            "mode": "METHOD", "question": question, "scenario": st.summary(), "method": method, "facts": facts,
            "warnings": [], "execution": {"execution_id": ex.execution_id, "scenario_version": ex.scenario_version,
                                          "synthetic": True}})
        trace = self._step({"trace": trace}, "Result Explainer", "LLM", t0, "how it was distributed")
        cards = []
        if method["steps"]:
            cards.append({"type": "table", "title": f"Run {ex.execution_id}: how the optimizer distributed the plan",
                          "rows": [{"step": i + 1, "stage": s_.get("step") or s_.get("lever"),
                                    "detail": "; ".join(f"{k}: {v}" for k, v in s_.items()
                                                        if k not in ("step", "lever"))[:300]}
                                   for i, s_ in enumerate(method["steps"])]})
        if method["example"]:
            cards.append({"type": "table", "title": f"Worked example: {method['example']['combination']} (reference → plan)",
                          "rows": method["example"]["quarters"]})
        return Command(goto="finalize", update={"reply": text, "cards": cards, "active_scenario_id": st.scenario_id,
                                                "workflow_stage": "RESULTS_REVIEW", "trace": trace})

    def compare(self, state: GraphState) -> Command:
        route, scenarios, meta = state["route"], state.get("scenarios") or [], self.s.meta()
        ids = []
        for ref in route.get("compare_refs") or []:
            sid, _ = self._resolve_ref(ref, scenarios)
            if sid and sid not in ids:
                ids.append(sid)
        if state.get("active_scenario_id") and state["active_scenario_id"] not in ids and len(ids) < 2:
            ids.insert(0, state["active_scenario_id"])
        if not ids:
            return self._ask_scenario(state, route, "Which scenarios should I compare? Name two or more.")
        params: dict = {"scenario_ids": ids[:5]}
        labels = []
        for sc in meta.find_mentions(state["user_message"]):
            key = {"REGION": "region_keys", "CUSTOMER": "customer_keys", "PRODUCT": "product_keys"}.get(sc.level)
            if key:
                params.setdefault(key, []).append(sc.key)
            elif sc.level == "BRAND":
                params.setdefault("brands", []).append(sc.name)
            labels.append(sc.name)
        t0 = time.perf_counter()
        try:
            res = self.s.fabric(state["session_id"]).retrieve(
                RetrievalPlan(queries=[QuerySpec(template="scenario_comparison", params=params)]),
                state["user_id"], state["session_id"])[0]
        except QueryError as exc:
            return self._fail(str(exc))
        trace = self._step(state, "Planning Context", "tool", t0, f"compare {ids}")
        facts = {"comparison": res.rows, "filter_label": " / ".join(labels) or "the full plan"}
        t0 = time.perf_counter()
        text = result_explainer.run(self.s.llm, {"mode": "COMPARE", "question": state["user_message"], "facts": facts})
        trace = self._step({"trace": trace}, "Result Explainer", "LLM", t0)
        card = {"type": "comparison", "title": f"Scenario comparison - {facts['filter_label']}", "rows": res.rows}
        return Command(goto="finalize", update={"reply": text, "cards": [card], "workflow_stage": "COMPARING",
                                                "trace": trace})

    # ------------------------------------------------------------------ data Q&A
    def data_qa(self, state: GraphState) -> Command:
        question = (state.get("route") or {}).get("question") or state["user_message"]
        ans = self.s.data_agent.answer(question, state.get("active_scenario_id"))
        trace = list(state.get("trace") or []) + ans.trace
        cards = []
        if ans.table and ans.table.get("kind") == "table" and ans.table.get("rows"):
            cards.append({"type": "table", "title": f"Computed result ({ans.table['row_count']} rows)",
                          "rows": ans.table["rows"], "source": ans.source})
        if ans.code:
            cards.append({"type": "code", "title": "Analysis code (sandboxed)", "code": ans.code})
        return Command(goto="finalize", update={"reply": ans.text, "cards": cards, "trace": trace,
                                                "status": "ok" if ans.ok else "error"})

    # ------------------------------------------------------------------ approve / switch / show
    def request_approval(self, state: GraphState) -> Command:
        sid = self._target_id(state)
        if sid is None:
            return self._ask_scenario(state, state["route"])
        with session_scope() as db:
            st = self.s.scenarios.load_state(db, sid)
            done = db.query(ScenarioExecutionLog).filter_by(scenario_id=sid, scenario_version=st.scenario_version,
                                                            execution_status="COMPLETED").count()
            approved = [s for s in self.s.scenarios.list(db)
                        if s["status"] == "APPROVED" and s["planning_year"] == st.planning_year and s["scenario_id"] != sid]
        if st.status == "APPROVED":
            return Command(goto="finalize", update={"reply": f"'{st.name}' is already the approved plan."})
        if not done:
            return Command(goto="finalize", update={
                "reply": f"'{st.name}' v{st.scenario_version} has no completed optimizer run, so it can't be approved yet. "
                         "Say 'run it' first."})
        q = (f"Approve '{st.name}' v{st.scenario_version} as the {st.planning_year} plan?"
             + (f" This replaces '{approved[0]['name']}' as the approved plan." if approved else "") + " (yes / no)")
        return Command(goto="finalize", update={
            "reply": q, "active_scenario_id": sid, "status": "awaiting_confirmation",
            "workflow_stage": "AWAITING_CONFIRMATION",
            "pending": {"kind": "CONFIRMATION", "action": "APPROVE", "scenario_id": sid, "question": q}})

    def switch_scenario(self, state: GraphState) -> Command:
        sid, _ = self._resolve_ref((state.get("route") or {}).get("scenario_ref"), state.get("scenarios") or [])
        if sid is None:
            return self._ask_scenario(state, {**state["route"], "intent": "SWITCH_SCENARIO"})
        st = self._load(sid)
        rep = validate_scenario(st, self.s.meta(), self.s.settings)
        text = self._describe(st)
        if st.status in LOCKED_STATUSES:
            text += (f"\nThis scenario is {STATUS_LABEL.get(st.status, st.status)}, so it can't be modified - ask about "
                     "its results, compare it, or tell me a change and I'll offer to create a new scenario based on it.")
        elif (state.get("edit_mode") or {}).get(str(sid)) not in EDITABLE:
            return self._ask_edit_or_copy(state, st, None, extra=text)   # ask once per chat
        elif rep.missing:
            text += f"\nStill needed: {', '.join(m.field for m in rep.missing)}."
        else:
            text += "\nTell me what to change, ask about its results, or say 'run it'."
        return Command(goto="finalize", update={"reply": text, "active_scenario_id": sid,
                                                "pending_inputs": [m.field for m in rep.missing],
                                                "workflow_stage": "COLLECTING_INPUTS" if rep.missing else "RESULTS_REVIEW"})

    def _describe(self, st) -> str:
        s = st.summary()
        lines = [f"Scenario {st.scenario_id} '{st.name}' - {s['type']}, {s['planning_year']}, v{s['version']}, status {s['status']}",
                 f"- Objective: {s['objective']}", f"- Target: {s['target'] or 'none'}",
                 f"- Scope: {s['scope'] or 'not confirmed'}"]
        if s["volume_anchor"]:
            lines.append(f"- {s['volume_anchor']}")
        lines += [f"- Rule: {r}" for r in s["rules"]]
        if s["exclusions"]:
            lines.append(f"- Excluded: {', '.join(s['exclusions'])}")
        return "\n".join(lines)

    def show_scenario(self, state: GraphState) -> Command:
        sid = self._target_id(state)
        if sid is None:
            return self._ask_scenario(state, state["route"])
        return Command(goto="finalize", update={"reply": self._describe(self._load(sid))})

    def list_scenarios(self, state: GraphState) -> Command:
        with session_scope() as db:
            rows = self.s.scenarios.list(db)
        lines = ["Scenarios:"] + [f"- {r['scenario_id']} {r['name']} ({r['type']}, {r['status']}, v{r['version']}"
                                  + (f", last run {r['latest_execution_id']} {r['latest_execution_status']}" if r['latest_execution_id'] else "")
                                  + ")" for r in rows]
        return Command(goto="finalize", update={"reply": "\n".join(lines),
                                                "cards": [{"type": "table", "title": "Scenarios", "rows": rows}]})

    def help(self, state: GraphState) -> Command:
        return Command(goto="finalize", update={"reply": HELP_TEXT})

    # ------------------------------------------------------------------ persist & pause
    def finalize(self, state: GraphState) -> Command:
        pending = state.get("pending")
        sid = state.get("active_scenario_id")
        cards = list(state.get("cards") or [])
        update: dict = {}
        intent = (state.get("route") or {}).get("intent")
        if pending and intent in SIDE_INTENTS and pending.get("question") and \
                pending["question"] not in (state.get("reply") or ""):
            update["reply"] = (state.get("reply") or "") + f"\n\nBack to your scenario: {pending['question']}"
            update["status"] = "awaiting_confirmation" if pending.get("kind") == "CONFIRMATION" else "awaiting_clarification"
            state = {**state, **update}
        if state.get("trace"):
            cards.append({"type": "trace", "steps": state["trace"]})
        with session_scope() as db:
            st = self.s.scenarios.load_state(db, sid) if sid else None
            self.s.sessions.add_message(db, state["session_id"], "assistant", state.get("reply") or "",
                                        intent=(state.get("route") or {}).get("intent"), scenario_id=sid,
                                        payload=cards or None)
            self.s.sessions.update(
                db, state["session_id"], active_scenario_id=sid, workflow_stage=state.get("workflow_stage") or "IDLE",
                pending_inputs=state.get("pending_inputs") or [], pending_question=(pending or {}).get("question"),
                last_execution_id=state.get("last_execution_id"),
                planning_year=st.planning_year if st else None, baseline_version_id=st.baseline_version_id if st else None)
        return Command(goto="await_user" if pending else END, update={**update, "cards": cards})

    def await_user(self, state: GraphState) -> Command:
        """Pauses the run. Resumed with Command(resume=<next user message>)."""
        answer = interrupt({"kind": state["pending"]["kind"], "question": state["pending"].get("question")})
        return Command(goto="load_session", update={"user_message": answer})
