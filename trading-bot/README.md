# 15-minute ORB paper-trading bot

IBKR paper only, with a Claude approval gate. Rules and audit: [STRATEGY.md](STRATEGY.md). Backtest: [RESULTS.md](RESULTS.md).

> **Backtest verdict: the original rules lose money (-0.08R per trade). A simpler version, `--variant bo_wide_targets`, made
> a small gain that is not statistically proven.** Paper testing and research only.

## Setup
```
python3 -m venv .venv && source .venv/bin/activate     # Python 3.11+
pip install -r requirements.txt
cp .env.example .env                                   # add ANTHROPIC_API_KEY and CLAUDE_MODEL
python -m pytest
```

## Replay first
```
python fetch_data.py                                   # Yahoo: ~40 sessions of 5m, ~20 of 1m
python main.py --mode replay --start 2026-10-26 --end 2026-12-21 --bar-minutes 5 --mock-brain
python main.py --mode replay --date 2026-12-15 --bar-minutes 5 --mock-brain heuristic
```
`--mock-brain` (or `approve`) passes every signal, so you see the raw rules. `heuristic` rejects on fixed red flags. Neither
imitates Claude. Leaving it out calls the real API for every signal and costs money.

Yahoo's 1-minute volume is unreliable: some bars hold the running daily total, which breaks VWAP and RVOL. Use 5-minute
bars from Yahoo, or bring your own 1-minute CSVs (`{SYM}_1m.csv`: ts,open,high,low,close,volume; `{SYM}_1d.csv`:
date,high,low,close).

## TWS / IB Gateway 10.50.1+
1. Log in to the **paper** account.
2. API > Settings: enable ActiveX and Socket Clients, turn off Read-Only API.
3. Socket port **7497** (TWS) or **4002** (Gateway). Trusted IP `127.0.0.1`.
4. Turn on **Download open orders on connection**. Restart recovery needs it.
5. General settings: memory allocation **4096 MB**.
6. Market data: real-time US equity quotes for NYSE Arca and Nasdaq, shared with the paper account. CBOE index data is
   optional; without it VIX falls back to VIXY.
7. Check that historical and 5-second volumes use the same unit (shares or lots) in your TWS. A mismatch breaks RVOL.

Then start `python main.py --mode paper --variant bo_wide_targets` before 09:30 ET. Without `--variant` it runs the
original, losing rules. Ctrl+C flattens and exits.

## Know before you run
- The bot closes the **whole** net position in SPY, QQQ, NVDA and PLTR when it flattens. Use a paper account that holds
  nothing else in them.
- It has only been run against a fake broker. Watch the first sessions.
- IBKR paper fills come from the top of the book and stops are simulated, so results will look better than live.
- Earnings dates are not downloaded. Add them to `events.json`; otherwise only the gap filter protects you.

## 30-session validation
Change no parameters during the test. Record every session, then judge:

| KPI | Continue | Stop and review |
|---|---|---|
| Average R after costs | above 0, with the 95% interval above 0 for real confidence | below -0.10 |
| Profit factor | above 1.2 | below 0.9 |
| Max drawdown | under 5% | over 8% |
| Live vs replay on the same days | same signals on 90%+ | under 75% |
| Entry slippage | within replay's assumption | over 2x |
| Claude alpha (approve minus reject, +60m) | above 0 with 30+ of each | below 0 |
| Unprotected shares or failed flattens | 0 | any |

Thirty sessions is about 40 trades. That tests the software well and the edge poorly.
