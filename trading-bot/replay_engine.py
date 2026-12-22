"""Offline replay through the live decision path, with pessimistic fills."""
from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from claude_brain import Brain, slippage_ok
from config import ET, PROFILES, SYMBOLS, Config
from market_calendar import session_times
from pipeline import Pipeline, Quote
from risk_manager import OpenRisk, RiskManager, commission, split
from strategy_orb import Bar, DailyBar, History, Signal, State, SymbolData, SymbolState, atr14, runner_stop
from trade_logger import TradeLogger


@dataclass
class Store:
    base_minutes: int
    days: dict[str, dict[date, list[Bar]]]
    daily: dict[str, dict[date, DailyBar]]

    @classmethod
    def load(cls, folder: Path, base_minutes: int) -> "Store":
        """{SYM}_{n}m.csv has ts,open,high,low,close,volume (ts = bar start with offset); {SYM}_1d.csv has date."""
        days: dict[str, dict[date, list[Bar]]] = {}
        daily: dict[str, dict[date, DailyBar]] = {}
        for s in SYMBOLS:
            days[s] = {}
            with open(folder / f"{s}_{base_minutes}m.csv", newline="") as f:
                for r in csv.DictReader(f):
                    ts = datetime.fromisoformat(r["ts"]).astimezone(ET)
                    b = Bar(ts, *(float(r[k]) for k in ("open", "high", "low", "close", "volume")))
                    days[s].setdefault(ts.date(), []).append(b)
            with open(folder / f"{s}_1d.csv", newline="") as f:
                daily[s] = {date.fromisoformat(r["date"]): DailyBar(float(r["high"]), float(r["low"]), float(r["close"]))
                            for r in csv.DictReader(f)}
        return cls(base_minutes, days, daily)

    def history(self, symbol: str, day: date, cfg: Config) -> History | None:
        """Built only from sessions strictly before `day`."""
        past = [d for d in sorted(self.daily[symbol]) if d < day]
        bars = [self.daily[symbol][d] for d in past]
        atr = atr14(bars)
        if atr is None:
            return None
        slots: dict[int, list[float]] = {}
        seed: list[float] = []
        for d in [x for x in sorted(self.days[symbol]) if x < day][-cfg.strategy.rvol_days:]:
            t = session_times(d)
            if t is None:
                continue
            for b in SymbolData(PROFILES[symbol], t, History(1, 1, {}, []), self.base_minutes,
                                {b.ts: b for b in self.days[symbol][d]}).bars5(t.close):
                if t.open <= b.ts < t.close:
                    slots.setdefault(int((b.ts - t.open).total_seconds() // 60), []).append(b.volume)
                    seed.append(b.close)
        return History(atr, bars[-1].close, slots, seed[-40:], bars[-1].low <= 0.9 * bars[-2].close)


@dataclass
class Position:
    trade_id: int
    sig: Signal
    entry: float
    t1_qty: int
    t2_qty: int
    stop: float
    best_close: float
    fees: float
    gross: float = 0.0
    t1_done: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def qty(self) -> int:
        return self.t1_qty + self.t2_qty


def resolve_bar(p: Position, b: Bar, slip: float) -> list[tuple[str, int, float]]:
    """Exits inside one bar as (reason, qty, price).

    Stop beats target when both trade. Stops gap to the open. Targets need a trade-through of one cent. If T1 fills
    and the same bar also touched breakeven, the runner is assumed to have been stopped there.
    """
    s, out = p.sig.side, []
    adverse = b.low if s > 0 else b.high
    favorable = b.high if s > 0 else b.low
    if (adverse - p.stop) * s <= 0:
        worst = min(b.open, p.stop) if s > 0 else max(b.open, p.stop)
        return [("breakeven_or_trail" if p.t1_done else "stop", p.qty, worst - s * slip)]
    if not p.t1_done and (favorable - p.sig.t1) * s >= 0.01:
        out.append(("t1", p.t1_qty, p.sig.t1))
        if p.t2_qty and (adverse - p.entry) * s <= 0:
            out.append(("breakeven_or_trail", p.t2_qty, p.entry - s * slip))
            return out
    if p.t2_qty and (p.t1_done or out) and (favorable - p.sig.t2) * s >= 0.01:
        out.append(("t2", p.t2_qty, p.sig.t2))
    return out


class ReplayEngine:
    def __init__(self, cfg: Config, store: Store, brain: Brain, logger: TradeLogger, equity: float = 100_000.0,
                 cost_mult: float = 1.0) -> None:
        self.cfg, self.store, self.brain, self.log, self.equity = cfg, store, brain, logger, equity
        self.cost_mult = cost_mult  # scales spread, slippage and commission together
        self.funnel: Counter[str] = Counter()
        self.curve: list[tuple[date, float]] = []
        self.skipped: list[tuple[date, str]] = []

    async def run_day(self, day: date) -> None:
        t = session_times(day, self.cfg.strategy)
        if t is None:
            self.skipped.append((day, "market closed"))
            return
        data: dict[str, SymbolData] = {}
        for s in SYMBOLS:
            h = self.store.history(s, day, self.cfg)
            if h is None or day not in self.store.days[s]:
                self.skipped.append((day, f"{s}: no data or under 15 prior daily bars"))
                return
            data[s] = SymbolData(PROFILES[s], t, h, self.store.base_minutes)
        key = day.isoformat()
        risk = RiskManager(self.cfg.risk, self.log.load_day(key, self.equity))
        states = {s: SymbolState() for s in SYMBOLS}
        pipe = Pipeline(self.cfg, data, states, risk)
        feed = {s: {b.ts: b for b in self.store.days[s][day] if t.open <= b.ts < t.close} for s in SYMBOLS}
        pos: dict[str, Position] = {}
        pending: dict[str, tuple[Signal, float]] = {}
        last: dict[str, float] = {}
        flatten_next = ""
        step = timedelta(minutes=self.store.base_minutes)

        def cost(s: str, price: float) -> float:
            return self.cost_mult * price * (PROFILES[s].half_spread_bps + PROFILES[s].slippage_bps) / 1e4

        def apply(s: str, now: datetime, exits: list[tuple[str, int, float]]) -> None:
            p = pos[s]
            for reason, qty, price in exits:
                p.gross += (price - p.entry) * p.sig.side * qty
                p.fees += self.cost_mult * commission(self.cfg.risk, qty, price)
                p.reasons.append(reason)
                if reason == "t1":
                    p.t1_qty, p.t1_done, p.stop = 0, True, p.entry
                elif reason == "t2":
                    p.t2_qty = 0
                else:
                    p.t1_qty = p.t2_qty = 0
            if p.qty == 0:
                pnl = p.gross - p.fees
                risk.on_close(s, pnl)
                self.log.close_trade(p.trade_id, now, pnl, "+".join(p.reasons))
                states[s].on_exit(now, p.sig.side, pnl < 0, self.cfg.strategy, self.cfg.risk.max_trades_per_symbol)
                del pos[s]

        now = t.open
        while now < t.close:
            bars = {s: feed[s][now] for s in SYMBOLS if now in feed[s]}
            # 1. orders that act at this bar's open
            if (now >= t.flatten_at or flatten_next) and pos:
                for s in [x for x in pos if x in bars]:
                    px = bars[s].open - pos[s].sig.side * cost(s, bars[s].open)
                    apply(s, now, [(flatten_next or "eod", pos[s].qty, px)])
            for s, (sig, mult) in list(pending.items()):
                del pending[s]
                b = bars.get(s)
                atr = data[s].history.atr
                fill = b.open + sig.side * cost(s, b.open) if b else 0.0
                ok = (b is not None and now < t.flatten_at and not risk.day.halted
                      and slippage_ok(sig.side, sig.entry, b.open, atr, sig.stop, self.cfg.brain))
                sz = risk.size(PROFILES[s], fill, sig.stop, mult, risk.day.start_equity) if ok else split(0)
                dollars = abs(fill - sig.stop) * sz.qty
                if sz.qty == 0 or risk.block_reason(s, sig.side, dollars):
                    pipe.funnel["entry_aborted_slippage_or_risk"] += 1
                    states[s].to(State.READY)
                    continue
                tid = self.log.open_trade(key, sig, sz.qty, fill, now, {"tranches": sz.tranches, **sig.features})
                fees = self.cost_mult * sum(commission(self.cfg.risk, q, fill) for q in (sz.t1_qty, sz.t2_qty))
                pos[s] = Position(tid, sig, fill, sz.t1_qty, sz.t2_qty, sig.stop, fill, fees)
                risk.day.open[s] = OpenRisk(s, sig.side, dollars)
                states[s].to(State.IN_POSITION)
            # 2. the bar trades
            end = now + step
            for s, b in bars.items():
                if s in pos:
                    apply(s, end, resolve_bar(pos[s], b, cost(s, b.close)))
                data[s].add_bar(b)
                last[s] = b.close
            # 3. the bar has closed: marks, breakers, new signals
            self.log.snapshot(end, last)
            unreal = sum(p.gross - p.fees + (last[s] - p.entry) * p.sig.side * p.qty for s, p in pos.items())
            flatten_next = "circuit_breaker" if risk.check_breakers(unreal) else ""
            if int((end - t.open).total_seconds()) % 300 == 0:
                for s, p in pos.items():
                    p.best_close = max(p.best_close, last[s]) if p.sig.side > 0 else min(p.best_close, last[s])
                    p.stop = runner_stop(p.sig.side, p.entry, abs(p.entry - p.sig.stop), p.stop, p.best_close,
                                         p.t1_done, self.cfg.strategy)
                if t.orb_end < end <= t.entry_cutoff:
                    view = pipe.view(end)
                    for s in SYMBOLS:
                        half = last.get(s, 0.0) * PROFILES[s].half_spread_bps / 1e4
                        sig2 = pipe.propose(s, end, view, Quote(last[s] - half, last[s] + half) if s in last else None)
                        if sig2 is None or view is None:
                            continue
                        payload = pipe.payload(sig2, view, end)
                        v = await self.brain.decide(s, payload)
                        self.log.log_decision(end, sig2, v, payload)
                        if v.approved:
                            states[s].to(State.PENDING_ENTRY)
                            pending[s] = (sig2, v.risk_multiplier)
                        else:
                            pipe.funnel["brain_reject"] += 1
            now = end
        for s in list(pos):  # only if the feed ended early
            apply(s, now, [("data_end", pos[s].qty, last[s] - pos[s].sig.side * cost(s, last[s]))])
        self.log.save_day(key, risk.day)
        self.equity += risk.day.realized
        self.curve.append((day, self.equity))
        self.funnel.update(pipe.funnel)
