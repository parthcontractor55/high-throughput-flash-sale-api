# Backtest results

**The original rules lose money. A simpler version made a small gain that is not proven. Do not use real funds.**

## Follow-up: a simpler version
Three versions were declared together, all trading only SPY and QQQ breakouts (no inside-range trades, no NVDA or PLTR),
one trade per symbol per day. The best on 2020-2023 was then run once on 2024-2026. All numbers are after costs.

| Version | Period | Trades | Win rate | Average R | 95% interval | Sum of P&L |
|---|---|---|---|---|---|---|
| Same exits (1.5R / 3R) | Oct 2020-2023 | 621 | 42.4% | +0.012 | -0.090 to 0.125 | +$2,621 |
| Hold to the close | Oct 2020-2023 | 621 | 33.7% | +0.081 | -0.074 to 0.242 | +$11,429 |
| **Wide targets (3R / 6R)**, chosen | Oct 2020-2023 | 621 | 35.4% | +0.085 | -0.054 to 0.233 | +$11,844 |
| **Wide targets, check** | Jan 2024-Mar 2026 | 392 | 38.0% | **+0.063** | -0.104 to 0.240 | **+$7,641** |

- The gain survived the check, but the interval includes zero, so it could still be luck.
- It is small. $7,641 on $100,000 over 27 months compares with 36.8% for simply holding SPY (price only, no dividends).
- The check is not perfectly clean: the idea of dropping Mode C, NVDA and PLTR came after seeing the full-period table below.
- 2025 was slightly negative (-0.013R). Worst drawdown over the whole period was $8,854.
- On the recent 40 sessions it made +$5,425 on 20 trades, far too few to mean anything.

Run it with `--variant bo_wide_targets`.

# Original rules

**These lose money.** Over 5.4 years the strategy averaged -0.08R per trade after
costs. With costs removed it averaged +0.007R, which is zero for practical purposes. There is no measurable edge.

## Main test: 26 Oct 2020 to 31 Mar 2026
1,362 sessions, 1-minute bars, $100,000 account reset every half-year, 0.5% risk. Every signal is approved.

| | Raw rules | Fixed red-flag filter | Raw rules, zero costs |
|---|---|---|---|
| Trades | 2,482 | 1,844 | 2,491 |
| Win rate | 40.0% | 40.8% | 40.9% |
| Average R | **-0.082** | -0.060 | +0.007 |
| 95% interval | -0.132 to -0.029 | -0.119 to +0.004 | -0.043 to +0.062 |
| Profit factor | 0.88 | 0.90 | 1.02 |
| Sum of P&L | -$49,745 | -$32,902 | +$6,638 |
| Max drawdown | $59,686 | $45,988 | $15,506 |

Raw rules by group:

| Group | Trades | Average R | 95% interval |
|---|---|---|---|
| 2020 (from 26 Oct) | 84 | -0.005 | -0.307 to 0.303 |
| 2021 | 415 | -0.096 | -0.222 to 0.028 |
| 2022 | 490 | -0.067 | -0.177 to 0.050 |
| 2023 | 498 | -0.132 | -0.246 to -0.010 |
| 2024 | 435 | -0.118 | -0.233 to 0.001 |
| 2025 | 438 | -0.020 | -0.139 to 0.111 |
| 2026 (to 31 Mar) | 122 | -0.029 | -0.264 to 0.205 |
| Mode A, breakout long | 760 | -0.036 | -0.128 to 0.054 |
| Mode B, breakout short | 842 | -0.051 | -0.144 to 0.044 |
| Mode C1, fakeout | 411 | -0.179 | -0.288 to -0.070 |
| Mode C2, rejection | 469 | -0.125 | -0.230 to -0.016 |
| SPY | 684 | -0.057 | -0.150 to 0.036 |
| QQQ | 773 | -0.055 | -0.143 to 0.035 |
| NVDA | 565 | -0.148 | -0.234 to -0.059 |
| PLTR | 460 | -0.081 | -0.184 to 0.024 |

Every year, mode and symbol is negative.

## Recent window: 26 Oct to 21 Dec 2026
40 sessions of Yahoo 5-minute bars: 59 trades, +0.24R average, +5.4%, 95% interval -0.07 to +0.55. The red-flag filter
kept 43 trades at +0.53R. The same filter lost money over 5.4 years, so treat this window as luck until proven otherwise.

## What this does not test
- **Claude's judgment.** No API key was available. Claude would have to add about 0.08R per trade just to break even.
  The 4-second limit, its approvals and its size cuts are all untested.
- **The live order path.** It has only run against a fake broker.
- **Every input.** Replay has no VIX, halts or shortable shares. Spreads and slippage are fixed assumptions (SPY/QQQ
  0.65 bps per side, NVDA/PLTR 2.1 bps). The FOMC blackout covers 2026 only.

## Method
- The original thresholds were set before testing and never tuned. The follow-up above is the only later change.
- Intervals resample whole days, because trades on one day are related. The recent window resamples trades.
- Data: public Hugging Face datasets, `CryptoSpartan/stocks_bars_1m` (QQQ, NVDA, PLTR) and `mito0o852/OHLCV-1m` (SPY). On
  one month of QQQ they differed by 0.002% in price on average. NVDA was adjusted for its 2021 and 2024 splits. Three bad
  SPY ticks were clipped. 28 SPY sessions have missing minutes; a gap in the opening range means no trades that day.
- Yahoo 1-minute results were discarded because some bars carry the running daily volume.
- Raw numbers: `results/long_1m_2020-2026.json` and `results/recent_5m_*.json`.
