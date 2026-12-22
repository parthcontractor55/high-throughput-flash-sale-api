from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from ib_async import Order, OrderStatus, Stock, Trade
from pydantic import ValidationError

from claude_brain import ClaudeBrain, MockBrain, TradeDecisionModel, reject, slippage_ok
from config import ET, PROFILES, SYMBOLS, BrainConfig, Config, ExecutionConfig, RiskConfig, StrategyConfig, load_config
from ibkr_client import FlattenError, IBKRClient, MinuteAggregator, PaperLockError, assert_paper, num
from intermarket import Regime, classify, veto
from market_calendar import session_times
from pipeline import Pipeline, Quote
from replay_engine import Position, ReplayEngine, Store, resolve_bar
from risk_manager import DayRisk, OpenRisk, RiskManager, breakeven_p1, expectancy, split
from strategy_orb import (Bar, Context, DailyBar, History, Signal, State, SymbolData, SymbolState, atr14, build_context,
                          detect, runner_stop)
from trade_logger import TradeLogger

DAY = date(2026, 11, 17)
T = session_times(DAY)
S = StrategyConfig()
run = asyncio.run


def at(h: int, m: int) -> datetime:
    return datetime(2026, 11, 17, h, m, tzinfo=ET)


def sig(side: int = 1, symbol: str = "SPY", mode: str = "A") -> Signal:
    return Signal(symbol, mode, side, 100.0, 100 - side, 100 + 1.5 * side, 100 + 3 * side, at(10, 0), {})


# ---------- fake broker ----------
class FakeIB:
    def __init__(self, account: str = "DU123", funds: float = 1e6, confirm_cancels: bool = True) -> None:
        self.account, self.funds, self.confirm = account, funds, confirm_cancels
        self.trades: list[Trade] = []
        self.log: list[str] = []
        self.pos = 0
        self.connects = 0
        self.up = True
        self.fill_list: list = []

    def isConnected(self): return self.up
    def managedAccounts(self): return [self.account]
    def disconnect(self): self.up = False
    def fills(self): return self.fill_list
    def openTrades(self): return [t for t in self.trades if t.orderStatus.status not in OrderStatus.DoneStates]
    def positions(self): return [NS(contract=NS(conId=1), position=Decimal(self.pos))]

    async def connectAsync(self, *a, **k): self.connects += 1

    async def reqPositionsAsync(self):
        self.log.append("positions")
        return self.positions()

    def accountValues(self): return [NS(tag="AvailableFunds", currency="USD", value=str(self.funds))]

    def placeOrder(self, contract, order):
        order.orderId = order.orderId or len(self.trades) + 1
        t = Trade(contract, order, OrderStatus(orderId=order.orderId, status="Submitted"), [], [])
        self.trades.append(t)
        self.log.append(f"place:{order.orderType}:{order.action}:{order.totalQuantity}")
        if order.orderType == "MKT":
            self.pos = 0
        return t

    def cancelOrder(self, order):
        self.log.append("cancel")
        for t in self.trades:
            if t.order is order and self.confirm:
                t.orderStatus.status = "Cancelled"


def client(ib: FakeIB, port: int = 7497) -> IBKRClient:
    c = IBKRClient(ExecutionConfig(port=port, entry_timeout_s=0.05, cancel_timeout_s=0.2), ib)
    k = Stock("SPY", "SMART", "USD")
    k.conId = 1
    c.contracts["SPY"] = k
    return c


# ---------- paper lock ----------
@pytest.mark.parametrize("port", [7496, 4001, 80])
def test_live_ports_refused_before_any_socket(port):
    ib = FakeIB()
    with pytest.raises(PaperLockError):
        run(client(ib, port).connect())
    assert ib.connects == 0


@pytest.mark.parametrize("accounts", [["U123"], [], ["DU1", "U2"]])
def test_non_paper_accounts_refused(accounts):
    with pytest.raises(PaperLockError):
        assert_paper(7497, accounts)


def test_live_account_disconnects_and_cannot_place():
    ib = FakeIB(account="U999")
    c = client(ib)
    with pytest.raises(PaperLockError):
        c.place(c.contracts["SPY"], Order(orderType="MKT"))
    with pytest.raises(PaperLockError):
        run(c.connect())
    assert not ib.up and not ib.trades


def test_insufficient_funds_blocks_entry():
    ib = FakeIB(funds=50)
    with pytest.raises(PaperLockError):
        client(ib).submit_brackets(sig(), split(10), 1, Quote(99.99, 100), 1.05)
    assert not ib.trades


# ---------- brackets ----------
def test_two_tranche_bracket_transmits_only_on_last_leg():
    ib = FakeIB()
    tr = client(ib).submit_brackets(sig(), split(5), 7, Quote(99.99, 100), 1.05)
    assert [t.qty for t in tr] == [3, 2]
    assert [t.order.transmit for t in ib.trades] == [False, False, True] * 2
    assert all(isinstance(t.order.totalQuantity, Decimal) for t in ib.trades)


def test_single_share_falls_back_to_one_tranche():
    ib = FakeIB()
    tr = client(ib).submit_brackets(sig(), split(1), 7, Quote(99.99, 100), 1.05)
    assert len(tr) == 1 and len(ib.trades) == 3


def test_partial_fill_is_reprotected_at_the_filled_quantity():
    ib = FakeIB()
    c = client(ib)
    tr = c.submit_brackets(sig(), split(10), 7, Quote(99.99, 100), 1.05)
    tr[0].parent.orderStatus.filled = Decimal(2)
    out = run(c.settle_entry(sig(), 7, tr))
    assert out == {"T1": 2, "T2": 0}
    live = ib.openTrades()
    assert sorted((t.order.orderType, int(t.order.totalQuantity)) for t in live) == [("LMT", 2), ("STP", 2)]
    assert len({t.order.ocaGroup for t in live}) == 1


def test_stop_only_tightens():
    ib = FakeIB()
    c = client(ib)
    c.submit_brackets(sig(), split(4), 7, Quote(99.99, 100), 1.05)
    stop = c.working(7, "T2-SL")[0]
    c.move_stop(7, 1, 98.0)
    assert float(stop.order.auxPrice) == 99.0
    c.move_stop(7, 1, 100.0)
    assert float(stop.order.auxPrice) == 100.0


# ---------- flatten ----------
def test_flatten_cancels_before_closing():
    ib = FakeIB()
    c = client(ib)
    c.submit_brackets(sig(), split(4), 7, Quote(99.99, 100), 1.05)
    ib.pos = 4
    ib.log.clear()
    run(c.flatten(["SPY"]))
    assert ib.log == ["cancel"] * 6 + ["positions", "place:MKT:SELL:4"]


def test_flatten_sends_nothing_if_cancels_are_unconfirmed():
    ib = FakeIB(confirm_cancels=False)
    c = client(ib)
    c.submit_brackets(sig(), split(4), 7, Quote(99.99, 100), 1.05)
    ib.pos = 4
    with pytest.raises(FlattenError):
        run(c.flatten(["SPY"]))
    assert not any("MKT" in x for x in ib.log)


@pytest.mark.parametrize("raw,out", [(None, None), (-1, None), (0, None), (float("nan"), None), (Decimal("1.5"), 1.5),
                                     (1.7976931348623157e308, None), ("x", None)])
def test_num_normalizes_sentinels(raw, out):
    assert num(raw) == out


def test_qualify_none_is_an_error():
    ib = FakeIB()

    async def q(*c):
        return [None for _ in c]
    ib.qualifyContractsAsync = q
    with pytest.raises(RuntimeError):
        run(client(ib).qualify(("SPY",)))


def test_vix_failure_degrades_to_none():
    ib = FakeIB()

    async def q(*c):
        raise ConnectionError("not subscribed")
    ib.qualifyContractsAsync = q
    c = client(ib)
    assert run(c.subscribe_volatility()) == "NONE" and c.volatility_change_pct() is None


def test_minute_aggregation_flags_gaps():
    a, out = MinuteAggregator(), []
    for i in range(12):
        out.append(a.add("SPY", Bar(at(9, 30).replace(second=5 * i), 1, 2 + i, 1, 2, 10)))
    assert out[-1] == (Bar(at(9, 30), 1, 13, 1, 2, 120), True)
    a.add("SPY", Bar(at(9, 31), 1, 1, 1, 1, 1))
    bar, complete = a.add("SPY", Bar(at(9, 32), 1, 1, 1, 1, 1))
    assert bar.ts == at(9, 31) and not complete


# ---------- calendar ----------
def test_half_day_and_holiday():
    t = session_times(date(2026, 11, 27))
    assert t.is_half_day and (t.close.hour, t.entry_cutoff.hour) == (13, 12)
    assert (t.flatten_at.hour, t.flatten_at.minute) == (12, 50)
    assert session_times(date(2026, 12, 25)) is None
    assert T.entry_cutoff == at(15, 0) and T.flatten_at == at(15, 50)


# ---------- strategy math ----------
def test_atr_and_orb_and_vwap_exclude_premarket():
    assert atr14([DailyBar(11, 10, 10.5)] * 15) == pytest.approx(1.0)
    assert atr14([DailyBar(11, 10, 10.5)] * 14) is None
    d = SymbolData(PROFILES["SPY"], T, History(10, 100, {}, []))
    d.add_bar(Bar(at(9, 29), 500, 999, 1, 500, 1e9))
    for i in range(14):
        d.add_bar(Bar(at(9, 30) + timedelta(minutes=i), 100, 101, 99, 100, 100))
    assert d.orb(at(9, 45)) is None  # a minute is missing
    d.add_bar(Bar(at(9, 44), 100, 104, 98, 103, 300))
    assert d.orb(at(9, 44)) is None and d.orb(at(9, 45)) == (104, 98)
    assert d.vwap(at(9, 45)) == pytest.approx((1400 * 100 + 300 * (104 + 98 + 103) / 3) / 1700)


def test_rvol_uses_same_slot():
    d = SymbolData(PROFILES["SPY"], T, History(10, 100, {30: [100] * 5, 0: [9999] * 5}, []))
    assert d.rvol(Bar(at(10, 0), 1, 1, 1, 1, 150), 5) == 1.5
    assert d.rvol(Bar(at(10, 5), 1, 1, 1, 1, 150), 5) is None


def ctx(symbol="SPY", price=103.0, vwap=101.0, slope=0.05, mom=0.1, last=None, prev=101.5, rvol=2.0, orb=(102.5, 100.0),
        ema=(102.0, 101.0)) -> Context:
    base = [Bar(at(9, 30) + timedelta(minutes=5 * i), 101, 102.5, 100, 101, 100) for i in range(3)]
    bars = base + [Bar(at(9, 45), 101.4, 101.8, 101.2, prev, 100), last or Bar(at(9, 50), 101.6, 103.05, 101.5, price, 200)]
    return Context(symbol, at(9, 55), price, vwap, slope, mom, orb[0], orb[1], 10.0, ema[0], ema[1], rvol, 0.1, bars)


def test_mode_a_long_and_rejections():
    p = PROFILES["SPY"]
    s = detect(ctx(), p, S, True)
    assert isinstance(s, Signal) and s.mode == "A" and s.stop < 101.875
    assert (s.t1 - s.entry) / s.risk == pytest.approx(1.5) and (s.t2 - s.entry) / s.risk == pytest.approx(3)
    assert detect(ctx(rvol=0.5), p, S, True) == "breakout_low_rvol"
    assert detect(ctx(slope=-0.01), p, S, True) == "vwap_misaligned"
    assert detect(ctx(price=106.0), p, S, True) == "chasing"
    assert detect(ctx(last=Bar(at(9, 50), 101.6, 105, 101.5, 103, 200)), p, S, True) == "wick_rejection"


def test_mode_b_is_the_mirror():
    m = lambda x: 200 - x  # noqa: E731
    a = ctx()
    b = Context("SPY", a.asof, m(a.price), m(a.vwap), -a.vwap_slope_atr, -a.momentum_atr, m(a.orb_low), m(a.orb_high),
                a.atr, m(a.ema9), m(a.ema20), a.rvol, a.gap_atr,
                [Bar(x.ts, m(x.open), m(x.low), m(x.high), m(x.close), x.volume) for x in a.bars5])
    long, short = detect(a, PROFILES["SPY"], S, True), detect(b, PROFILES["SPY"], S, True)
    assert short.mode == "B" and short.side == -1
    assert (short.stop, short.t1, short.t2) == pytest.approx((m(long.stop), m(long.t1), m(long.t2)))


def test_mode_c_fakeout_and_trend_lockout():
    last = Bar(at(9, 50), 104.6, 105.3, 103.9, 104.0, 100)
    c = ctx(price=104.0, vwap=104.5, orb=(105.0, 100.0), last=last, rvol=0.7)
    s = detect(c, PROFILES["SPY"], S, True)
    assert isinstance(s, Signal) and s.mode == "C1" and s.side == -1 and s.stop > 105.3 and s.t2 >= 100.0
    assert detect(c, PROFILES["SPY"], S, False) == "mode_c_trend_lockout"
    near = ctx(price=104.0, vwap=103.5, orb=(105.0, 100.0), last=last, rvol=0.7)
    assert detect(near, PROFILES["SPY"], S, True) == "mode_c_rr"


def test_runner_stop_never_loosens():
    assert runner_stop(1, 100, 1, 99, 105, False, S) == 99
    assert runner_stop(1, 100, 1, 99, 101.6, True, S) == 100
    assert runner_stop(1, 100, 1, 100, 102.5, True, S) == 101.5
    assert runner_stop(1, 100, 1, 101.5, 102.2, True, S) == 101.5
    assert runner_stop(-1, 100, 1, 101, 97.5, True, S) == 98.5


# ---------- state machine ----------
def test_cooldown_anti_flip_and_lockout():
    st = SymbolState()
    st.tick(at(9, 45), True)
    st.to(State.PENDING_ENTRY)
    st.to(State.IN_POSITION)
    st.on_exit(at(10, 0), 1, True, S, 2)
    st.tick(at(10, 14), True)
    assert st.state is State.COOLDOWN
    st.tick(at(10, 15), True)
    assert st.state is State.READY
    assert st.flip_blocked(-1, at(9, 55), at(10, 20), S)      # structure predates the stop
    assert not st.flip_blocked(-1, at(10, 10), at(10, 20), S)
    assert not st.flip_blocked(1, at(9, 55), at(10, 20), S)
    st.to(State.PENDING_ENTRY)
    st.to(State.IN_POSITION)
    st.on_exit(at(11, 0), 1, False, S, 2)
    assert st.state is State.LOCKED_OUT_DAY
    with pytest.raises(ValueError):
        st.to(State.READY)


# ---------- intermarket ----------
def world(**over) -> dict[str, Context]:
    return {s: over.get(s, ctx(s)) for s in SYMBOLS}


DOWN = dict(price=99.0, vwap=101.0, slope=-0.05, mom=-0.1)


def test_hierarchy():
    v = classify(world())
    assert v.regime is Regime.ALIGNED_TREND_UP and veto(sig(), v) is None
    assert veto(sig(), classify(world(PLTR=ctx("PLTR", **DOWN)))) is None               # PLTR never vetoes
    nv = world(NVDA=ctx("NVDA", **DOWN))
    assert veto(sig(), classify(nv)) == "veto_nvda_not_aligned"
    assert veto(sig(), classify(nv, nvda_isolated=True)) is None                         # earnings gap isolates NVDA
    qd = classify(world(QQQ=ctx("QQQ", **DOWN)))
    assert qd.regime is Regime.DIVERGENT_CHOP and veto(sig(symbol="PLTR"), qd) == "veto_chop"
    assert veto(sig(mode="C1"), v) == "veto_mode_c_trend_day"
    assert veto(sig(side=-1, mode="B"), v) == "veto_against_trend"
    assert classify({"SPY": ctx()}) is None


# ---------- risk ----------
def rm(**kw) -> RiskManager:
    return RiskManager(RiskConfig(), DayRisk(100_000, **kw))


def test_sizing():
    p = PROFILES["SPY"]
    assert rm().size(p, 100, 99, 1.0, 1e6).qty == 500
    assert rm().size(p, 100, 99, 0.5, 1e6).qty == 250
    assert rm().size(p, 100, 99, 9.0, 1e6).qty == 500          # a multiplier can never add size
    assert rm().size(p, 100, 99.9, 1.0, 1e6).qty == 1000       # notional cap
    assert rm().size(p, 100, 99, 1.0, 1050).qty == 10          # funds cap with buffer
    assert (split(0).tranches, split(1).tranches, split(2).tranches) == (0, 1, 2)
    assert (split(5).t1_qty, split(5).t2_qty) == (3, 2)


def test_correlated_caps_and_breakers():
    r = rm()
    r.day.open = {"SPY": OpenRisk("SPY", 1, 500), "QQQ": OpenRisk("QQQ", 1, 500)}
    assert r.block_reason("NVDA", 1, 100) == "correlated_cap"
    assert r.block_reason("NVDA", -1, 600) == "open_risk_cap"
    assert r.block_reason("NVDA", -1, 500) is None
    assert r.daily_limit == 1000
    r = rm(realized=-600)
    assert not r.check_breakers(-399) and r.check_breakers(-400) and r.check_breakers(0)  # latches
    r = rm()
    for _ in range(3):
        r.on_close("SPY", -1)
    assert r.day.halted == "consecutive_losses"


def test_expectancy_math():
    # A driftless walk: P(+1.5R before -1R)=0.4, then P(3R before 0)=0.5. No exit rule creates edge.
    assert expectancy(0.4, 0.5, 0.0) == pytest.approx(0)
    assert expectancy(0.4, 0.5, 0.1) == pytest.approx(-0.1)
    assert breakeven_p1(0.5, 0.1) == pytest.approx(0.44)


# ---------- persistence ----------
def test_restart_keeps_loss_counters(tmp_path):
    f = str(tmp_path / "x.db")
    a = TradeLogger(f)
    d = a.load_day("d", 100_000)
    d.realized, d.consecutive_losses, d.halted = -900, 2, "daily_loss"
    a.save_day("d", d)
    a.save_state("d", "SPY", SymbolState(State.COOLDOWN, at(10, 15), at(10, 0), 1, 1))
    b = TradeLogger(f)
    d2 = b.load_day("d", 55_555)
    assert (d2.start_equity, d2.realized, d2.consecutive_losses, d2.halted) == (100_000, -900, 2, "daily_loss")
    assert b.load_state("d", "SPY") == SymbolState(State.COOLDOWN, at(10, 15), at(10, 0), 1, 1)


def test_counterfactual_snapshots():
    lg = TradeLogger()
    lg.log_decision(at(10, 0), sig(), reject("x"), {})
    for m, p in ((14, 1), (15, 101), (30, 102), (60, 97)):
        lg.snapshot(at(10, 0) + timedelta(minutes=m), {"SPY": p})
    c = lg.counterfactual()["reject"]
    assert (c["p15"], c["p30"], c["p60"]) == (1, 2, -3)


# ---------- Claude ----------
class FakeMessages:
    def __init__(self, result=None, delay=0.0, exc=None):
        self.result, self.delay, self.exc, self.calls = result, delay, exc, []

    async def parse(self, **kw):
        self.calls.append(kw)
        await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return NS(parsed_output=self.result, stop_reason="end_turn",
                  usage=NS(cache_read_input_tokens=0, cache_creation_input_tokens=0))


def brain(m: FakeMessages, **kw) -> ClaudeBrain:
    return ClaudeBrain(BrainConfig(model="m", timeout_s=0.05, **kw), NS(messages=m), clock=lambda: 1000.0)


def verdict(**kw) -> TradeDecisionModel:
    return TradeDecisionModel(**{**dict(decision="APPROVE", confidence=80, regime_assessment="TRENDING_UP",
                                        risk_multiplier=0.8, trap_flags=[], reasoning="r"), **kw})


def test_request_payload_audit():
    m = FakeMessages(verdict())
    b = brain(m)
    assert run(b.decide("SPY", {"a": 1})).approved and run(b.decide("QQQ", {"a": 2})).approved
    x, y = m.calls
    for k in ("temperature", "top_p", "top_k", "thinking", "tool_choice", "tools"):
        assert k not in x
    assert x["output_format"] is TradeDecisionModel and x["output_config"] == {"effort": "low"}
    assert x["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"} and x["max_tokens"] >= 1500
    assert {k: v for k, v in x.items() if k != "messages"} == {k: v for k, v in y.items() if k != "messages"}


def test_real_sdk_serializes_the_request():
    """Drives the real SDK against a local transport; checks the body that would leave the machine."""
    import json

    import anthropic
    seen = {}

    class Capture(anthropic.AsyncAnthropic):
        async def post(self, path, *, body=None, **kw):
            seen.update(body)
            raise RuntimeError("captured")
    b = ClaudeBrain(BrainConfig(model="m"), Capture(api_key="x"))
    b.client.messages._post = b.client.post
    assert not run(b.decide("SPY", {"a": 1})).approved
    fmt = seen["output_config"]["format"]
    assert fmt["type"] == "json_schema" and seen["output_config"]["effort"] == "low"
    assert set(fmt["schema"]["required"]) == set(TradeDecisionModel.model_fields)
    assert not {"temperature", "top_p", "top_k", "output_format"} & {k for k, v in seen.items()
                                                                     if not isinstance(v, anthropic.Omit)}
    json.dumps(fmt)


@pytest.mark.parametrize("m", [FakeMessages(verdict(), delay=1), FakeMessages(exc=ValueError()), FakeMessages(None),
                               FakeMessages(verdict(confidence=74)), FakeMessages(verdict(decision="REJECT"))])
def test_brain_fails_closed(m):
    assert not run(brain(m).decide("SPY", {})).approved


def test_brain_cooldown_and_cap():
    m = FakeMessages(verdict())
    b = brain(m, daily_call_cap=2)
    out = [run(b.decide(s, {})).source for s in ("SPY", "SPY", "QQQ", "NVDA")]
    assert out == ["claude", "cooldown", "claude", "cap"] and len(m.calls) == 2


@pytest.mark.parametrize("bad", [dict(confidence=101), dict(risk_multiplier=1.5), dict(decision="MAYBE")])
def test_schema_rejects_out_of_range(bad):
    with pytest.raises(ValidationError):
        verdict(**bad)


def test_slippage_guard():
    b = BrainConfig()
    assert slippage_ok(1, 100, 100.3, 10, 99, b) and not slippage_ok(1, 100, 100.5, 10, 99, b)
    assert not slippage_ok(1, 100, 98.9, 10, 99, b) and not slippage_ok(-1, 100, 99.5, 10, 101, b)


# ---------- replay ----------
def pos(side=1, t1=5, t2=5) -> Position:
    return Position(1, sig(side), 100.0, t1, t2, 100.0 - side, 100.0, 0.0)


def bar(o, h, l, c) -> Bar:  # noqa: E741
    return Bar(at(10, 0), o, h, l, c, 1)


def test_pessimistic_fills():
    assert resolve_bar(pos(), bar(100, 104, 98.9, 103), 0.01) == [("stop", 10, 98.99)]      # both touched: stop
    assert resolve_bar(pos(), bar(98, 98.5, 97, 98), 0.0) == [("stop", 10, 98)]             # gap through the stop
    assert resolve_bar(pos(), bar(100.5, 101.5, 100.2, 101), 0) == []                       # a touch is not a fill
    assert resolve_bar(pos(), bar(100.5, 101.6, 100.2, 101), 0) == [("t1", 5, 101.5)]
    assert resolve_bar(pos(), bar(100, 103.5, 99.9, 103), 0) == [("t1", 5, 101.5), ("breakeven_or_trail", 5, 100.0)]
    assert resolve_bar(pos(-1), bar(100, 101, 96, 97), 0.0) == [("stop", 10, 101)]
    assert resolve_bar(pos(1, 1, 0), bar(100, 103.5, 99.9, 103), 0) == [("t1", 1, 101.5)]


def synthetic(seed: int, tamper_after: datetime | None = None) -> tuple[Store, list[date]]:
    from market_calendar import sessions_between
    rng = random.Random(seed)
    ds = sessions_between(date(2026, 9, 1), date(2026, 10, 30))
    days, daily = {s: {} for s in SYMBOLS}, {s: {} for s in SYMBOLS}
    px = {s: 100.0 for s in SYMBOLS}
    for d in ds:
        t, common = session_times(d), []
        drift = rng.gauss(0, 0.012)
        for _ in range(78):
            common.append(rng.gauss(drift, 0.07))
        for s in SYMBOLS:
            out, ts = [], t.open
            for z in common:
                o = px[s]
                c = o + z + rng.gauss(0, 0.02)
                out.append(Bar(ts, o, max(o, c) + abs(rng.gauss(0, 0.02)), min(o, c) - abs(rng.gauss(0, 0.02)), c,
                               rng.uniform(500, 2500)))
                px[s] = c
                ts += timedelta(minutes=5)
            daily[s][d] = DailyBar(max(b.high for b in out), min(b.low for b in out), out[-1].close)
            if tamper_after:
                out = [b if b.ts < tamper_after else Bar(b.ts, b.open * 2, b.high * 2, b.low * 2, b.close * 2, b.volume)
                       for b in out]
            days[s][d] = out
    return Store(5, days, daily), ds


def test_replay_is_deterministic_consistent_and_flat_by_eod():
    def go():
        store, ds = synthetic(3)
        e = ReplayEngine(Config(), store, MockBrain(), TradeLogger())

        async def f():
            for d in ds:
                await e.run_day(d)
        run(f())
        return e
    a, b = go(), go()
    tr = a.log.trades()
    assert len(tr) > 5 and [dict(t) for t in tr] == [dict(t) for t in b.log.trades()]
    assert a.equity - 100_000 == pytest.approx(sum(t["pnl"] for t in tr))
    for t in tr:
        closed = datetime.fromisoformat(t["closed"])
        assert closed <= session_times(closed.date()).flatten_at


def test_no_lookahead():
    """Changing the future must not change any decision made before it."""
    cut = datetime(2026, 10, 14, 12, 0, tzinfo=ET)

    def decisions(tamper):
        store, ds = synthetic(3, tamper)
        lg = TradeLogger()
        e = ReplayEngine(Config(), store, MockBrain(), lg)

        async def f():
            for d in ds:
                if d <= cut.date():
                    await e.run_day(d)
        run(f())
        return [(r["ts"], r["payload"]) for r in lg.db.execute("SELECT ts,payload FROM decisions")
                if datetime.fromisoformat(r["ts"]) <= cut]
    a = decisions(None)
    assert a and a == decisions(cut)


def test_macro_blackout_and_ssr():
    cfg = load_config()
    e = datetime(2026, 10, 28, 14, 0, tzinfo=ET)
    assert cfg.in_macro_blackout(e) and not cfg.in_macro_blackout(e + timedelta(minutes=31))
    d = SymbolData(PROFILES["NVDA"], T, History(10, 100, {}, []))
    d.add_bar(Bar(at(9, 30), 95, 95, 90, 91, 1))
    assert d.ssr_active()


def test_pipeline_fails_closed_without_market_data():
    d = {s: SymbolData(PROFILES[s], T, History(10, 100, {}, []), 5) for s in SYMBOLS}
    st = {s: SymbolState(State.READY) for s in SYMBOLS}
    p = Pipeline(Config(), d, st, rm())
    assert p.view(at(10, 0)) is None and p.propose("SPY", at(10, 0), None, Quote(1, 1)) is None
    assert p.funnel["missing_market_data"] == 1
    assert build_context(d["SPY"], at(10, 0), S) is None


def test_variants_restrict_symbols_modes_and_trades():
    from config import with_variant
    cfg = with_variant(Config(), "bo_same_exits")
    assert cfg.risk.max_trades_per_symbol == 1 and Config().risk.max_trades_per_symbol == 2
    store, ds = synthetic(3)
    e = ReplayEngine(cfg, store, MockBrain(), TradeLogger())

    async def f():
        for d in ds:
            await e.run_day(d)
    run(f())
    tr = e.log.trades()
    assert tr and {t["symbol"] for t in tr} <= {"SPY", "QQQ"} and {t["mode"] for t in tr} <= {"A", "B"}
    assert len({(t["day"], t["symbol"]) for t in tr}) == len(tr)
