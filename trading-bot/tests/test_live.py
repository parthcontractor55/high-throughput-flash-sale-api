"""LiveBot against a fake broker: entry, breakeven move, close, and restart reconciliation."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS

import main as m
from claude_brain import MockBrain
from config import ET, PROFILES, SYMBOLS, Config
from intermarket import Regime
from market_calendar import SessionTimes
from risk_manager import RiskManager
from strategy_orb import Bar, History, State, SymbolData
from test_core import FakeIB, client, ctx, sig
from trade_logger import TradeLogger


def fill(ib, trade, price):
    q = trade.order.totalQuantity
    side = "BOT" if trade.order.action == "BUY" else "SLD"
    trade.orderStatus.status, trade.orderStatus.filled = "Filled", q
    ib.pos += int(q) if side == "BOT" else -int(q)
    ib.fill_list.append(NS(execution=NS(orderRef=trade.order.orderRef, shares=q, price=price, side=side),
                           commissionReport=NS(commission=Decimal("1.0"))))


def make(db=None):
    now = datetime.now(ET)
    t = SessionTimes(now.date(), now - timedelta(hours=1), now + timedelta(hours=5), now - timedelta(minutes=45),
                     now + timedelta(hours=4), now + timedelta(hours=4, minutes=50))
    ib = FakeIB()
    c = client(ib)
    c.contracts = {s: NS(conId=1 if s == "SPY" else 99) for s in SYMBOLS}
    c.tickers["SPY"] = NS(bid=99.99, ask=100.0, halted=0, shortableShares=1e7)
    bot = m.LiveBot(Config(), MockBrain(), c, db or TradeLogger(), t)
    for s in SYMBOLS:
        bot.data[s] = SymbolData(PROFILES[s], t, History(10, 100, {}, []))
        bot.states[s] = bot.db.load_state(bot.key, s)
    bot.risk = RiskManager(bot.cfg.risk, bot.db.load_day(bot.key, 100_000))
    bot.pipe = m.Pipeline(bot.cfg, bot.data, bot.states, bot.risk)
    return bot, ib


VIEW = NS(contexts={s: ctx(s) for s in SYMBOLS}, regime=Regime.ALIGNED_TREND_UP, nvda_isolated=False,
          vol_change_pct=None, vol_source="NONE")


async def enter(bot, ib):
    bot.states["SPY"].state = State.PENDING_ENTRY
    task = asyncio.create_task(bot.attempt(sig(), VIEW, datetime.now(ET)))
    while len(ib.trades) < 6:
        await asyncio.sleep(0)
    for t in [ib.trades[0], ib.trades[3]]:
        fill(ib, t, 100.0)
    await task


def test_entry_breakeven_and_close():
    async def go():
        bot, ib = make()
        await enter(bot, ib)
        assert bot.states["SPY"].state is State.IN_POSITION and ib.pos == 500
        fill(ib, ib.trades[1], 101.5)            # T1 target
        ib.trades[2].orderStatus.status = "Cancelled"
        await bot.manage()
        assert float(ib.trades[5].order.auxPrice) == 100.0
        fill(ib, ib.trades[5], 100.0)            # runner stopped at breakeven
        ib.trades[4].orderStatus.status = "Cancelled"
        await bot.manage()
        row = bot.db.trades()[0]
        assert row["pnl"] == 250 * 1.5 - 4 and bot.risk.day.realized == row["pnl"]
        assert bot.states["SPY"].state is State.COOLDOWN and not bot.risk.day.open
    asyncio.run(go())


def test_unfilled_entry_returns_to_ready():
    async def go():
        bot, ib = make()
        bot.states["SPY"].state = State.PENDING_ENTRY
        await bot.attempt(sig(), VIEW, datetime.now(ET))
        assert bot.states["SPY"].state is State.READY and not ib.openTrades() and not bot.risk.day.open
    asyncio.run(go())


def test_restart_resumes_and_rebuilds_missing_stop():
    async def go():
        bot, ib = make()
        await enter(bot, ib)
        for t in ib.trades[1:3]:
            t.orderStatus.status = "Cancelled"   # T1 children vanished while offline
        again, _ = make(bot.db)
        again.ibkr.ib = ib
        await again.reconcile()
        assert again.states["SPY"].state is State.IN_POSITION and "SPY" in again.risk.day.open
        stops = [t for t in ib.openTrades() if t.order.orderType == "STP"]
        assert sum(int(t.order.totalQuantity) for t in stops) == 500
        await again.flatten_all("eod")
        assert ib.pos == 0 and again.flattened
    asyncio.run(go())


def test_unknown_position_locks_symbol():
    async def go():
        bot, ib = make()
        ib.pos = 10
        await bot.reconcile()
        assert bot.states["SPY"].state is State.LOCKED_OUT_DAY and not ib.trades
    asyncio.run(go())


def test_partial_minutes_trigger_backfill():
    async def go():
        bot, _ = make()
        asked = []

        async def hist(s, d):
            asked.append(s)
            return []
        bot.ibkr.minute_history = hist
        ts = bot.t.open.replace(second=55, microsecond=0) + timedelta(minutes=1)
        bot.on_bar5s("SPY", Bar(ts, 1, 1, 1, 1, 1))
        await asyncio.gather(*bot.tasks)
        assert asked == ["SPY"]
    asyncio.run(go())
