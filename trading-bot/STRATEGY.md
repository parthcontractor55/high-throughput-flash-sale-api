# Strategy Bible, audit changelog and architecture

All thresholds live in `config.py`. They were chosen before any backtest and were not fitted to the results.

## 1. Audit changelog

### Pass 1: edge, expectancy, intermarket
| Flaw found | Rule added or changed |
|---|---|
| The exit plan was assumed to add expectancy | It does not. See the proof in section 3: with no directional edge, expectancy equals minus costs |
| A breakout could be bought on every bar above the range | The break must be fresh, or a retest within 6 bars |
| Tiny structural stops made position sizes explode | Minimum stop (0.08 / 0.10 ATR) and a notional cap per symbol |
| Wide stops were silently tightened to fit the cap | The trade is rejected instead |
| A Mode C fade could follow a stopped breakout straight away | 15-minute cooldown, plus 3 new bars and a setup that formed entirely after the stop |
| Mode C could fade a break with real volume | A strong-volume close outside the range disqualifies the fakeout |
| VWAP often sits between a Mode C entry and its target | VWAP counts as the obstacle for the 1.5R test when it is ahead of price |
| An NVDA earnings gap could veto SPY and QQQ | NVDA is isolated when its gap exceeds 1.25 ATR or the date is listed |
| Rule 201 (SSR) carries into the next day | The prior session's low is checked as well as today's |

### Pass 2: Claude gate
| Flaw found | Rule added or changed |
|---|---|
| SDK retries could blow through the 4s limit | `max_retries=0`, and the whole call is wrapped in a 4s timeout |
| Pydantic ranges are not enforced by the API schema | The SDK re-validates locally; an out-of-range value rejects the trade |
| 1-hour cache writes cost 2x and reads 0.1x | Caching only pays from the 3rd call within an hour. This bot will often make fewer, so expect no saving. It is kept because you asked for it, and cache use is logged |
| Short prompts are silently not cached | `cache_read` / `cache_write` are logged on every call. If both stay 0, the prompt is under your model's minimum |
| Price can move while Claude thinks | Re-quote; abort beyond 0.04 ATR adverse, or if price is through the stop |
| Rejections by cooldown or cap would skew the alpha tracker | They are excluded from the counterfactual |

### Pass 3: IBKR engineering
| Flaw found | Rule added or changed |
|---|---|
| Cancelling a partly filled parent can take its stop with it | Protection is re-verified per tranche and rebuilt as an OCA pair at the filled size |
| A live stop can fire during flattening and flip the position | Cancel, confirm, close, verify. If a cancel is unconfirmed, no closing order is sent |
| A dropped 5-second bar corrupts ORB and VWAP | A minute without all 12 pieces triggers a backfill |
| A missing opening minute gives a wrong ORB | No ORB, so no trades |
| Restart could duplicate trades or reset losses | Day state is in SQLite; positions, orders and executions are reconciled first; unknown positions lock the symbol |
| Replay could peek at the future | A test changes all prices after a cut-off and checks that earlier decisions are identical |

## 2. Rules

**Opening range:** 09:30:00-09:44:59 ET. Signals use completed 5-minute bars. Entries run from 09:50 to close minus 60
minutes, and everything is flat by close minus 10 minutes. Half days shift both.

**Filters**
| | SPY, QQQ | NVDA, PLTR |
|---|---|---|
| ORB height / ATR14 | 0.12-0.70 | 0.15-0.75 |
| Same-slot RVOL on breakouts | 1.10 | 1.30 |
| Max chase past the level | 0.15 ATR | 0.20 ATR |
| Stop distance | 0.08-0.40 ATR | 0.10-0.45 ATR |
| Max opening gap | 1.50 ATR | 1.25 ATR |
| Max spread (also 2% of ATR) | 2 bps | 6 bps |
| Max notional | 100% of equity | 50% of equity |

Macro blackout: 15 minutes before to 30 minutes after each time in `events.json`.

**Mode A, long.** Close above ORB high + 0.02 ATR, fresh or a retest. RVOL passes, price is above a rising VWAP,
EMA9 > EMA20 and close > EMA9, upper wick <= 40% of the bar. Stop: below the lower of the signal bar's low and
ORB high - 25% of the range.

**Mode B, short.** Exact mirror, plus no SSR, no halt and IBKR shortable shares >= 10x the order.

**Mode C, inside the range.** Never on an aligned trend day. Needs 1.5R before VWAP or the far boundary.
- C1 fakeout: a pierce in the last 3 bars without a strong-volume close outside, then a close at least 10% of the range
  back inside. Stop beyond the pierce extreme.
- C2 rejection: a wick >= 50% of the bar touching the boundary or VWAP, with the close moving away. Stop beyond the wick.

**State machine:** `WAITING_ORB -> READY -> PENDING_ENTRY -> IN_POSITION -> COOLDOWN -> READY`. `LOCKED_OUT_DAY` after 2
trades. Illegal transitions raise an error.

**Intermarket.** A symbol's bias is +1 or -1 only when VWAP side, VWAP slope and 15-minute momentum agree.
| Regime | Definition |
|---|---|
| ALIGNED_TREND_UP / DOWN | SPY and QQQ share a bias, at least one net break of an ORB, VIX not moving >3% against it |
| BALANCED_RANGE | Both inside their ORB with no opposing bias |
| DIVERGENT_CHOP | Anything else |

| Trade | Must agree | Can never veto |
|---|---|---|
| SPY | QQQ, NVDA (unless isolated) | PLTR |
| QQQ | SPY, NVDA (unless isolated) | PLTR |
| NVDA | SPY and QQQ; no chop | PLTR |
| PLTR | SPY and QQQ; no chop | - |

Hard vetoes: against an aligned trend, Mode C on a trend day, Mode C while an index breaks the other way, and any
missing SPY or QQQ data. Without VIX the bot uses VIXY, then SPY/QQQ only.

**Risk.** 0.5% of equity per trade (hard max 1.0%), times Claude's 0.5-1.0 multiplier. Max 2 positions in one direction,
1.5% total open risk. The day halts at the tighter of -2R and -1.5%, counting open losses, or after 3 straight losses.

**Claude gate.** The prompt and `TradeDecisionModel` schema are in `claude_brain.py`. Executes only on APPROVE with
confidence >= 75. Timeout, error, bad schema, cooldown (5 minutes per symbol) and cap (30 per day) all reject.

## 3. Expectancy

Half exits at +1.5R. The rest runs with its stop at breakeven, up to +3R, trailing 1R behind after 2R.
Ignoring the trail, with `p` = chance of 1.5R before the stop, `q` = chance of 3R before breakeven, `c` = cost in R:

`E = p(0.75 + 1.5q) - (1 - p) - c`, so breakeven `p = (1 + c) / (1.75 + 1.5q)`

| q | c = 0 | c = 0.05R | c = 0.10R |
|---|---|---|---|
| 0.30 | 45.5% | 47.7% | 50.0% |
| 0.50 | 40.0% | 42.0% | 44.0% |
| 0.60 | 37.7% | 39.6% | 41.5% |

For a price with no drift, `p` = 1/2.5 = 40% and `q` = 50%, giving `E = -c` exactly. The exits shape the ride. Any profit
has to come from the entries.

## 4. Architecture

```
5s bars -> 1m aggregator (backfill on gaps) -> SymbolData -> Context -> detect()
                                                                          |
SPY/QQQ/NVDA/VIX -> classify() -> veto() ---------------------------------+
                                                                          v
                risk checks -> Claude (4s, fail closed) -> re-quote -> size -> brackets -> settle and protect
```
Live and replay both call `pipeline.py`, so the rules cannot drift apart.

- **Startup:** paper port check before the socket opens, account check, qualify, 15 days of minute bars, daily ATR,
  restore SQLite, reconcile, then subscribe.
- **Flatten:** cancel all, confirm, close the net, verify zero. Retries each second and logs CRITICAL until flat.
- **Replay bar order:** open orders fill at the bar's open, then stops and targets, then the close is processed and new
  signals are queued for the next open.
- **Replay fills:** stop beats target in the same bar, stops gap to the open, targets need one cent of trade-through, and
  the runner is stopped at breakeven if the T1 bar touched it.
