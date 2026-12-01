"""Number formatting shared by agents, previews and scripted explanations."""
from __future__ import annotations


def units(v) -> str:
    """4890000 -> '4,890K'; 1234 -> '1,234'."""
    if v is None:
        return "n/a"
    v = float(v)
    if abs(v) >= 10_000:
        return f"{v / 1000:,.0f}K"
    return f"{v:,.0f}"


def money(v) -> str:
    if v is None:
        return "n/a"
    v = float(v)
    if abs(v) >= 1e9:
        return f"${v / 1e9:,.2f}B"
    if abs(v) >= 1e6:
        return f"${v / 1e6:,.1f}M"
    return f"${v:,.0f}"


def pct(v, digits: int = 1) -> str:
    return "n/a" if v is None else f"{float(v):.{digits}f}%"


def signed(v, fmt=units) -> str:
    if v is None:
        return "n/a"
    s = fmt(abs(v))
    return ("+" if v >= 0 else "-") + s


def weeks(v) -> str:
    return "n/a" if v is None else f"{float(v):.1f} wk"
