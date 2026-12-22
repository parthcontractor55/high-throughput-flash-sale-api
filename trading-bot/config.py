"""All thresholds. Values were set before any backtest and were not fitted to results."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
PAPER_PORTS = frozenset({7497, 4002})
PAPER_ACCOUNT_PREFIX = "DU"
SYMBOLS = ("SPY", "QQQ", "NVDA", "PLTR")


@dataclass(frozen=True)
class SymbolProfile:
    symbol: str
    tier: int
    is_index: bool
    min_orb_atr: float      # ORB height / ATR14
    max_orb_atr: float
    max_spread_bps: float
    rvol_min: float         # breakout-bar volume / same-slot average
    max_chase_atr: float
    min_stop_atr: float
    max_stop_atr: float
    max_gap_atr: float
    max_notional_pct: float
    half_spread_bps: float  # replay cost model
    slippage_bps: float     # replay cost model, per side


_INDEX = dict(is_index=True, min_orb_atr=0.12, max_orb_atr=0.70, max_spread_bps=2.0, rvol_min=1.10,
              max_chase_atr=0.15, min_stop_atr=0.08, max_stop_atr=0.40, max_gap_atr=1.50,
              max_notional_pct=1.00, half_spread_bps=0.15, slippage_bps=0.5)
_STOCK = dict(is_index=False, min_orb_atr=0.15, max_orb_atr=0.75, max_spread_bps=6.0, rvol_min=1.30,
              max_chase_atr=0.20, min_stop_atr=0.10, max_stop_atr=0.45, max_gap_atr=1.25,
              max_notional_pct=0.50, half_spread_bps=0.6, slippage_bps=1.5)
PROFILES: dict[str, SymbolProfile] = {
    "SPY": SymbolProfile("SPY", 1, **_INDEX),
    "QQQ": SymbolProfile("QQQ", 1, **_INDEX),
    "NVDA": SymbolProfile("NVDA", 2, **_STOCK),
    "PLTR": SymbolProfile("PLTR", 3, **_STOCK),
}


@dataclass(frozen=True)
class StrategyConfig:
    trade_symbols: tuple[str, ...] = SYMBOLS
    mode_c: bool = True
    buffer_atr: float = 0.02
    max_wick_ratio: float = 0.40        # adverse wick / bar range on a breakout bar
    retest_lookback: int = 6            # 5m bars
    fakeout_lookback: int = 3
    fakeout_reentry_width: float = 0.10  # close this far back inside, as a share of ORB width
    rejection_wick_ratio: float = 0.50
    touch_atr: float = 0.03
    min_mode_c_rr: float = 1.5
    max_spread_atr_pct: float = 0.02
    t1_r: float = 1.5
    t2_r: float = 3.0
    trail_start_r: float = 2.0
    trail_gap_r: float = 1.0
    cooldown_min: int = 15
    fresh_bars_after_stop: int = 3
    entry_cutoff_min: int = 60
    flatten_min: int = 10
    macro_before_min: int = 15
    macro_after_min: int = 30
    rvol_min_days: int = 5
    rvol_days: int = 14


@dataclass(frozen=True)
class RiskConfig:
    risk_pct: float = 0.005
    max_risk_pct: float = 0.01
    max_same_direction: int = 2
    max_open_risk_pct: float = 0.015
    daily_loss_r: float = 2.0
    daily_loss_pct: float = 0.015
    max_consecutive_losses: int = 3
    max_trades_per_symbol: int = 2
    funds_buffer: float = 1.05
    commission_per_share: float = 0.005
    commission_min: float = 1.00
    commission_max_pct: float = 0.01


@dataclass(frozen=True)
class BrainConfig:
    model: str = ""
    effort: str = "low"
    max_tokens: int = 2000
    timeout_s: float = 4.0
    min_confidence: int = 75
    symbol_cooldown_s: int = 300
    daily_call_cap: int = 30
    max_slip_atr: float = 0.04   # adverse move allowed during the round trip


@dataclass(frozen=True)
class ExecutionConfig:
    host: str = "127.0.0.1"
    port: int = 7497
    client_id: int = 17
    entry_offset_bps: float = 2.0
    entry_timeout_s: float = 20.0
    cancel_timeout_s: float = 10.0
    min_shortable_multiple: float = 10.0  # shares available / shares wanted


@dataclass(frozen=True)
class Config:
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    brain: BrainConfig = field(default_factory=BrainConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    db_path: str = "bot.sqlite3"
    macro_events: tuple[datetime, ...] = ()
    earnings_days: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def in_macro_blackout(self, now: datetime) -> bool:
        s = self.strategy
        return any(e - timedelta(minutes=s.macro_before_min) <= now <= e + timedelta(minutes=s.macro_after_min)
                   for e in self.macro_events)


_BREAKOUT = dict(trade_symbols=("SPY", "QQQ"), mode_c=False)
# Declared together before any of them was run. All: SPY/QQQ breakouts only, one trade per symbol per day.
VARIANTS: dict[str, StrategyConfig] = {
    "default": StrategyConfig(),
    "bo_same_exits": StrategyConfig(**_BREAKOUT),
    "bo_wide_targets": StrategyConfig(**_BREAKOUT, t1_r=3.0, t2_r=6.0, trail_start_r=4.0, trail_gap_r=2.0),
    "bo_hold_to_close": StrategyConfig(**_BREAKOUT, t1_r=50.0, t2_r=100.0),
}


def with_variant(cfg: Config, name: str) -> Config:
    if name == "default":
        return cfg
    return replace(cfg, strategy=VARIANTS[name], risk=replace(cfg.risk, max_trades_per_symbol=1))


def load_config(events_path: Path | None = None) -> Config:
    from dotenv import load_dotenv

    load_dotenv()
    raw = json.loads((events_path or Path(__file__).with_name("events.json")).read_text())
    return Config(
        brain=BrainConfig(model=os.getenv("CLAUDE_MODEL", ""), effort=os.getenv("CLAUDE_EFFORT", "low")),
        execution=ExecutionConfig(host=os.getenv("IBKR_HOST", "127.0.0.1"),
                                  port=int(os.getenv("IBKR_PORT", "7497")),
                                  client_id=int(os.getenv("IBKR_CLIENT_ID", "17"))),
        db_path=os.getenv("DB_PATH", "bot.sqlite3"),
        macro_events=tuple(datetime.fromisoformat(x).replace(tzinfo=ET) for x in raw["macro"]),
        earnings_days={k: tuple(v) for k, v in raw["earnings_reaction_days"].items()},
    )
