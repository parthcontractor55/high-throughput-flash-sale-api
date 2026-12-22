"""Hierarchical confluence: SPY/QQQ/VIX, then NVDA, then PLTR. Lower tiers never veto higher ones."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from strategy_orb import Context, Signal


class Regime(str, Enum):
    ALIGNED_TREND_UP = "ALIGNED_TREND_UP"
    ALIGNED_TREND_DOWN = "ALIGNED_TREND_DOWN"
    BALANCED_RANGE = "BALANCED_RANGE"
    DIVERGENT_CHOP = "DIVERGENT_CHOP"


def bias(c: Context) -> int:
    """+1/-1 needs VWAP side, VWAP slope and 15m momentum to agree; otherwise 0."""
    for s in (1, -1):
        if (c.price - c.vwap) * s > 0 and c.vwap_slope_atr * s > 0 and c.momentum_atr * s > 0:
            return s
    return 0


def broke(c: Context) -> int:
    return 1 if c.price > c.orb_high else -1 if c.price < c.orb_low else 0


@dataclass(frozen=True)
class MarketView:
    regime: Regime
    contexts: dict[str, Context]
    nvda_isolated: bool
    vol_change_pct: float | None  # VIX or VIXY since the open; None = SPY/QQQ-only scoring
    vol_source: str


def classify(ctx: dict[str, Context], nvda_isolated: bool = False, vol_change_pct: float | None = None,
             vol_source: str = "NONE") -> MarketView | None:
    """None when either Tier 1 index is missing: the caller must not trade."""
    if "SPY" not in ctx or "QQQ" not in ctx:
        return None
    s, q = ctx["SPY"], ctx["QQQ"]
    total, breaks = bias(s) + bias(q), broke(s) + broke(q)
    regime = Regime.DIVERGENT_CHOP
    for sign, name in ((1, Regime.ALIGNED_TREND_UP), (-1, Regime.ALIGNED_TREND_DOWN)):
        vol_opposes = vol_change_pct is not None and vol_change_pct * sign > 3.0
        if total == 2 * sign and breaks * sign >= 1 and not vol_opposes:
            regime = name
    if regime is Regime.DIVERGENT_CHOP and broke(s) == 0 and broke(q) == 0 and bias(s) * bias(q) >= 0:
        regime = Regime.BALANCED_RANGE
    return MarketView(regime, ctx, nvda_isolated, vol_change_pct, vol_source)


def _supports(c: Context, side: int) -> bool:
    return (c.price - c.vwap) * side > 0 and c.momentum_atr * side > -0.02 and broke(c) != -side


def alignment_score(sig: Signal, v: MarketView) -> int:
    """0-100 weighted agreement of the other drivers."""
    weights = {"SPY": 40, "QQQ": 40, "NVDA": 0 if v.nvda_isolated else 20}
    use = {k: w for k, w in weights.items() if k != sig.symbol and k in v.contexts and w}
    return round(100 * sum(w for k, w in use.items() if _supports(v.contexts[k], sig.side)) / sum(use.values()))


def veto(sig: Signal, v: MarketView) -> str | None:
    """Name of the hard veto, or None."""
    against = Regime.ALIGNED_TREND_DOWN if sig.side > 0 else Regime.ALIGNED_TREND_UP
    if v.regime is against:
        return "veto_against_trend"
    if sig.mode.startswith("C"):
        if v.regime in (Regime.ALIGNED_TREND_UP, Regime.ALIGNED_TREND_DOWN):
            return "veto_mode_c_trend_day"
        others = [v.contexts[k] for k in ("SPY", "QQQ") if k != sig.symbol]
        return "veto_index_breaking_against" if any(broke(o) == -sig.side for o in others) else None
    if v.regime is Regime.DIVERGENT_CHOP and sig.symbol in ("NVDA", "PLTR"):
        return "veto_chop"
    for k in ("SPY", "QQQ"):
        if k != sig.symbol and not _supports(v.contexts[k], sig.side):
            return f"veto_{k.lower()}_not_aligned"
    if sig.symbol in ("SPY", "QQQ") and not v.nvda_isolated:
        n = v.contexts.get("NVDA")
        if n is None or not _supports(n, sig.side):
            return "veto_nvda_not_aligned"
    return None
