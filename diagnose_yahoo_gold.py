#!/usr/bin/env python3
"""One-off diagnostic (test branch only): what Yahoo returns for gold by interval.
Writes nothing."""
import json, time, urllib.request, urllib.parse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
NY = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
def ep(*a): return int(datetime(*a, tzinfo=NY).timestamp())
def get(sym, iv, a, b, pre="false"):
    u = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?period1={a}&period2={b}&interval={iv}&includePrePost={pre}"
    try:
        r = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=15)
        d = json.loads(r.read())["chart"]
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} {e.read()[:160]!r}"
    except Exception as e:
        return f"ERR {e}"
    if not d.get("result"): return f"no result {d.get('error')}"
    x = d["result"][0]; m = x["meta"]; t = x.get("timestamp") or []
    c = (x["indicators"]["quote"][0] or {}).get("close") or []
    f = lambda s: datetime.fromtimestamp(s, NY).strftime("%d %H:%M")
    full = [(f(s), v) for s, v in zip(t, c) if v is not None]
    return (f"{m.get('shortName')} | bars {len(t)}, with price {len(full)} | last {full[-3:]} | market price {m.get('regularMarketPrice')} at "
            f"{f(m['regularMarketTime']) if m.get('regularMarketTime') else None} | tz {m.get('exchangeTimezoneName')} | first trade {m.get('firstTradeDate')} | valid {m.get('validRanges')}")
D = [("29 Dec", ep(2026,12,29,0), ep(2026,12,29,18)), ("30 Dec", ep(2026,12,30,0), ep(2026,12,30,18)), ("31 Dec", ep(2026,12,31,0), ep(2026,12,31,18))]
for sym in ("GC=F", "GCG27.CMX", "GCJ27.CMX", "GCF27.CMX", "MGC=F", "SI=F", "BZH27.NYM", "CLG27.NYM"):
    print("==", sym)
    print("  1d 20 Dec-now:", get(sym, "1d", ep(2026,12,20,0), int(time.time())))
    for n, a, b in D: print(f"  1h {n}:", get(sym, "1h", a, b)); time.sleep(.3)
    if sym in ("GC=F", "GCG27.CMX", "CLG27.NYM"):
        for iv in ("60m", "30m", "15m", "5m", "1m"): print(f"  {iv} 31 Dec:", get(sym, iv, *D[2][1:])); time.sleep(.3)
        print("  1h 31 Dec pre/post:", get(sym, "1h", *D[2][1:], pre="true"))
        print("  1h 28 Dec-now:", get(sym, "1h", ep(2026,12,28,0), int(time.time())))
