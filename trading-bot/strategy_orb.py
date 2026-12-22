"""15m ORB: session data, state machine and Mode A/B/C detectors. Pure logic, no I/O."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from statistics import fmean

from config import StrategyConfig, SymbolProfile
from market_calendar import SessionTimes


@dataclass(frozen=True)
class Bar:
    ts: datetime  # bar start, ET
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def range(self) -> float:
        return self.high - self.low

    @property
    def upper_wick(self) -> float:
        return (self.high - max(self.open, self.close)) / self.range if self.range > 0 else 0.0

    @property
    def lower_wick(self) -> float:
        return (min(self.open, self.close) - self.low) / self.range if self.range > 0 else 0.0


@dataclass(frozen=True)
class DailyBar:
    high: float
    low: float
    close: float


def atr14(days: list[DailyBar]) -> float | None:
    """Mean true range of the last 14 completed sessions; needs 15 for the first previous close."""
    if len(days) < 15:
        return None
    d = days[-15:]
    return fmean(max(c.high, p.close) - min(c.low, p.close) for p, c in zip(d, d[1:]))


def ema(values: list[float], n: int) -> float:
    k, out = 2 / (n + 1), values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


@dataclass(frozen=True)
class History:
    """Everything known before today's open."""
    atr: float
    prev_close: float
    slot_volumes: dict[int, list[float]]  # minutes since open -> prior 5m-bar volumes
    seed_closes: list[float]              # prior-session 5m closes, to warm the EMAs
    ssr_carryover: bool = False           # prior session triggered Rule 201


@dataclass
class SymbolData:
    profile: SymbolProfile
    session: SessionTimes
    history: History
    base_minutes: int = 1
    _bars: dict[datetime, Bar] = field(default_factory=dict)
    _sorted: list[Bar] | None = None

    def add_bar(self, bar: Bar) -> None:
        """Upsert, so a backfill can overwrite partial live bars. Premarket and postmarket are dropped."""
        if self.session.open <= bar.ts < self.session.close:
            self._bars[bar.ts] = bar
            self._sorted = None

    def bars(self) -> list[Bar]:
        if self._sorted is None:
            self._sorted = [self._bars[t] for t in sorted(self._bars)]
        return self._sorted

    def bars5(self, asof: datetime) -> list[Bar]:
        """Completed 5m bars only."""
        groups: dict[int, list[Bar]] = {}
        for b in self.bars():
            groups.setdefault(int((b.ts - self.session.open).total_seconds() // 300), []).append(b)
        out = []
        for i in sorted(groups):
            start = self.session.open + timedelta(minutes=5 * i)
            if start + timedelta(minutes=5) <= asof:
                g = groups[i]
                out.append(Bar(start, g[0].open, max(b.high for b in g), min(b.low for b in g), g[-1].close,
                               sum(b.volume for b in g)))
        return out

    def orb(self, asof: datetime) -> tuple[float, float] | None:
        """(high, low) of 09:30:00-09:44:59; None until complete, or if any minute is missing."""
        if asof < self.session.orb_end:
            return None
        w = [b for b in self.bars() if b.ts < self.session.orb_end]
        if len(w) < 15 // self.base_minutes:
            return None
        return max(b.high for b in w), min(b.low for b in w)

    def vwap(self, asof: datetime) -> float | None:
        pv = vol = 0.0
        for b in self.bars():
            if b.ts + timedelta(minutes=self.base_minutes) <= asof:
                pv += (b.high + b.low + b.close) / 3 * b.volume
                vol += b.volume
        return pv / vol if vol > 0 else None

    def rvol(self, bar: Bar, min_days: int) -> float | None:
        past = self.history.slot_volumes.get(int((bar.ts - self.session.open).total_seconds() // 60), [])
        if len(past) < min_days or fmean(past) <= 0:
            return None
        return bar.volume / fmean(past)

    def gap_atr(self) -> float | None:
        b = self._bars.get(self.session.open)
        return (b.open - self.history.prev_close) / self.history.atr if b else None

    def ssr_active(self) -> bool:
        lows = [b.low for b in self._bars.values()]
        return self.history.ssr_carryover or bool(lows) and min(lows) <= 0.9 * self.history.prev_close


class State(str, Enum):
    WAITING_ORB = "WAITING_ORB"
    READY = "READY"
    PENDING_ENTRY = "PENDING_ENTRY"
    IN_POSITION = "IN_POSITION"
    COOLDOWN = "COOLDOWN"
    LOCKED_OUT_DAY = "LOCKED_OUT_DAY"


_ALLOWED = {
    State.WAITING_ORB: {State.READY, State.IN_POSITION, State.LOCKED_OUT_DAY},
    State.READY: {State.PENDING_ENTRY, State.IN_POSITION, State.LOCKED_OUT_DAY},
    State.PENDING_ENTRY: {State.READY, State.IN_POSITION, State.COOLDOWN, State.LOCKED_OUT_DAY},
    State.IN_POSITION: {State.COOLDOWN, State.LOCKED_OUT_DAY},
    State.COOLDOWN: {State.READY, State.LOCKED_OUT_DAY},
    State.LOCKED_OUT_DAY: set(),
}


@dataclass
class SymbolState:
    state: State = State.WAITING_ORB
    cooldown_until: datetime | None = None
    last_stop_ts: datetime | None = None
    last_stop_side: int = 0
    trades: int = 0

    def to(self, new: State) -> None:
        if new not in _ALLOWED[self.state]:
            raise ValueError(f"illegal transition {self.state.value} -> {new.value}")
        self.state = new

    def lock(self) -> None:
        self.state = State.LOCKED_OUT_DAY

    def tick(self, now: datetime, orb_ready: bool) -> None:
        if self.state is State.WAITING_ORB and orb_ready:
            self.to(State.READY)
        elif self.state is State.COOLDOWN and self.cooldown_until and now >= self.cooldown_until:
            self.to(State.READY)

    def on_exit(self, now: datetime, side: int, stopped: bool, cfg: StrategyConfig, max_trades: int) -> None:
        """Every exit cools down; a losing exit also arms the anti-flip lock."""
        self.trades += 1
        if stopped:
            self.last_stop_ts, self.last_stop_side = now, side
        if self.trades >= max_trades:
            self.to(State.LOCKED_OUT_DAY)
        else:
            self.cooldown_until = now + timedelta(minutes=cfg.cooldown_min)
            self.to(State.COOLDOWN)

    def flip_blocked(self, side: int, structure_ts: datetime, now: datetime, cfg: StrategyConfig) -> bool:
        """A reversal after a stop needs 3 new 5m bars and a setup that formed wholly after the stop."""
        if self.last_stop_ts is None or side == self.last_stop_side:
            return False
        return (now < self.last_stop_ts + timedelta(minutes=5 * cfg.fresh_bars_after_stop)
                or structure_ts < self.last_stop_ts)


@dataclass(frozen=True)
class Signal:
    symbol: str
    mode: str          # A, B, C1 (fakeout), C2 (boundary/VWAP rejection)
    side: int          # +1 long, -1 short
    entry: float
    stop: float
    t1: float
    t2: float
    structure_ts: datetime
    features: dict[str, float]

    @property
    def risk(self) -> float:
        return abs(self.entry - self.stop)


@dataclass(frozen=True)
class Context:
    """One symbol at one completed 5m bar."""
    symbol: str
    asof: datetime
    price: float
    vwap: float
    vwap_slope_atr: float
    momentum_atr: float
    orb_high: float
    orb_low: float
    atr: float
    ema9: float
    ema20: float
    rvol: float | None
    gap_atr: float
    bars5: list[Bar]

    @property
    def width(self) -> float:
        return self.orb_high - self.orb_low


def build_context(d: SymbolData, asof: datetime, cfg: StrategyConfig) -> Context | None:
    orb, vwap, bars = d.orb(asof), d.vwap(asof), d.bars5(asof)
    gap = d.gap_atr()
    if not orb or vwap is None or gap is None or not bars or bars[-1].ts + timedelta(minutes=5) != asof:
        return None  # missing or stale data never produces a signal
    atr = d.history.atr
    closes = d.history.seed_closes + [b.close for b in bars]
    past_vwap = d.vwap(max(asof - timedelta(minutes=15), d.session.open + timedelta(minutes=5))) or vwap
    ref = bars[-4].close if len(bars) >= 4 else bars[0].open
    return Context(d.profile.symbol, asof, bars[-1].close, vwap, (vwap - past_vwap) / atr,
                   (bars[-1].close - ref) / atr, orb[0], orb[1], atr, ema(closes, 9), ema(closes, 20),
                   d.rvol(bars[-1], cfg.rvol_min_days), gap, bars)


def _features(c: Context, sig_rr: float) -> dict[str, float]:
    b = c.bars5[-1]
    return {k: round(v, 3) for k, v in {
        "orb_atr": c.width / c.atr, "dist_vwap_atr": (c.price - c.vwap) / c.atr,
        "dist_orb_high_atr": (c.price - c.orb_high) / c.atr, "dist_orb_low_atr": (c.price - c.orb_low) / c.atr,
        "vwap_slope_atr_15m": c.vwap_slope_atr, "momentum_atr_15m": c.momentum_atr,
        "rvol_same_slot": c.rvol or 0.0, "upper_wick_ratio": b.upper_wick, "lower_wick_ratio": b.lower_wick,
        "body_ratio": abs(b.close - b.open) / b.range if b.range else 0.0,
        "ema9_minus_ema20_atr": (c.ema9 - c.ema20) / c.atr, "gap_atr": c.gap_atr, "rr_t2": sig_rr,
    }.items()}


def _make(c: Context, p: SymbolProfile, cfg: StrategyConfig, mode: str, side: int, stop: float, t2_cap: float | None,
          structure_ts: datetime) -> Signal | str:
    entry = c.price
    if (entry - stop) * side < p.min_stop_atr * c.atr:
        stop = entry - side * p.min_stop_atr * c.atr
    risk = (entry - stop) * side
    if risk > p.max_stop_atr * c.atr:
        return "stop_too_wide"
    t2 = entry + side * cfg.t2_r * risk
    if t2_cap is not None:
        if (t2_cap - entry) * side < cfg.min_mode_c_rr * risk:
            return "mode_c_rr"
        t2 = min(t2, t2_cap) if side > 0 else max(t2, t2_cap)
    rr = (t2 - entry) * side / risk
    return Signal(c.symbol, mode, side, entry, stop, entry + side * cfg.t1_r * risk, t2, structure_ts, _features(c, rr))


def detect(c: Context, p: SymbolProfile, cfg: StrategyConfig, allow_mode_c: bool) -> Signal | str:
    """A Signal, or the name of the first rule that failed."""
    w = c.width / c.atr
    if w < p.min_orb_atr:
        return "orb_too_narrow"
    if w > p.max_orb_atr:
        return "orb_too_wide"
    if len(c.bars5) < 4:
        return "no_post_orb_bar"
    if c.rvol is None:
        return "no_rvol_history"
    post, b = c.bars5[3:], c.bars5[-1]
    prev_close = c.bars5[-2].close
    buf = cfg.buffer_atr * c.atr
    for side, mode, level in ((1, "A", c.orb_high), (-1, "B", c.orb_low)):
        trig = level + side * buf
        if (b.close - trig) * side <= 0:
            continue
        fresh = (prev_close - trig) * side <= 0
        recent = post[-cfg.retest_lookback - 1:-1]
        near = b.low if side > 0 else b.high
        retest = (any((x.close - trig) * side > 0 for x in recent)
                  and (near - level) * side <= cfg.touch_atr * c.atr and (b.close - b.open) * side > 0)
        if not (fresh or retest):
            return "no_fresh_break"
        if c.rvol < p.rvol_min:
            return "breakout_low_rvol"
        if (c.price - c.vwap) * side <= 0 or c.vwap_slope_atr * side <= 0:
            return "vwap_misaligned"
        if (c.ema9 - c.ema20) * side <= 0 or (c.price - c.ema9) * side <= 0:
            return "ema_misaligned"
        if (b.upper_wick if side > 0 else b.lower_wick) > cfg.max_wick_ratio:
            return "wick_rejection"
        if (c.price - level) * side > p.max_chase_atr * c.atr:
            return "chasing"
        inside = level - side * 0.25 * c.width
        stop = min(b.low, inside) - buf if side > 0 else max(b.high, inside) + buf
        return _make(c, p, cfg, mode, side, stop, None, b.ts)

    if not c.orb_low < c.price < c.orb_high:
        return "in_buffer_zone"
    if not allow_mode_c:
        return "mode_c_trend_lockout"
    for side, level, far in ((-1, c.orb_high, c.orb_low), (1, c.orb_low, c.orb_high)):
        if (b.close - b.open) * side <= 0:
            continue
        # nearest obstacle: VWAP if it is still ahead of price, otherwise the opposite boundary
        cap = c.vwap if (c.vwap - c.price) * side > 0 else far
        outer = max if side < 0 else min
        pierces = [x for x in post[-cfg.fakeout_lookback - 1:]
                   if ((x.high if side < 0 else x.low) - (level - side * buf)) * -side > 0]
        if pierces and (c.price - level) * side >= cfg.fakeout_reentry_width * c.width:
            strong = [x for x in pierces if (x.close - level) * -side > 0 and x.volume > p.rvol_min * b.volume / c.rvol]
            if not strong:
                ext = outer((x.high if side < 0 else x.low) for x in pierces)
                return _make(c, p, cfg, "C1", side, ext - side * buf, cap, pierces[0].ts)
        wick = b.upper_wick if side < 0 else b.lower_wick
        tip = b.high if side < 0 else b.low
        if wick >= cfg.rejection_wick_ratio:
            at_edge = abs(tip - level) <= cfg.touch_atr * c.atr
            at_vwap = abs(tip - c.vwap) <= cfg.touch_atr * c.atr and (c.price - c.vwap) * side > 0
            if at_edge or at_vwap:
                return _make(c, p, cfg, "C2", side, tip - side * buf, cap, b.ts)
    return "no_setup"


def runner_stop(side: int, entry: float, risk: float, stop: float, best_close: float, t1_done: bool,
                cfg: StrategyConfig) -> float:
    """Breakeven after T1, then 1R behind the best 5m close once 2R is reached. Never loosens."""
    if not t1_done:
        return stop
    new = entry
    if (best_close - entry) * side >= cfg.trail_start_r * risk:
        new = best_close - side * cfg.trail_gap_r * risk
    return max(stop, new) if side > 0 else min(stop, new)
