"""NYSE sessions, including 13:00 ET early closes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd

from config import ET, StrategyConfig


@dataclass(frozen=True)
class SessionTimes:
    day: date
    open: datetime
    close: datetime
    orb_end: datetime
    entry_cutoff: datetime
    flatten_at: datetime

    @property
    def is_half_day(self) -> bool:
        return self.close - self.open < timedelta(hours=6)


@lru_cache(maxsize=1)
def _cal() -> xcals.ExchangeCalendar:
    return xcals.get_calendar("XNYS")


def session_times(day: date, cfg: StrategyConfig = StrategyConfig()) -> SessionTimes | None:
    """None when the NYSE is closed that day."""
    ts = pd.Timestamp(day)
    if not _cal().is_session(ts):
        return None
    op = _cal().session_open(ts).to_pydatetime().astimezone(ET)
    cl = _cal().session_close(ts).to_pydatetime().astimezone(ET)
    return SessionTimes(day, op, cl, op + timedelta(minutes=15),
                        cl - timedelta(minutes=cfg.entry_cutoff_min), cl - timedelta(minutes=cfg.flatten_min))


def sessions_between(start: date, end: date) -> list[date]:
    return [s.date() for s in _cal().sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))]
