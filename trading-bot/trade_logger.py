"""SQLite: day state, trades, decisions and the counterfactual tracker."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from claude_brain import Verdict
from risk_manager import DayRisk
from strategy_orb import Signal, State, SymbolState

SCHEMA = """
CREATE TABLE IF NOT EXISTS day(day TEXT PRIMARY KEY, start_equity REAL, realized REAL, losses INT, halted TEXT);
CREATE TABLE IF NOT EXISTS symbol_state(day TEXT, symbol TEXT, state TEXT, cooldown TEXT, stop_ts TEXT,
  stop_side INT, trades INT, PRIMARY KEY(day, symbol));
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, day TEXT, symbol TEXT, mode TEXT, side INT, qty INT,
  entry REAL, stop REAL, t1 REAL, t2 REAL, risk REAL, opened TEXT, closed TEXT, pnl REAL, r REAL, exit_reason TEXT,
  meta TEXT);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT, mode TEXT, side INT, price REAL,
  stop REAL, approved INT, confidence INT, multiplier REAL, regime TEXT, flags TEXT, reasoning TEXT, source TEXT,
  fingerprint TEXT, payload TEXT, p15 REAL, p30 REAL, p60 REAL);
"""


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class TradeLogger:
    def __init__(self, path: str = ":memory:") -> None:
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def _run(self, sql: str, *args: Any) -> sqlite3.Cursor:
        with self.db:
            return self.db.execute(sql, args)

    def load_day(self, day: str, equity: float) -> DayRisk:
        """Existing state wins, so a restart never resets the loss counters."""
        self._run("INSERT OR IGNORE INTO day VALUES(?,?,0,0,'')", day, equity)
        r = self._run("SELECT * FROM day WHERE day=?", day).fetchone()
        return DayRisk(r["start_equity"], r["realized"], r["losses"], r["halted"])

    def save_day(self, day: str, d: DayRisk) -> None:
        self._run("UPDATE day SET realized=?, losses=?, halted=? WHERE day=?", d.realized, d.consecutive_losses,
                  d.halted, day)

    def save_state(self, day: str, symbol: str, s: SymbolState) -> None:
        self._run("INSERT OR REPLACE INTO symbol_state VALUES(?,?,?,?,?,?,?)", day, symbol, s.state.value,
                  s.cooldown_until.isoformat() if s.cooldown_until else None,
                  s.last_stop_ts.isoformat() if s.last_stop_ts else None, s.last_stop_side, s.trades)

    def load_state(self, day: str, symbol: str) -> SymbolState:
        r = self._run("SELECT * FROM symbol_state WHERE day=? AND symbol=?", day, symbol).fetchone()
        if r is None:
            return SymbolState()
        return SymbolState(State(r["state"]), _dt(r["cooldown"]), _dt(r["stop_ts"]), r["stop_side"], r["trades"])

    def open_trade(self, day: str, s: Signal, qty: int, entry: float, ts: datetime, meta: dict[str, Any]) -> int:
        cur = self._run("INSERT INTO trades(day,symbol,mode,side,qty,entry,stop,t1,t2,risk,opened,meta) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", day, s.symbol, s.mode, s.side, qty, entry, s.stop, s.t1, s.t2,
                        abs(entry - s.stop) * qty, ts.isoformat(), json.dumps(meta))
        return int(cur.lastrowid or 0)

    def update_entry(self, trade_id: int, qty: int, entry: float) -> None:
        self._run("UPDATE trades SET qty=?, entry=?, risk=ABS(?-stop)*? WHERE id=?", qty, entry, entry, qty, trade_id)

    def close_trade(self, trade_id: int, ts: datetime, pnl: float, reason: str) -> None:
        self._run("UPDATE trades SET closed=?, pnl=?, r=CASE WHEN risk>0 THEN ?/risk ELSE 0 END, exit_reason=? "
                  "WHERE id=?", ts.isoformat(), pnl, pnl, reason, trade_id)

    def open_trades(self, day: str) -> list[sqlite3.Row]:
        return self._run("SELECT * FROM trades WHERE day=? AND closed IS NULL", day).fetchall()

    def trades(self) -> list[sqlite3.Row]:
        return self._run("SELECT * FROM trades WHERE closed IS NOT NULL AND qty>0 ORDER BY opened").fetchall()

    def log_decision(self, ts: datetime, s: Signal, v: Verdict, payload: dict[str, Any]) -> int:
        cur = self._run("INSERT INTO decisions(ts,symbol,mode,side,price,stop,approved,confidence,multiplier,regime,"
                        "flags,reasoning,source,fingerprint,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ts.isoformat(), s.symbol, s.mode, s.side, s.entry, s.stop, int(v.approved), v.confidence,
                        v.risk_multiplier, v.regime, json.dumps(v.trap_flags), v.reasoning, v.source, v.fingerprint,
                        json.dumps(payload))
        return int(cur.lastrowid or 0)

    def snapshot(self, now: datetime, prices: dict[str, float]) -> None:
        """Fill +15/+30/+60m prices for approvals and rejections. A mark more than 5m late stays empty."""
        since = (now - timedelta(minutes=66)).isoformat()
        for r in self._run("SELECT * FROM decisions WHERE ts>=? AND p60 IS NULL", since).fetchall():
            age = now - datetime.fromisoformat(r["ts"])
            for m, col in ((15, "p15"), (30, "p30"), (60, "p60")):
                if r[col] is None and timedelta(minutes=m) <= age < timedelta(minutes=m + 5) and r["symbol"] in prices:
                    self._run(f"UPDATE decisions SET {col}=? WHERE id=?", prices[r["symbol"]], r["id"])

    def counterfactual(self) -> dict[str, dict[str, float]]:
        """Average move in R after each verdict. 'approve minus reject' is the gate's alpha."""
        out: dict[str, dict[str, float]] = {}
        for flag, name in ((1, "approve"), (0, "reject")):
            out[name] = {}
            for col in ("p15", "p30", "p60"):
                r = self._run(f"SELECT AVG(({col}-price)*side/ABS(price-stop)) a, COUNT({col}) n FROM decisions "
                              "WHERE approved=? AND source NOT IN ('cooldown','cap')", flag).fetchone()
                out[name][col] = round(r["a"], 3) if r["a"] is not None else float("nan")
                out[name][f"n_{col}"] = r["n"]
        return out
