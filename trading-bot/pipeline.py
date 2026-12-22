"""The one deterministic decision path, shared by live and replay."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from config import Config
from intermarket import MarketView, Regime, alignment_score, classify, veto
from risk_manager import RiskManager
from strategy_orb import Context, Signal, State, SymbolData, SymbolState, build_context, detect


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    halted: bool = False
    shortable_shares: float | None = None

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> float:
        return self.ask - self.bid


class Pipeline:
    def __init__(self, cfg: Config, data: dict[str, SymbolData], states: dict[str, SymbolState],
                 risk: RiskManager) -> None:
        self.cfg, self.data, self.states, self.risk = cfg, data, states, risk
        self.funnel: Counter[str] = Counter()

    def event_day(self, symbol: str, gap_atr: float) -> bool:
        d = self.data[symbol]
        return (d.session.day.isoformat() in self.cfg.earnings_days.get(symbol, ())
                or abs(gap_atr) > d.profile.max_gap_atr)

    def view(self, now: datetime, vol_change: float | None = None, vol_source: str = "NONE") -> MarketView | None:
        ctx: dict[str, Context] = {}
        for s, d in self.data.items():
            c = build_context(d, now, self.cfg.strategy)
            if c:
                ctx[s] = c
        nvda = ctx.get("NVDA")
        return classify(ctx, bool(nvda and self.event_day("NVDA", nvda.gap_atr)), vol_change, vol_source)

    def propose(self, symbol: str, now: datetime, v: MarketView | None, q: Quote | None) -> Signal | None:
        r = self._propose(symbol, now, v, q)
        self.funnel["signal" if isinstance(r, Signal) else r] += 1
        return r if isinstance(r, Signal) else None

    def _propose(self, symbol: str, now: datetime, v: MarketView | None, q: Quote | None) -> Signal | str:
        d, st, s = self.data[symbol], self.states[symbol], self.cfg.strategy
        st.tick(now, d.orb(now) is not None)
        if symbol not in s.trade_symbols:
            return "symbol_not_traded"
        if st.state is not State.READY:
            return f"state_{st.state.value.lower()}"
        if self.risk.day.halted:
            return "halted_day"
        if not d.session.orb_end < now <= d.session.entry_cutoff:
            return "outside_window"
        if self.cfg.in_macro_blackout(now):
            return "macro_blackout"
        if v is None or symbol not in v.contexts:
            return "missing_market_data"
        c = v.contexts[symbol]
        if self.event_day(symbol, c.gap_atr):
            return "earnings_or_gap"
        trend = v.regime in (Regime.ALIGNED_TREND_UP, Regime.ALIGNED_TREND_DOWN)
        sig = detect(c, d.profile, s, s.mode_c and not trend)
        if isinstance(sig, str):
            return sig
        if st.flip_blocked(sig.side, sig.structure_ts, now, s):
            return "anti_flip"
        if reason := veto(sig, v):
            return reason
        if q is None or q.halted:
            return "no_quote_or_halted"
        if q.spread / q.mid * 1e4 > d.profile.max_spread_bps or q.spread > s.max_spread_atr_pct * c.atr:
            return "spread_too_wide"
        if sig.side < 0 and d.ssr_active():
            return "ssr_active"
        if reason := self.risk.block_reason(symbol, sig.side, self.risk.r_dollars * 0.5):
            return reason
        return sig

    def payload(self, sig: Signal, v: MarketView, now: datetime) -> dict[str, Any]:
        c, day = v.contexts[sig.symbol], self.risk.day
        return {
            "symbol": sig.symbol, "mode": sig.mode, "side": "LONG" if sig.side > 0 else "SHORT",
            "time_et": now.strftime("%H:%M"), "entry": round(sig.entry, 2), "stop": round(sig.stop, 2),
            "t1": round(sig.t1, 2), "t2": round(sig.t2, 2), "orb_high": c.orb_high, "orb_low": c.orb_low,
            "vwap": round(c.vwap, 2), "features": sig.features, "engine_regime": v.regime.value,
            "alignment_score": alignment_score(sig, v), "vol_source": v.vol_source,
            "vol_change_pct": v.vol_change_pct,
            "peers": {k: {"above_vwap": x.price > x.vwap, "momentum_atr": round(x.momentum_atr, 3),
                          "outside_orb": 1 if x.price > x.orb_high else -1 if x.price < x.orb_low else 0}
                      for k, x in v.contexts.items() if k != sig.symbol},
            "open_risk_pct": round(100 * sum(o.dollars for o in day.open.values()) / day.start_equity, 3),
            "day_pnl_pct": round(100 * day.realized / day.start_equity, 3),
            "minutes_to_close": int((self.data[sig.symbol].session.close - now).total_seconds() // 60),
            "bars_5m": [[b.ts.strftime("%H:%M"), round(b.open, 2), round(b.high, 2), round(b.low, 2),
                         round(b.close, 2), int(b.volume)] for b in c.bars5[-12:]],
        }
