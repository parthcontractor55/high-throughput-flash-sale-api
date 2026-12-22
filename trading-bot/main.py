"""python main.py --mode paper | --mode replay --date YYYY-MM-DD --mock-brain"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from claude_brain import Brain, ClaudeBrain, MockBrain, slippage_ok
from config import ET, PROFILES, SYMBOLS, VARIANTS, Config, load_config, with_variant
from ibkr_client import FlattenError, IBKRClient, MinuteAggregator, next_boundary
from intermarket import MarketView
from market_calendar import SessionTimes, session_times, sessions_between
from pipeline import Pipeline
from replay_engine import ReplayEngine, Store
from report import summarize
from risk_manager import OpenRisk, RiskManager
from strategy_orb import Bar, Signal, State, SymbolData, SymbolState, runner_stop
from trade_logger import TradeLogger

log = logging.getLogger("main")


class LiveBot:
    def __init__(self, cfg: Config, brain: Brain, client: IBKRClient, logger: TradeLogger, t: SessionTimes) -> None:
        self.cfg, self.brain, self.ibkr, self.db, self.t = cfg, brain, client, logger, t
        self.key = t.day.isoformat()
        self.stop = asyncio.Event()
        self.agg = MinuteAggregator()
        self.data: dict[str, SymbolData] = {}
        self.states: dict[str, SymbolState] = {}
        self.trade_ids: dict[str, int] = {}
        self.sigs: dict[str, tuple[int, float, float, float]] = {}  # side, entry, risk per share, stop
        self.best: dict[str, float] = {}
        self.busy: set[str] = set()
        self.tasks: set[asyncio.Task[None]] = set()
        self.flattened = False

    def spawn(self, coro) -> None:  # type: ignore[no-untyped-def]
        task = asyncio.create_task(coro)
        self.tasks.add(task)

        def finished(x: asyncio.Task[None]) -> None:
            self.tasks.discard(x)
            if not x.cancelled() and x.exception():
                log.critical("background task failed", exc_info=x.exception())
        task.add_done_callback(finished)

    # ---- startup ----
    async def start(self) -> None:
        await self.ibkr.connect()
        await self.ibkr.qualify(SYMBOLS)
        log.info("volatility source: %s", await self.ibkr.subscribe_volatility())
        for s in SYMBOLS:
            minutes = await self.ibkr.minute_history(s, self.cfg.strategy.rvol_days + 1)
            daily = await self.ibkr.daily_history(s)
            days: dict[date, list[Bar]] = {}
            for b in minutes:
                days.setdefault(b.ts.date(), []).append(b)
            h = Store(1, {s: days}, {s: daily}).history(s, self.t.day, self.cfg)
            if h is None:
                raise RuntimeError(f"{s}: under 15 daily bars")
            self.data[s] = SymbolData(PROFILES[s], self.t, h)
            self.merge(s, days.get(self.t.day, []))
            self.states[s] = self.db.load_state(self.key, s)
        self.risk = RiskManager(self.cfg.risk, self.db.load_day(self.key, self.ibkr.equity()))
        self.pipe = Pipeline(self.cfg, self.data, self.states, self.risk)
        await self.reconcile()
        self.ibkr.on_bar5s = self.on_bar5s
        self.ibkr.subscribe()

    def merge(self, s: str, bars: list[Bar]) -> None:
        now = datetime.now(ET)
        for b in bars:
            if b.ts + timedelta(minutes=1) <= now:  # skip the minute still forming
                self.data[s].add_bar(b)

    async def backfill(self, s: str) -> None:
        self.merge(s, [b for b in await self.ibkr.minute_history(s, 1) if b.ts.date() == self.t.day])

    def on_bar5s(self, s: str, b: Bar) -> None:
        r = self.agg.add(s, b)
        if r:
            self.data[s].add_bar(r[0])
            if not r[1]:
                self.spawn(self.backfill(s))

    async def reconcile(self) -> None:
        """Match SQLite, positions and working orders before any new signal."""
        rows = {r["symbol"]: r for r in self.db.open_trades(self.key)}
        for s in SYMBOLS:
            pos, r = self.ibkr.position(s), rows.get(s)
            if r is None:
                if pos:
                    log.critical("%s: position %d is not ours; symbol locked for the day", s, pos)
                    self.states[s].lock()
                elif self.states[s].state in (State.PENDING_ENTRY, State.IN_POSITION):
                    self.states[s].state = State.READY  # crashed before an entry was recorded
                self.db.save_state(self.key, s, self.states[s])
                continue
            tid, side = int(r["id"]), int(r["side"])
            net, _, avg = self.ibkr.trade_result(tid)
            self.trade_ids[s] = tid
            entry = avg or r["entry"]
            self.sigs[s] = (side, entry, abs(entry - r["stop"]), r["stop"])
            self.best[s] = entry
            self.states[s].state = State.IN_POSITION
            if not await self.ibkr.cancel_confirmed(self.ibkr.working(tid, "-IN")):
                raise FlattenError(f"{s}: stale entry order would not cancel")
            if pos == 0:
                await self.ibkr.cancel_confirmed(self.ibkr.working(tid))
                self.finish(s, "closed_while_offline")
                continue
            if pos != net:
                log.critical("%s: broker position %d differs from journal %d; flattening", s, pos, net)
                await self.close(s, "reconcile_mismatch")
                continue
            covered = sum(int(t.order.totalQuantity) - int(t.orderStatus.filled or 0)
                          for t in self.ibkr.working(tid, "-SL"))
            if covered != abs(pos):
                log.warning("%s: %d of %d shares protected; rebuilding stop", s, covered, abs(pos))
                if not await self.ibkr.cancel_confirmed(self.ibkr.working(tid)):
                    raise FlattenError(f"{s}: could not rebuild protection")
                self.ibkr.protect(s, side, abs(pos), r["stop"], r["t2"], tid, "T2")
            self.risk.day.open[s] = OpenRisk(s, side, abs(entry - r["stop"]) * abs(pos))

    # ---- trading ----
    async def attempt(self, sig: Signal, view: MarketView, now: datetime) -> None:
        s, st = sig.symbol, self.states[sig.symbol]
        try:
            payload = self.pipe.payload(sig, view, now)
            v = await self.brain.decide(s, payload)
            self.db.log_decision(now, sig, v, payload)
            q = self.ibkr.quote(s)
            live = (q.ask if sig.side > 0 else q.bid) if q else 0.0
            if (not v.approved or q is None or q.halted or datetime.now(ET) >= self.t.entry_cutoff
                    or self.risk.day.halted or self.stop.is_set()
                    or not slippage_ok(sig.side, sig.entry, live, self.data[s].history.atr, sig.stop, self.cfg.brain)):
                st.to(State.READY)
                return
            sz = self.risk.size(PROFILES[s], live, sig.stop, v.risk_multiplier, self.ibkr.available_funds())
            dollars = abs(live - sig.stop) * sz.qty
            short_ok = sig.side > 0 or (q.shortable_shares or 0) >= sz.qty * self.cfg.execution.min_shortable_multiple
            if sz.qty == 0 or not short_ok or self.risk.block_reason(s, sig.side, dollars):
                st.to(State.READY)
                return
            tid = self.db.open_trade(self.key, sig, sz.qty, live, now, {"tranches": sz.tranches, **sig.features})
            self.trade_ids[s] = tid
            self.risk.day.open[s] = OpenRisk(s, sig.side, dollars)  # reserve before the first await
            tranches = self.ibkr.submit_brackets(sig, sz, tid, q, self.cfg.risk.funds_buffer)
            filled = await self.ibkr.settle_entry(sig, tid, tranches)
            _, _, avg = self.ibkr.trade_result(tid)
            total = sum(filled.values())
            if total == 0 and avg == 0:
                self.db.close_trade(tid, datetime.now(ET), 0.0, "unfilled")
                self.db.update_entry(tid, 0, live)
                self.risk.day.open.pop(s, None)
                del self.trade_ids[s]
                st.to(State.READY)
                return
            entry = avg or live
            if total:
                self.db.update_entry(tid, total, entry)
            self.sigs[s] = (sig.side, entry, abs(entry - sig.stop), sig.stop)
            self.best[s] = entry
            st.to(State.IN_POSITION)
        except Exception:
            log.critical("%s: entry failed; flattening", s, exc_info=True)
            if s in self.trade_ids:
                st.state = State.IN_POSITION
                self.sigs.setdefault(s, (sig.side, sig.entry, sig.risk, sig.stop))
                await self.close(s, "entry_error")
            else:
                st.state = State.READY
        finally:
            self.busy.discard(s)
            self.db.save_state(self.key, s, st)

    def finish(self, s: str, reason: str) -> None:
        tid = self.trade_ids.pop(s)
        _, pnl, _ = self.ibkr.trade_result(tid)
        now = datetime.now(ET)
        self.db.close_trade(tid, now, pnl, reason)
        self.risk.on_close(s, pnl)
        self.states[s].on_exit(now, self.sigs.pop(s)[0], pnl < 0, self.cfg.strategy, self.cfg.risk.max_trades_per_symbol)
        self.db.save_day(self.key, self.risk.day)
        self.db.save_state(self.key, s, self.states[s])
        log.info("%s closed: %s pnl=%.2f", s, reason, pnl)

    async def close(self, s: str, reason: str) -> None:
        await self.ibkr.flatten([s], self.trade_ids)
        await asyncio.sleep(1.0)  # commission reports trail executions
        if s in self.trade_ids:
            self.finish(s, reason)

    async def manage(self) -> None:
        """Detect finished trades and apply breakeven/trail."""
        for s in list(self.sigs):
            if s in self.busy:
                continue
            tid = self.trade_ids[s]
            side, entry, risk, stop = self.sigs[s]
            net, _, _ = self.ibkr.trade_result(tid)
            if net == 0 and self.ibkr.position(s) == 0:
                await self.ibkr.cancel_confirmed(self.ibkr.working(tid))
                await asyncio.sleep(1.0)  # commission reports trail executions
                self.finish(s, "bracket")
                continue
            t1_done = any(f.execution.orderRef.endswith("T1-TP") for f in self.ibkr.fills(tid)) and \
                not self.ibkr.working(tid, "T1-TP")
            bars = self.data[s].bars5(datetime.now(ET))
            if bars:
                self.best[s] = max(self.best[s], bars[-1].close) if side > 0 else min(self.best[s], bars[-1].close)
            new = runner_stop(side, entry, risk, stop, self.best[s], t1_done, self.cfg.strategy)
            if new != stop:
                self.ibkr.move_stop(tid, side, new)
                self.sigs[s] = (side, entry, risk, new)

    def unrealized(self) -> float:
        out = 0.0
        for s in self.sigs:
            q = self.ibkr.quote(s)
            net, cash, _ = self.ibkr.trade_result(self.trade_ids[s])
            out += cash + net * q.mid if q else 0.0
        return out

    async def flatten_all(self, reason: str) -> None:
        if self.tasks:  # let an entry in flight settle, so its shares are known
            await asyncio.wait(set(self.tasks), timeout=self.cfg.execution.entry_timeout_s + 15)
        for s in list(self.trade_ids):
            try:
                await self.close(s, reason)
            except FlattenError:
                log.critical("%s: MANUAL ACTION NEEDED, not verified flat; will retry", s)
        self.flattened = not self.trade_ids

    async def reconnect(self) -> None:
        wait = 2.0
        while not self.stop.is_set():
            try:
                await self.ibkr.connect()
                for s in SYMBOLS:
                    await self.backfill(s)
                self.ibkr.subscribe()
                log.warning("reconnected")
                return
            except (OSError, asyncio.TimeoutError, ConnectionError) as e:
                log.error("reconnect failed: %r", e)
                await asyncio.sleep(wait)
                wait = min(60.0, wait * 2)

    async def run(self) -> None:
        next_eval = next_boundary(datetime.now(ET))
        while not self.stop.is_set():
            await asyncio.sleep(1.0)
            if not self.ibkr.ib.isConnected():
                await self.reconnect()
                continue
            now = datetime.now(ET)
            if now >= self.t.flatten_at:
                await self.flatten_all("eod")
                if self.flattened:
                    log.info("flat for the day")
                    return
                continue
            await self.manage()
            if self.risk.check_breakers(self.unrealized()):
                self.db.save_day(self.key, self.risk.day)
                if self.trade_ids:
                    await self.flatten_all("circuit_breaker")
            self.db.snapshot(now, {s: q.mid for s in SYMBOLS if (q := self.ibkr.quote(s))})
            if now >= next_eval + timedelta(seconds=3):  # let the final 5s bar arrive
                asof, next_eval = next_eval, next_boundary(now)
                view = self.pipe.view(asof, self.ibkr.volatility_change_pct(), self.ibkr.vol_symbol or "NONE")
                for s in SYMBOLS:
                    if s in self.busy:
                        continue
                    sig = self.pipe.propose(s, asof, view, self.ibkr.quote(s))
                    if sig and view:
                        self.states[s].to(State.PENDING_ENTRY)
                        self.busy.add(s)
                        self.spawn(self.attempt(sig, view, asof))
                    self.db.save_state(self.key, s, self.states[s])


async def paper(cfg: Config) -> None:
    t = session_times(datetime.now(ET).date(), cfg.strategy)
    if t is None or datetime.now(ET) >= t.flatten_at:
        log.info("no tradeable session left today")
        return
    brain = ClaudeBrain(cfg.brain, today=lambda: datetime.now(ET).date())
    await brain.health_check()
    bot = LiveBot(cfg, brain, IBKRClient(cfg.execution), TradeLogger(cfg.db_path), t)
    for sg in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_running_loop().add_signal_handler(sg, bot.stop.set)
        except NotImplementedError:  # Windows event loops
            signal.signal(sg, lambda *_: bot.stop.set())
    try:
        await bot.start()
        await bot.run()
    finally:
        if bot.ibkr.ib.isConnected():
            await bot.flatten_all("shutdown")
            bot.ibkr.ib.disconnect()


async def replay(cfg: Config, a: argparse.Namespace) -> None:
    store = Store.load(Path(a.data_dir), a.bar_minutes)
    brain: Brain = MockBrain(a.mock_brain) if a.mock_brain else ClaudeBrain(
        replace(cfg.brain, symbol_cooldown_s=0, daily_call_cap=10**6, timeout_s=30.0))
    e = ReplayEngine(cfg, store, brain, TradeLogger(a.db), a.equity, a.cost_mult)
    start = date.fromisoformat(a.date or a.start)
    for d in sessions_between(start, date.fromisoformat(a.date or a.end)):
        await e.run_day(d)
    text = json.dumps(summarize(e, a.equity), indent=2)
    print(text)
    if a.out:
        Path(a.out).write_text(text + "\n")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=("paper", "replay"), required=True)
    p.add_argument("--date")
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--data-dir", default="data")
    p.add_argument("--bar-minutes", type=int, choices=(1, 5), default=1)
    p.add_argument("--mock-brain", nargs="?", const="approve", choices=("approve", "heuristic"))
    p.add_argument("--variant", choices=tuple(VARIANTS), default="default")
    p.add_argument("--equity", type=float, default=100_000.0)
    p.add_argument("--cost-mult", type=float, default=1.0, help="scale replay costs; 0 shows the gross edge")
    p.add_argument("--db", default=":memory:", help="replay journal; never the live DB_PATH")
    p.add_argument("--out")
    a = p.parse_args()
    if a.mode == "replay" and not (a.date or (a.start and a.end)):
        p.error("replay needs --date, or --start and --end")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = with_variant(load_config(), a.variant)
    asyncio.run(paper(cfg) if a.mode == "paper" else replay(cfg, a))


if __name__ == "__main__":
    main()
