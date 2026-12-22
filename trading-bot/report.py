"""Replay statistics, with a bootstrap interval so a small sample is not over-read."""
from __future__ import annotations

import random
from collections import defaultdict
from statistics import fmean
from typing import Any

from replay_engine import ReplayEngine


def stats(rs: list[float], pnls: list[float]) -> dict[str, float]:
    if not rs:
        return {"n": 0}
    win, loss = sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)
    return {"n": len(rs), "win_pct": round(100 * sum(p > 0 for p in pnls) / len(rs), 1), "avg_r": round(fmean(rs), 3),
            "total_r": round(sum(rs), 2), "pnl": round(sum(pnls), 2),
            "profit_factor": round(win / loss, 2) if loss else float("inf")}


def summarize(e: ReplayEngine, start_equity: float) -> dict[str, Any]:
    tr = e.log.trades()
    rs = [t["r"] for t in tr]
    out: dict[str, Any] = {"sessions": len(e.curve), "skipped": len(e.skipped),
                           "first": str(e.curve[0][0]) if e.curve else "", "last": str(e.curve[-1][0]) if e.curve else "",
                           "overall": stats(rs, [t["pnl"] for t in tr])}
    peak = start_equity
    dd = 0.0
    for _, eq in e.curve:
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak)
    out["return_pct"] = round(100 * (e.equity / start_equity - 1), 3)
    out["max_drawdown_pct_daily_close"] = round(100 * dd, 3)
    if len(rs) > 1:
        rng = random.Random(7)
        m = sorted(fmean(rng.choices(rs, k=len(rs))) for _ in range(5000))
        out["avg_r_95ci"] = [round(m[125], 3), round(m[4875], 3)]
    for key in ("mode", "symbol", "exit_reason"):
        g: dict[str, list[Any]] = defaultdict(list)
        for t in tr:
            g[t[key]].append(t)
        out[f"by_{key}"] = {k: stats([t["r"] for t in v], [t["pnl"] for t in v]) for k, v in sorted(g.items())}
    out["counterfactual_r"] = e.log.counterfactual()
    out["funnel"] = dict(e.funnel.most_common())
    return out
