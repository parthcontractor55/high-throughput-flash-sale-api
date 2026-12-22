"""Sizing, exposure caps, circuit breakers and expectancy math."""
from __future__ import annotations

from dataclasses import dataclass, field
from math import floor

from config import RiskConfig, SymbolProfile


@dataclass(frozen=True)
class Sizing:
    qty: int
    t1_qty: int
    t2_qty: int  # 0 means single-tranche bracket

    @property
    def tranches(self) -> int:
        return 0 if self.qty == 0 else 1 if self.t2_qty == 0 else 2


def split(qty: int) -> Sizing:
    if qty < 2:
        return Sizing(max(qty, 0), max(qty, 0), 0)
    return Sizing(qty, qty - qty // 2, qty // 2)


@dataclass(frozen=True)
class OpenRisk:
    symbol: str
    side: int
    dollars: float


@dataclass
class DayRisk:
    start_equity: float
    realized: float = 0.0
    consecutive_losses: int = 0
    halted: str = ""
    open: dict[str, OpenRisk] = field(default_factory=dict)


class RiskManager:
    def __init__(self, cfg: RiskConfig, day: DayRisk) -> None:
        self.cfg, self.day = cfg, day

    @property
    def r_dollars(self) -> float:
        return self.day.start_equity * min(self.cfg.risk_pct, self.cfg.max_risk_pct)

    @property
    def daily_limit(self) -> float:
        """Whichever limit is tighter."""
        return min(self.cfg.daily_loss_r * self.r_dollars, self.cfg.daily_loss_pct * self.day.start_equity)

    def size(self, p: SymbolProfile, entry: float, stop: float, multiplier: float, available_funds: float) -> Sizing:
        dist = abs(entry - stop)
        if dist <= 0 or entry <= 0:
            return split(0)
        m = min(1.0, max(0.5, multiplier))
        return split(max(0, min(floor(self.r_dollars * m / dist),
                                floor(p.max_notional_pct * self.day.start_equity / entry),
                                floor(available_funds / self.cfg.funds_buffer / entry))))

    def block_reason(self, symbol: str, side: int, new_risk: float) -> str | None:
        if self.day.halted:
            return "halted"
        if symbol in self.day.open:
            return "already_open"
        if sum(o.side == side for o in self.day.open.values()) >= self.cfg.max_same_direction:
            return "correlated_cap"
        if sum(o.dollars for o in self.day.open.values()) + new_risk > self.cfg.max_open_risk_pct * self.day.start_equity:
            return "open_risk_cap"
        return None

    def on_close(self, symbol: str, pnl: float) -> None:
        self.day.open.pop(symbol, None)
        self.day.realized += pnl
        self.day.consecutive_losses = self.day.consecutive_losses + 1 if pnl < 0 else 0
        self.check_breakers(0.0)

    def check_breakers(self, unrealized: float) -> bool:
        """True when trading must stop for the day. The flag latches."""
        if not self.day.halted:
            if self.day.realized + unrealized <= -self.daily_limit:
                self.day.halted = "daily_loss"
            elif self.day.consecutive_losses >= self.cfg.max_consecutive_losses:
                self.day.halted = "consecutive_losses"
        return bool(self.day.halted)


def commission(cfg: RiskConfig, qty: int, price: float) -> float:
    if qty <= 0:
        return 0.0
    return min(max(cfg.commission_min, qty * cfg.commission_per_share), cfg.commission_max_pct * qty * price)


def expectancy(p1: float, q: float, cost_r: float, t1: float = 1.5, t2: float = 3.0) -> float:
    """p1 = P(T1 before stop); q = P(T2 before breakeven | T1). Half the size exits at each target."""
    return p1 * (0.5 * t1 + 0.5 * q * t2) - (1 - p1) - cost_r


def breakeven_p1(q: float, cost_r: float, t1: float = 1.5, t2: float = 3.0) -> float:
    return (1 + cost_r) / (1 + 0.5 * t1 + 0.5 * q * t2)
