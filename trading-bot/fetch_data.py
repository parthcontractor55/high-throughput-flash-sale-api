"""Download replay data from Yahoo's chart endpoint: about 30 days of 1m bars, 60 days of 5m bars, 1y daily."""
from __future__ import annotations

import csv
import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config import ET, SYMBOLS

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{s}?period1={a}&period2={b}&interval={i}&includePrePost=false"


def chart(symbol: str, a: datetime, b: datetime, interval: str) -> list[tuple[datetime, float, float, float, float, float]]:
    req = urllib.request.Request(URL.format(s=symbol, a=int(a.timestamp()), b=int(b.timestamp()), i=interval),
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        res: dict[str, Any] = json.load(r)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    rows = zip(res.get("timestamp", []), q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []),
               q.get("volume", []))
    return [(datetime.fromtimestamp(t, timezone.utc).astimezone(ET), o, h, l, c, v) for t, o, h, l, c, v in rows
            if None not in (o, h, l, c, v)]


def main(out: Path = Path("data")) -> None:
    out.mkdir(exist_ok=True)
    now = datetime.now(timezone.utc)
    for s in SYMBOLS:
        for interval, back, chunk in (("1m", 29, 7), ("5m", 59, 59)):
            rows, a = {}, now - timedelta(days=back)
            while a < now:
                b = min(a + timedelta(days=chunk), now)
                rows.update({r[0]: r for r in chart(s, a, b, interval)})
                a = b
                time.sleep(0.5)
            with open(out / f"{s}_{interval}.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ts", "open", "high", "low", "close", "volume"])
                # a bar off the interval grid is Yahoo's live partial bar
                w.writerows([ts.isoformat(), *r[1:]] for ts, r in sorted(rows.items())
                            if ts.second == 0 and ts.minute % int(interval[:-1]) == 0)
        with open(out / f"{s}_1d.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "open", "high", "low", "close", "volume"])
            w.writerows([r[0].date().isoformat(), *r[1:]] for r in chart(s, now - timedelta(days=400), now, "1d"))
        print(s, "ok")


if __name__ == "__main__":
    main()
