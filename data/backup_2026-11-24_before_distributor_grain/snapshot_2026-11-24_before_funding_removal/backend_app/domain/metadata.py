"""
Business metadata registry.

Loaded from the dimension tables and METRIC_CATALOG. Provides:
  * the approved vocabulary (regions, customers, products, brands, metrics,
    quarters) that is shown to the LLM agents, and
  * deterministic name resolution ("north america", "HPI", "Ryzen 7 D770")
    -> Scope with a real key. Ambiguous or unknown names are returned as
    candidates so the orchestrator can ask instead of guessing.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from sqlalchemy import select

from app.persistence.models import (BaselineVersion, DimCustomer, DimFiscalQuarter, DimPartner, DimProduct,
                                    DimRegion, MetricCatalog)

# Resolution precedence when one name matches several levels with the same cells
# ("EMEA" region = "EMEA" mega region; brand "Threadripper PRO" = family "Threadripper PRO").
LEVEL_PRECEDENCE = ["PARTNER", "CUSTOMER", "REGION", "BRAND", "PRODUCT", "FAMILY", "SEGMENT", "MEGA_REGION",
                    "PARTNER_TIER"]
# level -> Scope list field (names) for the name-valued levels
NAME_LEVEL_FIELD = {"BRAND": "brands", "FAMILY": "families", "SEGMENT": "segments", "MEGA_REGION": "mega_regions",
                    "PARTNER_TIER": "partner_tiers"}
MEMBER_LEVEL_FIELD = {"REGION": "regions", "CUSTOMER": "customers", "PRODUCT": "products", "PARTNER": "partners"}


@dataclass
class Entity:
    """One resolved dimension member (level REGION / MEGA_REGION / CUSTOMER / SEGMENT / PRODUCT / BRAND / FAMILY /
    PARTNER (distributor) / PARTNER_TIER, or AMD_TOTAL)."""
    level: str
    key: int | None = None
    name: str | None = None


Scope = Entity  # backwards-compatible alias inside this module

# Note: plain English words ("in", "us") are deliberately NOT aliases.
REGION_ALIASES = {"na": "NA", "nam": "NA", "usa": "NA", "north america": "NA",
                  "latam": "LATAM", "latin america": "LATAM", "south america": "LATAM",
                  "emea": "EMEA", "europe": "EMEA",
                  "gc": "GC", "greater china": "GC", "china": "GC", "prc": "GC",
                  "apej": "APEJ", "apac": "APEJ", "apac excluding japan": "APEJ", "asia pacific excluding japan": "APEJ",
                  "japan": "JP", "jp": "JP", "india": "IN"}
CUSTOMER_ALIASES = {"hpi": "HP", "hewlett packard": "HP", "hp inc": "HP"}


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


@dataclass
class Resolution:
    scope: Entity | None
    candidates: list[str] = field(default_factory=list)
    text: str = ""


@dataclass
class MetadataRegistry:
    regions: dict[int, dict]
    customers: dict[int, dict]
    products: dict[int, dict]
    brands: list[str]
    metrics: dict[str, dict]
    quarters: list[dict]
    baselines: list[dict]
    partners: dict[int, dict] = field(default_factory=dict)     # distributors

    @property
    def families(self) -> list[str]:
        return sorted({p["family"] for p in self.products.values() if p.get("family")})

    @property
    def mega_regions(self) -> list[str]:
        return sorted({r["mega_region"] for r in self.regions.values() if r.get("mega_region")})

    @property
    def segments(self) -> list[str]:
        return sorted({c["segment"] for c in self.customers.values() if c.get("segment")})

    @property
    def partner_tiers(self) -> list[str]:
        return sorted({p["tier"] for p in self.partners.values() if p.get("tier")})

    # ------------------------------------------------------------------ loading
    @classmethod
    def load(cls, db) -> "MetadataRegistry":
        regions = {r.region_key: {"name": r.region_name, "code": r.region_code, "mega_region": r.mega_region}
                   for r in db.scalars(select(DimRegion).where(DimRegion.is_active == 1))}
        customers = {c.customer_key: {"name": c.customer_name, "segment": c.gtm_group, "category": c.customer_category}
                     for c in db.scalars(select(DimCustomer).where(DimCustomer.customer_key > 0))}
        products = {p.product_key: {"name": p.product_name, "brand": p.brand, "type": p.product_type,
                                    "family": p.product_family, "business_unit": p.business_unit}
                    for p in db.scalars(select(DimProduct).where(DimProduct.product_key > 0))}
        partners = {d.partner_key: {"name": d.partner_name, "tier": d.partner_tier, "region_key": d.partner_region_key}
                    for d in db.scalars(select(DimPartner).where(DimPartner.partner_key > 0))}
        metrics = {m.metric_code: {"name": m.metric_name, "unit": m.unit_of_measure, "aggregation": m.aggregation_rule,
                                   "description": m.metric_description, "storage": m.storage_mode}
                   for m in db.scalars(select(MetricCatalog).where(MetricCatalog.is_active == 1))}
        quarters = [{"key": q.quarter_key, "name": q.quarter_name, "fiscal_year": q.fiscal_year, "phase": q.quarter_phase,
                     "planning": bool(q.is_planning_period), "weeks": q.weeks_in_quarter}
                    for q in db.scalars(select(DimFiscalQuarter).order_by(DimFiscalQuarter.quarter_sequence))]
        baselines = [{"id": b.baseline_version_id, "name": b.baseline_name, "planning_year": b.planning_year,
                      "status": b.baseline_status, "as_of": b.data_as_of_date.isoformat(),
                      "current_quarter_key": b.current_quarter_key}
                     for b in db.scalars(select(BaselineVersion).order_by(BaselineVersion.baseline_version_id))]
        brands = sorted({p["brand"] for p in products.values() if p["brand"]})
        return cls(regions, customers, products, brands, metrics, quarters, baselines, partners)

    # ------------------------------------------------------------------ lookups
    def names(self) -> dict:
        """(level, key) -> display name, used when rebuilding scenario state."""
        out = {("REGION", k): v["name"] for k, v in self.regions.items()}
        out.update({("CUSTOMER", k): v["name"] for k, v in self.customers.items()})
        out.update({("PRODUCT", k): v["name"] for k, v in self.products.items()})
        out.update({("PARTNER", k): v["name"] for k, v in self.partners.items()})
        return out

    def vocabulary(self) -> dict:
        """Approved names shown to LLM agents (never raw tables)."""
        return {"regions": [v["name"] for v in self.regions.values()],
                "mega_regions": self.mega_regions,
                "customers": [v["name"] for v in self.customers.values()],
                "customer_segments": self.segments,
                "products": [v["name"] for v in self.products.values()],
                "brands": self.brands,
                "product_families": self.families,
                "distributors": [v["name"] for v in self.partners.values()],
                "distributor_tiers": self.partner_tiers,
                "metrics": {k: v["name"] for k, v in self.metrics.items()},
                "quarters": [q["name"] for q in self.quarters],
                "planning_years": sorted({b["planning_year"] for b in self.baselines}),
                "aliases": {**{a: self._region_name(c) for a, c in REGION_ALIASES.items()},
                            **CUSTOMER_ALIASES}}

    def _region_name(self, code: str) -> str:
        return next((v["name"] for v in self.regions.values() if v["code"] == code), code)

    def keyed_vocabulary(self) -> dict:
        """Vocabulary with keys - for the query planner, which must emit keys."""
        return {"regions": [{"key": k, "name": v["name"]} for k, v in self.regions.items()],
                "customers": [{"key": k, "name": v["name"], "segment": v["segment"]} for k, v in self.customers.items()],
                "products": [{"key": k, "name": v["name"], "brand": v["brand"], "family": v.get("family")}
                             for k, v in self.products.items()],
                "distributors": [{"key": k, "name": v["name"], "tier": v["tier"], "region_key": v["region_key"]}
                                 for k, v in self.partners.items()],
                "brands": self.brands, "segments": self.segments, "families": self.families,
                "mega_regions": self.mega_regions, "distributor_tiers": self.partner_tiers,
                "quarters": [{"key": q["key"], "name": q["name"], "fiscal_year": q["fiscal_year"], "phase": q["phase"]}
                             for q in self.quarters],
                "baselines": self.baselines}

    def planning_quarters(self, year: str) -> list[int]:
        return [q["key"] for q in self.quarters if q["fiscal_year"] == year and q["planning"]]

    def active_baseline(self, year: str) -> dict | None:
        active = [b for b in self.baselines if b["planning_year"] == year and b["status"] == "ACTIVE"]
        return active[-1] if active else None

    def weeks(self) -> dict[int, int]:
        return {q["key"]: q["weeks"] for q in self.quarters}

    def quarter_name(self, key: int) -> str:
        return next((q["name"] for q in self.quarters if q["key"] == key), str(key))

    def parse_quarter(self, text: str) -> int | None:
        """'FY27 Q3', 'Q3 FY27', '202703' -> 202703."""
        t = norm(text).replace(" ", "")
        if t.isdigit() and int(t) in {q["key"] for q in self.quarters}:
            return int(t)
        m = re.search(r"fy(\d{2})q([1-4])|q([1-4])fy(\d{2})", t)
        if not m:
            return None
        fy, qn = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        key = (2000 + int(fy)) * 100 + int(qn)
        return key if key in {q["key"] for q in self.quarters} else None

    # ------------------------------------------------------------------ resolution
    def _pool(self, level: str | None):
        """(level, key, display, [normalised names]) for matching."""
        pool = []
        if level in (None, "REGION"):
            for k, v in self.regions.items():
                names = [norm(v["name"]), norm(v["code"])] + [a for a, c in REGION_ALIASES.items() if c == v["code"]]
                pool.append(("REGION", k, v["name"], names))
        if level in (None, "CUSTOMER"):
            for k, v in self.customers.items():
                names = [norm(v["name"])] + [a for a, c in CUSTOMER_ALIASES.items() if c == v["name"]]
                pool.append(("CUSTOMER", k, v["name"], names))
        if level in (None, "PRODUCT"):
            for k, v in self.products.items():
                pool.append(("PRODUCT", k, v["name"], [norm(v["name"])]))
        if level in (None, "BRAND"):
            for b in self.brands:
                pool.append(("BRAND", None, b, [norm(b)]))
        if level in (None, "PARTNER"):
            for k, v in self.partners.items():
                n = norm(v["name"])
                pool.append(("PARTNER", k, v["name"], [n, n.replace("distributor", "disti")]))
        for lvl, names in (("FAMILY", self.families), ("SEGMENT", self.segments),
                           ("MEGA_REGION", self.mega_regions), ("PARTNER_TIER", self.partner_tiers)):
            if level in (None, lvl):
                for n in names:
                    extra = [norm(n) + " distributors"] if lvl == "PARTNER_TIER" else []
                    pool.append((lvl, None, n, [norm(n)] + extra))
        return pool

    FAMILY_WORDS = re.compile(r"\b(all|every|each|the|of|brands?|family|families|series|range|products?|skus?|level|"
                              r"starting|start|starts|begins?|beginning|with|names?|as well|aswell|too|also|include|"
                              r"including)\b|\*", re.I)

    def family(self, text: str, level: str | None = None) -> tuple[str, list[str]] | None:
        """A family of brands (or products) named by a prefix: 'all Ryzen', 'Ryzen brands',
        'brands starting with Ryzen', 'Ryzen*' -> every brand whose name starts with 'Ryzen'.
        None when the text is not a prefix of at least two names (or is itself an exact name)."""
        t = norm(self.FAMILY_WORDS.sub(" ", text or ""))
        if len(t) < 3:
            return None
        for lvl, names in (("BRAND", self.brands), ("PRODUCT", [p["name"] for p in self.products.values()])):
            if level not in (None, lvl):
                continue
            if any(norm(n) == t for n in names):
                return None                                   # an exact name, not a family
            hits = [n for n in names if norm(n).startswith(t + " ") or norm(n).startswith(t)]
            if len(hits) >= 2:
                return lvl, sorted(hits)
        return None

    def resolve(self, text: str, level: str | None = None) -> Resolution:
        """Exact name/code/alias match first, then a unique containment match,
        otherwise close matches as candidates (never a silent guess)."""
        t = norm(text)
        if not t:
            return Resolution(None, [], text)
        if t in ("all", "all regions", "amd total", "total", "everything", "worldwide", "global"):
            return Resolution(Scope(level="AMD_TOTAL"), [], text)
        pool = self._pool(level)
        exact = [p for p in pool if t in p[3]]
        # One name at several levels covering the same cells ("EMEA" region / mega region; "Threadripper PRO"
        # brand / family; "Ryzen 7" brand vs product prefix): the first level in LEVEL_PRECEDENCE wins.
        if len(exact) > 1:
            for lvl in LEVEL_PRECEDENCE:
                hits = [p for p in exact if p[0] == lvl]
                if len(hits) == 1 and (lvl != "PRODUCT" or not any(p[0] == "BRAND" for p in exact)):
                    exact = hits
                    break
        if len(exact) == 1:
            lvl, key, name, _ = exact[0]
            return Resolution(Scope(level=lvl, key=key, name=name), [], text)
        contains = [p for p in pool if any(t in n or (len(n) > 3 and n in t) for n in p[3])]
        if len(contains) == 1:
            lvl, key, name, _ = contains[0]
            return Resolution(Scope(level=lvl, key=key, name=name), [], text)
        candidates = [p[2] for p in (exact or contains)]
        if not candidates:
            all_names = {n: p[2] for p in pool for n in p[3]}
            candidates = sorted({all_names[n] for n in difflib.get_close_matches(t, list(all_names), n=5, cutoff=0.6)})
        if not candidates:
            # The user named the kind of thing ("product B"): offer that list instead of a fuzzy guess.
            for word, lvl in (("distributor", "PARTNER"), ("disti", "PARTNER"), ("partner", "PARTNER"),
                              ("product", "PRODUCT"), ("sku", "PRODUCT"), ("customer", "CUSTOMER"),
                              ("region", "REGION"), ("brand", "BRAND"), ("family", "FAMILY")):
                if word in t:
                    candidates = [p[2] for p in self._pool(lvl)][:12]
                    break
        return Resolution(None, candidates, text)

    def find_mentions(self, text: str) -> list[Entity]:
        """All dimension members mentioned in free text (longest names first)."""
        t = f" {norm(text)} "
        found, taken = [], []
        pool = sorted(self._pool(None), key=lambda p: -max(len(n) for n in p[3]))
        for lvl, key, name, names in pool:
            for n in sorted(names, key=len, reverse=True):
                if len(n) < 2:
                    continue
                idx = t.find(f" {n} ")
                start = idx + 1  # the separating space is shared with the next word
                if idx >= 0 and not any(a <= start < b for a, b in taken):
                    taken.append((start, start + len(n)))
                    found.append(Scope(level=lvl, key=key, name=name))
                    break
        return found
