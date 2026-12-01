"""
Offline, rule-based language understanding used by the SCRIPTED stand-ins of the
Supervisor and Scenario Parameter agents (tests and no-key mode).

The real agents are LLM calls (prompts in backend/prompts/). This module only
needs to understand the phrasings in the test scenarios and demo prompts.

Approach: split the message into clauses at commas / "while" / "without" /
"and <verb>"; in each clause detect the metric phrase, the entities (scope),
the operator and the value basis, and emit one ParameterChange. A clause
without its own entity inherits the scope of the previous rule clause
("min GM 25% for North America without reducing SI below 95% of baseline").
"""
from __future__ import annotations

import re

NUM = r"(\d[\d,]*(?:\.\d+)?)"
UNIT = r"\s*(k|m|mn|million|thousand)?\b"
YES = re.compile(r"^\s*(yes|y|yeah|yep|sure|ok|okay|confirm(ed)?|go( ahead)?|proceed|run( it)?|do it|execute|"
                 r"approve|please do|looks good|correct)\b")
NO = re.compile(r"^\s*(no|nope|cancel|stop|don'?t|do not|not now|abort|wait|hold)\b(?!.*\b(reduce|below|exceed)\b)")
QUARTER = re.compile(r"fy\s?\d{2}\s?q[1-4]|q[1-4]\s?fy\s?\d{2}")
GE_WORDS = re.compile(r"\b(at least|minimum|min|no less than|not below|above|floor|>=|not fall below|"
                      r"(?:not|n't|never|without) (?:reduc\w*|drop\w*|fall\w*|go\w*)\b.*\bbelow|at or above)\b")
LE_WORDS = re.compile(r"\b(at most|maximum|max|no more than|not above|below|under|cap|ceiling|<=|not exceed)\b")
UP = re.compile(r"\b(increase|raise|grow|boost|improve|lift|up)\b")
DOWN = re.compile(r"\b(decrease|reduce|cut|lower|drop|down|shrink)\b")
MAINTAIN = re.compile(r"\b(maintain\w*|keep\w*|hold\w*|preserv\w*|unchanged|same as|flat)\b")
METRIC_PATTERNS = [
    ("WOI", r"weeks of inventory|\bwoi\b|inventory weeks|weeks of supply"),
    ("SI_SHARE", r"\b(si |sell[- ]?in )?share\b"),
    ("ST_REVENUE", r"\b(st|sell[- ]?through) revenue\b"),
    ("SI_REVENUE", r"\b(si|sell[- ]?in) revenue\b|\brevenue\b"),
    ("GM_USD", r"gross margin dollars|\bgm ?\$|gross profit|margin dollars"),
    ("GM_PCT", r"gross margin (percentage|%|rate)|\bgm ?%|margin (%|percentage|rate)\b"),
    ("GM", r"\bgross margin\b|\bmargin\b|\bgm\b"),
    ("FUNDING", r"\bfunding\b"),
    ("EOH", r"ending on[- ]?hand|ending inventory|\beoh\b|on[- ]?hand( inventory)?|\binventory\b"),
    ("ST_QTY", r"\b(st|sell[- ]?through)( quantity| volume| units| forecast)?\b|\bdemand\b"),
    ("SI_QTY", r"\b(si|sell[- ]?in)( quantity| volume| units)?\b|\bvolume\b|\bquantity\b|\ballocation\b|\bunits\b"),
]


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9%$.,'\- ]+", " ", s.lower())).strip()


def num(s: str) -> float:
    return float(s.replace(",", ""))


def _pool(vocab: dict):
    pool = [(n.lower(), "regions", n) for n in vocab.get("regions", [])]
    pool += [(n.lower(), "customers", n) for n in vocab.get("customers", [])]
    pool += [(n.lower(), "products", n) for n in vocab.get("products", [])]
    pool += [(n.lower(), "brands", n) for n in vocab.get("brands", [])]
    pool += [(n.lower(), "distributors", n) for n in vocab.get("distributors", [])]
    # higher levels: the metadata registry decides the level (family, mega region, GTM group, distributor tier)
    for key in ("product_families", "mega_regions", "customer_segments", "distributor_tiers"):
        pool += [(n.lower(), "unknown", n) for n in vocab.get(key, []) if n.lower() not in {p[0] for p in pool}]
    regions = set(vocab.get("regions", []))
    for alias, name in (vocab.get("aliases") or {}).items():
        pool.append((alias.lower(), "regions" if name in regions else "customers", name))
    return sorted(pool, key=lambda x: -len(x[0]))


def mentions(text: str, vocab: dict) -> list[tuple[str, str]]:
    """[(dimension, name)] mentioned in text, longest names first, no overlaps."""
    t = " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text.lower())) + " "
    found, taken = [], []
    for n, dim, name in _pool(vocab):
        n2 = re.sub(r"[^a-z0-9 ]+", " ", n).strip()
        idx = t.find(f" {n2} ")
        start = idx + 1
        if n2 and idx >= 0 and not any(a <= start < b for a, b in taken):
            taken.append((start, start + len(n2)))
            if (dim, name) not in found:
                found.append((dim, name))
    return found


def scope_spec(ents) -> dict | None:
    if not ents:
        return None
    spec = {"regions": [], "customers": [], "products": [], "brands": [], "distributors": [], "unknown": []}
    for dim, name in ents:
        if name not in spec[dim]:
            spec[dim].append(name)
    return spec


def detect_metric(clause: str):
    for code, pattern in METRIC_PATTERNS:
        if re.search(pattern, clause):
            return code
    return None


def clauses(m: str) -> list[str]:
    verbs = r"(set|keep|make|increase|reduce|decrease|cap|limit|exclude|maintain|ensure|raise|cut|hold|maximi[sz]e)"
    parts = re.split(rf",|;|\bwhile\b|\bwithout\b(?=.*\bbelow\b)|\bbut\b|\balso\b|\bthen\b|\band (?={verbs}\b)", m)
    return [p.strip() for p in parts if p and p.strip()]


def gm_basis(t: str):
    if re.search(r"dollar|\$|gm\$|gross profit|usd", t):
        return "GM_USD"
    if re.search(r"point|pts|\bpp\b|bps", t):
        return "GM_PCT_POINTS"
    if re.search(r"relative|\bgm ?%|percent|margin rate", t):
        return "GM_PCT_RELATIVE"
    return None


FUNDING_FIXED = re.compile(r"\b(without (increasing|raising|changing|adding|more) (the )?funding|"
                           r"(keep|hold|maintain)\w* (the )?funding( \w+)? (unchanged|flat|fixed|the same|constant|as is)|"
                           r"funding (unchanged|fixed|flat|constant|stays?( the same)?)|no (extra|additional|more) funding|"
                           r"(keep|hold|maintain)\w* (the )?(existing |current )?funding)\b")
FUNDING_PROP = re.compile(r"\b(funding (proportionally|in proportion|follows?|with (the )?volume|scales?)|"
                          r"(increase|raise|scale|adjust)\w* (the )?funding (proportionally|in proportion|accordingly|too|as well))\b")


def levers_in(m: str) -> str | None:
    """Which quantities may change, when the user says so: SI | ST | BOTH."""
    if re.search(r"\bboth\b.{0,20}\b(si|st|sell)|\b(si|sell[- ]?in) and (st|sell[- ]?through)\b|\bboth levers\b", m):
        return "BOTH"
    if re.search(r"\b(only (the )?(si|sell[- ]?in)|(si|sell[- ]?in) only)\b", m):
        return "SI"
    if re.search(r"\b(only (the )?(st|sell[- ]?through)|(st|sell[- ]?through) only)\b", m):
        return "ST"
    return None


def distribution_in(m: str) -> str | None:
    if re.search(r"\b(weighted|past performance|performance[- ]based|based on (the )?(past|history|historical)|"
                 r"by (past )?performance|favou?r (the )?strong)\b", m):
        return "WEIGHTED"
    if re.search(r"\b(equal(ly)? (distribution|split|spread|share)|distribute equally|same % (for|across)|"
                 r"keep (the|today.?s) mix|equal)\b", m):
        return "EQUAL"
    return None


def funding_policy_in(m: str) -> str | None:
    if FUNDING_FIXED.search(m):
        return "FIXED"
    if FUNDING_PROP.search(m):
        return "PROPORTIONAL"
    return None


def parse_changes(msg: str, vocab: dict, allow_bare_target: bool = False, prefer_last_run: bool = False) -> list[dict]:
    """Message -> list of ParameterChange dicts (only what is stated)."""
    m = norm(re.sub(r"\+(?=\s*\d)", " by ", msg))          # "Dell +50K" = "Dell by 50K"
    out: list[dict] = []
    if funding_policy_in(m):
        # Funding is not optimised (yet): report that the phrase was not applied, and do not read it as a rule
        out.append({"field": "FUNDING_POLICY", "value": funding_policy_in(m)})
        m = FUNDING_PROP.sub(" ", FUNDING_FIXED.sub(" ", m))
    lv = levers_in(m)
    if lv:
        out.append({"field": "LEVERS", "value": lv})
    dist = distribution_in(m) if re.search(r"distribut|performance|weighted|mix", m) else None
    if dist:
        out.append({"field": "DISTRIBUTION", "value": dist})
    year = re.search(r"\bfy\s?(\d{2})\b", m)
    if year:
        out.append({"field": "PLANNING_YEAR", "value": f"FY{year.group(1)}"})
    if re.search(r"water[\s-]?level|top[\s-]?down", m):
        out.append({"field": "SCENARIO_TYPE", "value": "TOP_DOWN_ALLOCATION"})
    elif re.search(r"bottom[\s-]?up|forecast scenario", m):
        out.append({"field": "SCENARIO_TYPE", "value": "BOTTOM_UP_FORECAST"})
    name = re.search(r"\b(?:called|named)\s+['\"]?([^'\"]{3,60})['\"]?", msg, re.I)
    if name:
        out.append({"field": "SCENARIO_NAME", "value": name.group(1).strip()})

    # Water Level total target ("target of 4,890K units", "change the target to 5,000K").
    tgt = re.search(r"\btarget\b\D{0,25}?" + NUM + UNIT + r"(?!\s*%)", m)
    if not tgt and allow_bare_target:
        tgt = re.search(NUM + r"\s*(k|m|mn|million|thousand)\b(?!\s*%)", m) or re.search(NUM + r"()\s*units\b", m)
        if tgt and re.search(r"\bby\s*$", m[:tgt.start()]):
            tgt = None                     # "increase Dell by 50K" is a change, not a total target
    if tgt:
        out.append({"field": "TARGET_VALUE", "value": num(tgt.group(1)), "unit": (tgt.group(2) or "").upper() or None})
        if re.search(r"\b(si|sell[- ]?in)\b", m):
            out.append({"field": "TARGET_METRIC", "value": "SI_QTY"})
        elif re.search(r"\b(st|sell[- ]?through)\b", m):
            out.append({"field": "TARGET_METRIC", "value": "ST_QTY"})

    if re.search(r"\ball (the )?regions?\b|\bworldwide\b|\bglobal(ly)?\b|\bamd total\b|\bevery region\b", m):
        out.append({"field": "SCOPE_ALL"})
    keep_others = re.search(r"\b(?:all )?other (regions|customers|products|distributors)\b.{0,20}"
                            r"\b(unchanged|as is|at baseline|the same|flat|frozen)\b", m)
    if keep_others:
        # "+15% in North America while keeping other regions unchanged" -> optimise only the named members
        dim = keep_others.group(1)
        named = [(d, n) for d, n in mentions(m, vocab) if d == dim]
        if named:
            out.append({"field": "INCLUDE_ONLY", "scope": scope_spec(named)})
    only = re.search(r"\b(?:only|just)\s+(?:for\s+|in\s+)?(.+?)(?=$|[.;,]|\bwhile\b)", m)
    if only and mentions(only.group(1), vocab):
        out.append({"field": "INCLUDE_ONLY", "scope": scope_spec(mentions(only.group(1), vocab))})
    for ex in re.finditer(r"\b(exclude|excluding|except|drop)\s+(.+?)(?=$|[.;,]|\band\b|\bwhile\b)", m):
        ents = mentions(ex.group(2), vocab)
        out.append({"field": "EXCLUDE", "scope": scope_spec(ents) if ents else {"unknown": [ex.group(2).strip()]}})
    rem = re.search(r"\bremove\s+(?:the\s+)?(.+?)\s*(rule|limit|constraint|floor|cap|target|share|adjustment)\b", m)
    if rem:
        ents = mentions(rem.group(1), vocab)
        out.append({"field": "REMOVE_RULE", "metric": detect_metric(rem.group(0)) if rem.group(2) != "limit" else "SI_QTY",
                    "scope": scope_spec(ents)})
    for inc in re.finditer(r"\b(include|add back|bring back)\s+(.+?)(?=$|[.;,]|\band\b)", m):
        ents = mentions(inc.group(2), vocab)
        if ents:
            out.append({"field": "INCLUDE", "scope": scope_spec(ents)})

    prev_scope = None
    for cl in clauses(m):
        if re.search(r"\b(exclude|excluding|except|remove|only|just)\b", cl):
            continue
        ents = [e for e in mentions(cl, vocab)]
        scope = scope_spec(ents)
        metric = detect_metric(cl)
        pct = re.search(r"(-?\d+(?:\.\d+)?)\s*(%|percent)", cl)
        soft = bool(re.search(r"\b(if possible|ideally|where possible|preferably|prefer|try to|nice to have)\b", cl))
        # "+50K" / "by 50,000 units": an absolute change versus the reference
        delta = None if pct else re.search(r"(?:\bby\s+|\+)" + NUM + r"\s*(k|m|mn|million|thousand)?\s*(units)?\b", cl)
        if delta and (UP.search(cl) or DOWN.search(cl) or "+" in cl) and (ents or metric) and \
                not re.search(r"\btarget\b", cl):
            sign = -1 if DOWN.search(cl) and not UP.search(cl) else 1
            unit = (delta.group(2) or "").upper() or None
            out.append({"field": "ADD_RULE", "metric": metric if metric in ("SI_QTY", "ST_QTY", "SI_REVENUE",
                                                                             "ST_REVENUE", "FUNDING") else "SI_QTY",
                        "operator": "EQ", "value": sign * num(delta.group(1)), "unit": unit, "basis": "ABS_CHANGE",
                        "scope": scope, **({"priority": "SOFT"} if soft else {})})
            prev_scope = scope or prev_scope
            continue
        absval = re.search(r"\bto\s+" + NUM + r"\s*(k|m|mn|million|thousand|weeks?|wks?)?\b(?!\s*%)", cl)
        if scope is None and (re.search(r"\bregion'?s\b|\bthe region\b", cl)) and prev_scope and prev_scope.get("regions"):
            scope = {"regions": prev_scope["regions"], "customers": [], "products": [], "brands": []}
        elif scope is None and not re.search(r"\b(total|overall|all regions|across all)\b", cl):
            scope = prev_scope if metric and (GE_WORDS.search(cl) or LE_WORDS.search(cl)) else None

        if re.search(r"maximi[sz]e", cl):
            obj_metric = {"GM": "GM_PCT", "GM_PCT": "GM_PCT", "GM_USD": "GM_USD", "SI_REVENUE": "SI_REVENUE",
                          "ST_REVENUE": "SI_REVENUE"}.get(metric or "GM", "GM_PCT")
            out.append({"field": "OBJECTIVE", "objective_type": "MAXIMIZE", "metric": obj_metric, "scope": scope})
            prev_scope = scope
            continue
        if pct and re.search(r"\b(max(imum)? (limit|change)|limit|cap (the )?changes?|within|up to)\b", cl) \
                and metric in (None, "SI_QTY") and not re.search(r"\bshare\b", cl):
            out.append({"field": "ADD_RULE", "metric": "SI_QTY", "operator": "WITHIN", "value": abs(float(pct.group(1))),
                        "basis": "PCT_CHANGE", "scope": scope or prev_scope})
            continue
        if metric is None and ents and pct and (UP.search(cl) or DOWN.search(cl)):
            metric = "SI_QTY"     # "Increase EMEA by 5%" = volume
        elif metric is None and ents and pct and (GE_WORDS.search(cl) or LE_WORDS.search(cl)):
            metric = "SI_SHARE"   # "Keep EMEA at least 20%" = share of SI volume
        if metric is None:
            continue
        rule = {"field": "ADD_RULE", "metric": metric, "scope": scope}
        quarters = [q.upper() for q in QUARTER.findall(cl)]
        if quarters:
            rule["quarters"] = quarters
        of_base = re.search(r"(\d+(?:\.\d+)?)\s*%\s*of\s*(the\s+)?baseline", cl)
        equal_base = re.search(r"(equal to|at|as|above) (the )?baseline|baseline level|not (fall|go|drop) below (the )?baseline|"
                               r"below (the )?baseline", cl)
        if of_base:
            rule.update(operator="GE" if GE_WORDS.search(cl) or "below" in cl else "LE" if LE_WORDS.search(cl) else "EQ",
                        value=float(of_base.group(1)), basis="PCT_OF_BASELINE")
        elif pct and (GE_WORDS.search(cl) or LE_WORDS.search(cl)) and not re.search(r"\bby\b", cl):
            rule.update(operator="GE" if GE_WORDS.search(cl) else "LE", value=float(pct.group(1)), basis="ABSOLUTE")
        elif pct and re.search(r"\bby\b", cl):
            sign = -1 if DOWN.search(cl) and not UP.search(cl) else 1
            basis = "PCT_CHANGE"
            if metric == "SI_QTY" and prefer_last_run and not re.search(r"baseline", cl):
                basis = "PCT_CHANGE_VS_LAST_RUN"
            if metric == "GM_PCT" and re.search(r"point|pts|\bpp\b", cl):
                basis = "POINTS_CHANGE"
            rule.update(operator="EQ", value=sign * abs(float(pct.group(1))), basis=basis)
            if metric == "GM":
                rule["note"] = "Gross margin change: $ or % not specified"
        elif pct and re.search(r"\bto\b", cl):
            rule.update(operator="EQ", value=float(pct.group(1)), basis="ABSOLUTE")
        elif absval and metric in ("WOI", "SI_QTY", "ST_QTY", "EOH", "SI_REVENUE", "ST_REVENUE", "FUNDING"):
            rule.update(operator="LE" if LE_WORDS.search(cl) else "GE" if GE_WORDS.search(cl) else "EQ",
                        value=num(absval.group(1)), basis="ABSOLUTE",
                        unit=(absval.group(2) or "").upper() if (absval.group(2) or "").lower() in ("k", "m", "mn", "million", "thousand") else None)
        elif metric == "WOI" and re.search(NUM, cl) and (GE_WORDS.search(cl) or LE_WORDS.search(cl)):
            rule.update(operator="GE" if GE_WORDS.search(cl) else "LE", value=num(re.search(NUM, cl).group(1)), basis="ABSOLUTE")
        elif equal_base or (MAINTAIN.search(cl) and "baseline" in cl):
            ge = bool(GE_WORDS.search(cl) or re.search(r"at least|not (fall|go|drop|reduce)|below", cl))
            rule.update(operator="GE" if ge else "EQ", value=100 if ge else 0, basis="PCT_OF_BASELINE" if ge else "PCT_CHANGE")
        elif MAINTAIN.search(cl):
            rule.update(operator="EQ", value=0, basis="PCT_CHANGE")
        else:
            continue
        if rule["metric"] == "GM" and rule.get("operator") in ("GE", "LE") and rule.get("basis") == "ABSOLUTE":
            rule["metric"] = "GM_PCT"     # "minimum gross margin of 25%" is a GM% level, not ambiguous
        if rule["metric"] == "SI_QTY" and rule.get("operator") == "EQ" and rule.get("value") == 0 and \
                rule.get("basis") == "PCT_CHANGE" and not rule.get("scope"):
            out.append({"field": "VOLUME_ANCHOR", "value": "BASELINE"})   # "maintaining the baseline SI quantity"
            continue
        if soft:
            rule["priority"] = "SOFT"
        out.append(rule)
        prev_scope = rule.get("scope") or prev_scope
    return out


def answer_for_field(field: str, msg: str, vocab: dict, options: list | None = None) -> list[dict] | None:
    """Short answers to a pending clarification question. A number picks from the options actually shown."""
    m = norm(msg)
    m = re.sub(r"^(?:option|choice|number|no\.?)\s*(\d)\b\.?$", r"\1", m)        # "Option 3" -> "3"
    if field == "RULE_SCOPE":
        v = {"1": "SCOPE", "2": "TOTAL"}.get(m) or (
            "TOTAL" if re.search(r"\b(amd )?total\b|\bwhole\b|\ball of it\b|\bcarr", m)
            else "SCOPE" if re.search(r"\bonly\b|\bjust\b|\bregion", m) else None)
        if v:
            return [{"field": "RULE_SCOPE", "value": v}]
    if field == "LEVERS" and options and m.isdigit() and 1 <= int(m) <= len(options):
        from app.domain.validation import lever_from_option
        v = lever_from_option(options[int(m) - 1])
        if v:
            return [{"field": "LEVERS", "value": v}]
    if field == "TARGET_METRIC":
        if re.search(r"\b(si|sell[- ]?in)\b", m) or m == "1":
            return [{"field": "TARGET_METRIC", "value": "SI_QTY"}]
        if re.search(r"\b(st|sell[- ]?through)\b", m) or m == "2":
            return [{"field": "TARGET_METRIC", "value": "ST_QTY"}]
    if field == "TARGET_SCOPE":
        if re.search(r"\b(except|exclude|excluding|without|but not)\b", m):
            return [c for c in parse_changes(msg, vocab) if c["field"] == "EXCLUDE"] + [{"field": "SCOPE_ALL"}]
        ents = mentions(m, vocab)
        if ents and not re.search(r"\ball\b", m):
            return [{"field": "INCLUDE_ONLY", "scope": scope_spec(ents)}]
        if re.search(r"\b(all|yes|everything|every region|worldwide|global|total)\b", m):
            return [{"field": "SCOPE_ALL"}]
    if field == "VOLUME_ANCHOR":
        n = re.search(NUM + r"\s*(k|m|mn|million|thousand)\b", m)
        if n:
            return [{"field": "TARGET_VALUE", "value": num(n.group(1)), "unit": n.group(2).upper()},
                    {"field": "TARGET_METRIC", "value": "SI_QTY"}]
        if re.search(r"\b(keep|baseline|yes|same|maintain|current|1)\b", m):
            return [{"field": "VOLUME_ANCHOR", "value": "BASELINE"}]
    if field in ("TOTAL_VOLUME_TARGET", "SCENARIO_GOAL"):
        changes = parse_changes(msg, vocab, allow_bare_target=True)
        return changes or None
    if field == "PLANNING_YEAR":
        y = re.search(r"(?:fy\s?)?(20)?(\d{2})\b", m)
        if y:
            return [{"field": "PLANNING_YEAR", "value": f"FY{y.group(2)}"}]
    if field == "SCENARIO_TYPE":
        if re.search(r"water|top|allocation|optimi|^1$", m):
            return [{"field": "SCENARIO_TYPE", "value": "TOP_DOWN_ALLOCATION"}]
        if re.search(r"bottom|forecast|^2$", m):
            return [{"field": "SCENARIO_TYPE", "value": "BOTTOM_UP_FORECAST"}]
    if field == "GM_BASIS":
        basis = gm_basis(m) or {"1": "GM_USD", "2": "GM_PCT_POINTS", "3": "GM_PCT_RELATIVE"}.get(m)
        if basis:
            return [{"field": "GM_BASIS", "gm_basis": basis}]
    if field == "LEVERS":
        v = {"1": "SI", "2": "ST", "3": "BOTH"}.get(m) or levers_in(m) or (
            "BOTH" if re.search(r"\bboth\b", m) else "SI" if re.search(r"\b(si|sell[- ]?in|shipments?)\b", m)
            else "ST" if re.search(r"\b(st|sell[- ]?through|demand)\b", m) else None)
        if v:
            return [{"field": "LEVERS", "value": v}]
    if field == "DISTRIBUTION":
        v = {"1": "EQUAL", "2": "WEIGHTED"}.get(m) or distribution_in(m)
        if v:
            return [{"field": "DISTRIBUTION", "value": v}]
    return None


def scenario_refs(m: str, scenarios: list[dict]) -> list[dict]:
    """Scenario ids/names in text. "scenario 1102" is returned even if it does not
    exist, so the orchestrator can say so instead of guessing."""
    refs = []
    for sid in re.findall(r"(?:scenario\s*#?|#)\s*(\d{3,6})\b|\b(1\d{3})\b", m):
        v = int(sid[0] or sid[1])
        if (sid[0] or any(s["scenario_id"] == v for s in scenarios)) and {"scenario_id": v} not in refs:
            refs.append({"scenario_id": v})
    for s in scenarios:
        core = re.sub(r"\s+", " ", re.sub(r"\bfy\d{2}\b", "", s["name"].lower())).strip()
        if len(core) >= 4 and core in m and not any(r.get("scenario_id") == s["scenario_id"] for r in refs):
            refs.append({"scenario_id": s["scenario_id"], "name": s["name"]})
    return refs


def group_hint(m: str):
    for word, g in (("quarter", "quarter"), ("region", "region"), ("customer", "customer"), ("segment", "segment"),
                    ("distributor", "distributor"), ("disti", "distributor"), ("family", "family"),
                    ("brand", "brand"), ("product", "product"), ("sku", "product")):
        if re.search(rf"\b(by|per|each|across|which)\s+{word}s?\b|\b{word}[- ]level\b|\b{word}s\b", m):
            return g
    return None
