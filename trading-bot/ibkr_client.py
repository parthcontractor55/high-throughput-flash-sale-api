"""Thin ib_async 3.x adapter: paper lock, data, brackets, protection and cancel-then-flatten."""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ib_async import IB, Contract, Index, Order, OrderStatus, Stock, Trade

from config import ET, PAPER_ACCOUNT_PREFIX, PAPER_PORTS, ExecutionConfig
from pipeline import Quote
from risk_manager import Sizing
from strategy_orb import Bar, DailyBar, Signal

log = logging.getLogger("ibkr")
REF = "ORB"


class PaperLockError(RuntimeError):
    """The connection is not provably a paper account."""


class FlattenError(RuntimeError):
    """A flat position could not be verified."""


def assert_paper(port: int, accounts: list[str]) -> None:
    if port not in PAPER_PORTS:
        raise PaperLockError(f"port {port} is not a paper port {sorted(PAPER_PORTS)}")
    if not accounts or not all(a.startswith(PAPER_ACCOUNT_PREFIX) for a in accounts):
        raise PaperLockError("every connected account must start with DU")


def num(x: Any, positive: bool = True) -> float | None:
    """Decimal, sentinel (-1, 0, nan, None) or Double.MAX to float | None."""
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or abs(f) > 1e300 or (positive and f <= 0):
        return None
    return f


def px(x: float) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"))


def done(t: Trade) -> bool:
    return t.orderStatus.status in OrderStatus.DoneStates


def ref(trade_id: int, leg: str) -> str:
    return f"{REF}|{trade_id}|{leg}"


@dataclass
class Tranche:
    name: str
    qty: int
    parent: Trade
    target: Trade
    stop: Trade


class IBKRClient:
    def __init__(self, cfg: ExecutionConfig, ib: Any = None) -> None:
        self.cfg = cfg
        self.ib: Any = ib if ib is not None else IB()
        self.contracts: dict[str, Contract] = {}
        self.tickers: dict[str, Any] = {}
        self.streams: list[Any] = []
        self.vol_symbol: str | None = None
        self.on_bar5s: Callable[[str, Bar], None] = lambda s, b: None

    # ---- safety ----
    def gate(self) -> None:
        """Called at startup and before every order."""
        try:
            if not self.ib.isConnected():
                raise PaperLockError("not connected")
            assert_paper(self.cfg.port, self.ib.managedAccounts())
        except PaperLockError as e:
            log.critical("PAPER LOCK: %s", e)
            raise

    def place(self, contract: Contract, order: Order) -> Trade:
        self.gate()
        order.account = self.ib.managedAccounts()[0]
        return self.ib.placeOrder(contract, order)

    # ---- connection and data ----
    async def connect(self) -> None:
        if self.cfg.port not in PAPER_PORTS:  # refuse before opening a socket
            log.critical("PAPER LOCK: port %s refused", self.cfg.port)
            raise PaperLockError(f"port {self.cfg.port} is not a paper port")
        await self.ib.connectAsync(self.cfg.host, self.cfg.port, clientId=self.cfg.client_id, timeout=15,
                                   raiseSyncErrors=True)
        try:
            self.gate()
        except PaperLockError:
            self.ib.disconnect()
            raise

    async def qualify(self, symbols: tuple[str, ...]) -> None:
        res = await self.ib.qualifyContractsAsync(*[Stock(s, "SMART", "USD", primaryExchange="ARCA" if s == "SPY"
                                                          else "NASDAQ") for s in symbols])
        for s, c in zip(symbols, res, strict=True):
            if not isinstance(c, Contract) or not c.conId:
                raise RuntimeError(f"could not qualify {s}")
            self.contracts[s] = c

    async def subscribe_volatility(self) -> str:
        """VIX, then VIXY, then nothing. Never raises."""
        for name, c in (("VIX", Index("VIX", "CBOE", "USD")), ("VIXY", Stock("VIXY", "SMART", "USD"))):
            try:
                q = (await self.ib.qualifyContractsAsync(c))[0]
                if not isinstance(q, Contract):
                    continue
                t = self.ib.reqMktData(q, "", False, False)
                for _ in range(20):
                    if num(t.last) or num(t.close):
                        self.tickers[name], self.vol_symbol = t, name
                        return name
                    await asyncio.sleep(0.25)
                self.ib.cancelMktData(q)
            except Exception as e:  # volatility is optional context
                log.warning("%s unavailable: %r", name, e)
        self.vol_symbol = None
        return "NONE"

    def volatility_change_pct(self) -> float | None:
        t = self.tickers.get(self.vol_symbol or "")
        last, op = (num(t.last), num(t.open)) if t is not None else (None, None)
        return round(100 * (last / op - 1), 2) if last and op else None

    def subscribe(self) -> None:
        for b in self.streams:
            self.ib.cancelRealTimeBars(b)
        self.streams.clear()
        for s, c in self.contracts.items():
            self.tickers[s] = self.ib.reqMktData(c, "236", False, False)
            bars = self.ib.reqRealTimeBars(c, 5, "TRADES", True)
            bars.updateEvent += self._bar_handler(s)
            self.streams.append(bars)

    def _bar_handler(self, symbol: str) -> Callable[[Any, bool], None]:
        def on_update(bars: Any, has_new: bool) -> None:
            b = bars[-1]
            v = [num(x) for x in (b.open, b.high, b.low, b.close)]
            if has_new and None not in v:
                self.on_bar5s(symbol, Bar(b.time.astimezone(ET), *v, num(b.volume, positive=False) or 0.0))
            del bars[:-10]
        return on_update

    async def _history(self, symbol: str, duration: str, size: str) -> list[Any]:
        return list(await self.ib.reqHistoricalDataAsync(self.contracts[symbol], "", duration, size, "TRADES",
                                                         useRTH=True, formatDate=2))

    async def minute_history(self, symbol: str, days: int) -> list[Bar]:
        out = []
        for b in await self._history(symbol, f"{days} D", "1 min"):
            v = [num(x) for x in (b.open, b.high, b.low, b.close)]
            if None not in v:
                out.append(Bar(b.date.astimezone(ET), *v, num(b.volume, positive=False) or 0.0))
        return out

    async def daily_history(self, symbol: str) -> dict[Any, DailyBar]:
        return {b.date: DailyBar(float(b.high), float(b.low), float(b.close))
                for b in await self._history(symbol, "30 D", "1 day")}

    def quote(self, symbol: str) -> Quote | None:
        t = self.tickers.get(symbol)
        if t is None:
            return None
        bid, ask = num(t.bid), num(t.ask)
        if bid is None or ask is None or ask < bid:
            return None
        return Quote(bid, ask, (num(t.halted) or 0) > 0, num(t.shortableShares, positive=False))

    def _account(self, tag: str) -> float | None:
        for v in self.ib.accountValues():
            if v.tag == tag and v.currency == "USD":
                return num(v.value, positive=False)
        return None

    def equity(self) -> float:
        v = self._account("NetLiquidation")
        if v is None or v <= 0:
            raise RuntimeError("NetLiquidation unavailable")
        return v

    def available_funds(self) -> float:
        return self._account("AvailableFunds") or 0.0

    # ---- orders ----
    def _child(self, kind: str, side: int, qty: int, price: float, r: str, **kw: Any) -> Order:
        o = Order(action="SELL" if side > 0 else "BUY", totalQuantity=Decimal(qty), orderType=kind, tif="DAY",
                  orderRef=r, **kw)
        if kind == "LMT":
            o.lmtPrice = px(price)
        else:
            o.auxPrice = px(price)
        return o

    def submit_brackets(self, sig: Signal, sz: Sizing, trade_id: int, q: Quote, funds_buffer: float) -> list[Tranche]:
        """One or two transmit-chained brackets. Nothing reaches the market until each final leg."""
        self.gate()
        raw = q.ask * (1 + self.cfg.entry_offset_bps / 1e4) if sig.side > 0 else q.bid * (1 - self.cfg.entry_offset_bps / 1e4)
        if sz.qty <= 0 or sz.qty * raw * funds_buffer > self.available_funds():
            log.critical("insufficient AvailableFunds for %s x%d", sig.symbol, sz.qty)
            raise PaperLockError("insufficient available funds")
        c, out = self.contracts[sig.symbol], []
        for name, qty, target in (("T1", sz.t1_qty, sig.t1), ("T2", sz.t2_qty, sig.t2)):
            if qty == 0:
                continue
            parent = self.place(c, Order(action="BUY" if sig.side > 0 else "SELL", totalQuantity=Decimal(qty),
                                         orderType="LMT", lmtPrice=px(raw), tif="DAY", transmit=False,
                                         orderRef=ref(trade_id, f"{name}-IN")))
            pid = parent.order.orderId
            tp = self.place(c, self._child("LMT", sig.side, qty, target, ref(trade_id, f"{name}-TP"), parentId=pid,
                                           transmit=False))
            sl = self.place(c, self._child("STP", sig.side, qty, sig.stop, ref(trade_id, f"{name}-SL"), parentId=pid,
                                           transmit=True))
            out.append(Tranche(name, qty, parent, tp, sl))
        return out

    async def _wait(self, cond: Callable[[], bool], timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not cond():
            if loop.time() >= end:
                return False
            await asyncio.sleep(0.05)
        return True

    async def cancel_confirmed(self, trades: list[Trade]) -> bool:
        """True only when IBKR reports every order finished (cancelled or filled)."""
        for t in trades:
            if not done(t):
                self.ib.cancelOrder(t.order)
        return await self._wait(lambda: all(done(t) for t in trades), self.cfg.cancel_timeout_s)

    async def settle_entry(self, sig: Signal, trade_id: int, tranches: list[Tranche]) -> dict[str, int]:
        """Wait up to 20s, cancel the rest, then make stops match the filled quantity of each tranche.

        Cancelling a partly filled parent can take its children with it, so protection is always re-verified.
        """
        await self._wait(lambda: all(done(t.parent) for t in tranches), self.cfg.entry_timeout_s)
        if not await self.cancel_confirmed([t.parent for t in tranches]):
            log.critical("%s entry cancel unconfirmed; flattening", sig.symbol)
            await self.flatten([sig.symbol], {sig.symbol: trade_id})
            return {}
        filled = {t.name: int(t.parent.orderStatus.filled or 0) for t in tranches}
        for t in tranches:
            n = filled[t.name]
            if n == t.qty and (not done(t.stop) or "Filled" in (t.stop.orderStatus.status, t.target.orderStatus.status)):
                continue
            if not await self.cancel_confirmed([t.target, t.stop]):
                log.critical("%s child cancel unconfirmed; flattening", sig.symbol)
                await self.flatten([sig.symbol], {sig.symbol: trade_id})
                return {}
            left = n - int(t.stop.orderStatus.filled or 0) - int(t.target.orderStatus.filled or 0)
            if left > 0:
                self.protect(sig.symbol, sig.side, left, sig.stop, sig.t1 if t.name == "T1" else sig.t2, trade_id, t.name)
        return filled

    def protect(self, symbol: str, side: int, qty: int, stop: float, target: float, trade_id: int, name: str) -> None:
        """Standalone OCA stop and target for shares that are already held. The stop goes first."""
        group = f"{REF}-{trade_id}-{name}-{datetime.now(ET):%H%M%S%f}"
        for kind, price, leg in (("STP", stop, "SL"), ("LMT", target, "TP")):
            self.place(self.contracts[symbol], self._child(kind, side, qty, price, ref(trade_id, f"{name}-{leg}"),
                                                           ocaGroup=group, ocaType=2))

    def working(self, trade_id: int, leg: str = "") -> list[Trade]:
        return [t for t in self.ib.openTrades() if not done(t) and t.order.orderRef.startswith(f"{REF}|{trade_id}|")
                and t.order.orderRef.endswith(leg)]

    def move_stop(self, trade_id: int, side: int, new_stop: float) -> None:
        """Modify in place. Only ever tightens."""
        for t in self.working(trade_id, "T2-SL"):
            old = num(t.order.auxPrice)
            if old is not None and (float(px(new_stop)) - old) * side > 0:
                t.order.auxPrice = px(new_stop)
                t.order.transmit = True
                self.place(t.contract, t.order)

    def fills(self, trade_id: int) -> list[Any]:
        return [f for f in self.ib.fills() if (f.execution.orderRef or "").startswith(f"{REF}|{trade_id}|")]

    def trade_result(self, trade_id: int) -> tuple[int, float, float]:
        """(net signed position, cash P&L after commission, average entry), from executions."""
        net = cash = fees = in_qty = in_val = 0.0
        for f in self.fills(trade_id):
            e = f.execution
            q, p = float(e.shares), float(e.price)
            s = 1 if e.side == "BOT" else -1
            net += s * q
            cash -= s * q * p
            fees += num(f.commissionReport.commission) or 0.0
            if e.orderRef.endswith("-IN"):
                in_qty, in_val = in_qty + q, in_val + q * p
        return round(net), cash - fees, in_val / in_qty if in_qty else 0.0

    def position(self, symbol: str) -> int:
        cid = self.contracts[symbol].conId
        return round(sum(float(p.position) for p in self.ib.positions() if p.contract.conId == cid))

    async def flatten(self, symbols: list[str], trade_ids: dict[str, int] | None = None) -> None:
        """Cancel everything -> confirm -> close the remaining net -> verify flat. Order matters: a live stop can flip us."""
        for s in symbols:
            cid = self.contracts[s].conId
            mine = [t for t in self.ib.openTrades() if t.contract.conId == cid]
            if not await self.cancel_confirmed(mine):
                log.critical("%s: cancels unconfirmed, NOT sending a closing order", s)
                raise FlattenError(f"{s}: cancel unconfirmed")
            await self.ib.reqPositionsAsync()
            n = self.position(s)
            if n:
                self.place(self.contracts[s], Order(action="SELL" if n > 0 else "BUY", totalQuantity=Decimal(abs(n)),
                                                    orderType="MKT", tif="DAY",
                                                    orderRef=ref((trade_ids or {}).get(s, 0), "FLAT")))
                if not await self._wait(lambda s=s: self.position(s) == 0, self.cfg.cancel_timeout_s):
                    log.critical("%s: NOT FLAT after closing order", s)
                    raise FlattenError(f"{s}: position {self.position(s)}")


class MinuteAggregator:
    """5-second bars into 1-minute bars. Reports minutes with missing pieces so they can be backfilled."""

    def __init__(self) -> None:
        self._parts: dict[str, dict[datetime, Bar]] = {}

    def add(self, symbol: str, b: Bar) -> tuple[Bar, bool] | None:
        """(minute bar, complete) when a minute closes, else None."""
        minute = b.ts.replace(second=0, microsecond=0)
        parts = self._parts.setdefault(symbol, {})
        out = None
        if parts and next(iter(parts)).replace(second=0) != minute:  # the :55 piece never arrived
            out = self._merge(parts, False)
            parts.clear()
        parts[b.ts] = b
        if b.ts.second == 55:
            out = self._merge(parts, len(parts) == 12)
            parts.clear()
        return out

    @staticmethod
    def _merge(parts: dict[datetime, Bar], complete: bool) -> tuple[Bar, bool]:
        p = [parts[k] for k in sorted(parts)]
        return Bar(p[0].ts.replace(second=0, microsecond=0), p[0].open, max(x.high for x in p), min(x.low for x in p),
                   p[-1].close, sum(x.volume for x in p)), complete


def next_boundary(now: datetime, minutes: int = 5) -> datetime:
    base = now.replace(second=0, microsecond=0)
    return base + timedelta(minutes=minutes - base.minute % minutes)
