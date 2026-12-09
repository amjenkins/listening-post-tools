#!/usr/bin/env python3
"""
verify_indicators.py — closing prices for The Listening Post's Macro
Indicators table.

What changed on 8 December 2026, and why
----------------------------------------
Max replied to Issue 84 (7 December 2026): "Its unacceptable that you
continue to mistake trading numbers ... Send me a report explaining your
mistake and the systematic changes you've made to foreclose it from
recurring." The cause was in this job:

1. The workflow ran at 19:30 UTC, before the 21:00 UTC (4pm New York) close,
   and GitHub started it at unpredictable times: 20:13 UTC on 3 December
   (mid-session), but most nights between midnight and 09:00 UTC.
2. The old fetch took Yahoo's *latest* daily bar. During trading that bar
   holds the live price. After midnight UTC, futures and FX bars already
   belong to the next day. So the file carried a mid-session S&P 500
   (7,399.30 on 3 December; the close was 7,405.98) or next-day prices for
   oil, gold, the dollar and FX, each labelled as a close.

This version:
- Works out the session being reported (the last US equity session that has
  closed, from the S&P 500's own trading calendar) and takes each
  instrument's figure *for that date*, never "the latest bar".
- Uses a defined close for each row: the official index close at 4pm New
  York for the S&P 500 and Nasdaq Composite; the 5pm New York rate for the
  dollar index and FX (the market's usual daily cut-off); the daily bar for
  the futures session ending that day for Brent, WTI and gold (see each
  row's `close_definition`).
- Refuses a session that has not finished (`session_complete: false`).
- Gives each row its previous-session close and a year-ago close from the
  same series, each with its date, so Change and Y/Y never rest on a figure
  printed in an earlier issue.
- Can be started on demand (workflow_dispatch) by the 5:48pm New York build,
  which waits for it, so GitHub's schedule delays no longer matter.
- `session_date` can be given as an input to recompute a past session. Such
  runs write only data/closes/<date>.json and leave data/latest.json alone.

Sources: Yahoo Finance's chart API for every row. A second source where a
like-for-like one is reachable: Twelve Data's hourly series at 5pm New York
for EUR/USD and USD/JPY (Max's free key; it does not cover indices or
commodities). Stooq, which refused GitHub's runners on every row since
September, is no longer called. Rows without a second source say so; the
Listening Post's build adds a dated published close for them (run steps,
Step 6, Macro Indicators g).

Output: data/latest.json (the session being reported) and
data/closes/<session_date>.json (a copy kept per session). The exit code is
always 0; failures are recorded in the file, not raised.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Minutes after a session's end before its figure counts as final. Yahoo
# posts the official index close a few minutes after 4pm.
SETTLE_MINUTES = 20

# kind:
#   "index"   official close at 16:00 New York, from the daily bar for the date
#   "futures" daily bar for the futures session that ends at 17:00 New York
#             on the date (Globex/NYMEX/COMEX trading day)
#   "fx"      the rate at 17:00 New York, from Yahoo's hourly bar 16:00-17:00
ROWS = [
    {"key": "sp500", "label": "S&P 500", "yahoo": "^GSPC", "kind": "index", "decimals": 2},
    {"key": "nasdaq_composite", "label": "Nasdaq Composite", "yahoo": "^IXIC", "kind": "index", "decimals": 2},
    {"key": "brent_crude", "label": "Brent Crude (front-month futures)", "yahoo": "BZ=F", "kind": "futures", "decimals": 2},
    {"key": "wti_crude", "label": "WTI Crude (front-month futures)", "yahoo": "CL=F", "kind": "futures", "decimals": 2},
    {"key": "gold", "label": "Gold (COMEX futures, front-month)", "yahoo": "GC=F", "kind": "futures", "decimals": 2},
    {"key": "dxy", "label": "US Dollar Index (DXY)", "yahoo": "DX-Y.NYB", "kind": "fx", "decimals": 2},
    {"key": "eurusd", "label": "EUR/USD", "yahoo": "EURUSD=X", "kind": "fx", "decimals": 4, "twelvedata": "EUR/USD", "tolerance": 0.0005},
    {"key": "usdjpy", "label": "USD/JPY", "yahoo": "JPY=X", "kind": "fx", "decimals": 2, "twelvedata": "USD/JPY", "tolerance": 0.05},
]

SESSION_END = {"index": dtime(16, 0), "futures": dtime(17, 0), "fx": dtime(17, 0)}

CLOSE_DEFINITION = {
    "index": "Official close at 4pm New York (Yahoo daily bar for the session date).",
    "futures": "Exchange settlement for the session date from CME Group's daily settlements, for the contract Yahoo names. If CME could not be read (settlement_error), Yahoo's daily bar for the futures trading day ending 5pm New York, which on the night can be the last trade rather than the settlement.",
    "fx": "Rate at 5pm New York on the session date (close of Yahoo's 4pm-5pm hourly bar).",
}

TWELVE_DATA_API_KEY = os.environ.get("TWELVE_DATA_API_KEY", "")


# ---------------------------------------------------------------------------
# HTTP and Yahoo helpers
# ---------------------------------------------------------------------------

def _http_get(url, timeout=20):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _epoch(dt):
    return int(dt.timestamp())


def yahoo_chart(symbol, start_dt, end_dt, interval):
    """Returns (meta, [(start_datetime_utc, close), ...]) for bars that start
    in [start_dt, end_dt). Bars with a null close are dropped."""
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(symbol)}?period1={_epoch(start_dt)}&period2={_epoch(end_dt)}"
        f"&interval={interval}&includePrePost=false"
    )
    last_exc = None
    for attempt in range(3):
        try:
            data = json.loads(_http_get(url))
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            time.sleep(2 + attempt * 3)
    else:
        raise ValueError(f"yahoo {symbol}: request failed ({last_exc})")
    result = (data.get("chart") or {}).get("result")
    if not result:
        raise ValueError(f"yahoo {symbol}: no result (error={(data.get('chart') or {}).get('error')})")
    result = result[0]
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    bars = [
        (datetime.fromtimestamp(ts, tz=timezone.utc), float(c))
        for ts, c in zip(stamps, closes)
        if c is not None
    ]
    return meta, bars


def trading_date(bar_start_utc, kind):
    """The trading date a daily bar belongs to, in New York time. A futures
    trading day starts at 6pm New York the evening before, so a bar that
    starts at or after 5pm belongs to the next calendar day."""
    local = bar_start_utc.astimezone(NY)
    if kind == "futures" and local.time() >= dtime(17, 0):
        return local.date() + timedelta(days=1)
    return local.date()


def daily_series(symbol, kind, first_day, last_day):
    """{trading_date: close} for daily bars between first_day and last_day."""
    start = datetime.combine(first_day - timedelta(days=2), dtime(0, 0), NY)
    end = datetime.combine(last_day + timedelta(days=2), dtime(0, 0), NY)
    meta, bars = yahoo_chart(symbol, start, end, "1d")
    series = {}
    for start_utc, close in bars:
        series[trading_date(start_utc, kind)] = close
    return meta, bars, series


def fx_close_at_5pm(symbol, day):
    """(close, bar_start_ny) of the hourly bar that ends at 5pm New York on
    `day`, or the last hourly bar before 5pm if that one is missing."""
    start = datetime.combine(day, dtime(0, 0), NY)
    end = datetime.combine(day, dtime(18, 0), NY)
    _meta, bars = yahoo_chart(symbol, start, end, "1h")
    cutoff = datetime.combine(day, dtime(17, 0), NY)
    best = None
    for start_utc, close in bars:
        start_ny = start_utc.astimezone(NY)
        if start_ny < cutoff:
            best = (close, start_ny)
    if best is None:
        raise ValueError(f"yahoo {symbol}: no hourly bar before 5pm New York on {day}")
    return best


def previous_weekday(day):
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def weekday_on_or_before(day):
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def year_ago(day):
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 February
        return day.replace(year=day.year - 1, day=28)


# ---------------------------------------------------------------------------
# Exchange settlement for futures rows (added 9 December 2026)
# ---------------------------------------------------------------------------
# Why: on the night, Yahoo's daily futures bar holds the last trade, not the
# exchange settlement. COMEX gold settles at 1:30pm New York and keeps
# trading. On 8 December the 5:49pm run read February gold at 3,783.60
# (-0.03%) while the settlement was 3,797.10 (+0.3%, Reuters), so Issue 85
# left gold out. Yahoo's bar only turned into the settlement hours later.
# Max asked for this fix on 9 December 2026 ("Make the gold fix").
#
# CME publishes each day's settlements on its settlements page; this reads
# the JSON behind it. The contract month is the one Yahoo names in its
# shortName ("Gold Feb 27"); where Yahoo names none (Brent), the nearest
# listed month is used. If CME cannot be read, the row keeps Yahoo's bar
# and says so in `settlement_error`, and the build looks for a published
# settlement instead.

CME_PRODUCTS = {
    "GC=F": {"id": 437, "name": "COMEX Gold"},
    "CL=F": {"id": 425, "name": "NYMEX WTI Crude Oil"},
    "BZ=F": {"id": 424, "name": "NYMEX Brent Crude Oil Last Day Financial"},
}

_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def _num(text):
    if text is None:
        return None
    t = str(text).strip().replace(",", "")
    t = re.sub(r"[AB]$", "", t)  # CME marks ask/bid-derived figures with A/B
    if t in ("", "-", "UNCH"):
        return 0.0 if t == "UNCH" else None
    try:
        return float(t)
    except ValueError:
        return None


def contract_month(short_name):
    """'Gold Feb 27' -> 'FEB 27'; None if the name carries no month."""
    m = re.search(r"\b(" + "|".join(_MONTHS) + r")[a-z]*\s+(\d{2})\b", short_name or "", re.IGNORECASE)
    return f"{m.group(1).upper()} {m.group(2)}" if m else None


def cme_settlement(symbol, short_name, day):
    """{'month','settle','change','prior_settle','trade_date','url'} for the
    contract Yahoo names (or the nearest listed month) on `day`."""
    product = CME_PRODUCTS[symbol]
    trade_date = day.strftime("%m/%d/%Y")
    url = (
        "https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/"
        f"{product['id']}/FUT?strategy=DEFAULT&tradeDate={urllib.parse.quote(trade_date, safe='')}"
        f"&pageSize=500&_t={int(time.time() * 1000)}"
    )
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.cmegroup.com/markets/metals/precious/gold.settlements.html",
    })
    last_exc = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            time.sleep(2 + attempt * 3)
    else:
        raise ValueError(f"cme {product['name']}: request failed ({last_exc})")
    rows = [r for r in (data.get("settlements") or []) if str(r.get("month", "")).strip().upper() not in ("", "TOTAL")]
    if not rows:
        raise ValueError(f"cme {product['name']}: no settlements for {trade_date} (keys {sorted(data)[:8]})")
    published = str(data.get("tradeDate") or "").strip()
    if published and published != trade_date:
        raise ValueError(f"cme {product['name']}: page shows trade date {published}, wanted {trade_date}")
    want = contract_month(short_name)
    if want:
        pick = [r for r in rows if " ".join(str(r.get("month")).upper().split()) == want]
        if not pick:
            raise ValueError(f"cme {product['name']}: no {want} row (months {[r.get('month') for r in rows[:6]]})")
        row = pick[0]
    else:
        row = next((r for r in rows if _num(r.get("settle")) is not None), rows[0])
    settle = _num(row.get("settle"))
    if settle is None:
        raise ValueError(f"cme {product['name']}: {row.get('month')} has no settlement yet for {trade_date}")
    change = _num(row.get("change"))
    return {
        "month": " ".join(str(row.get("month")).upper().split()),
        "settle": settle,
        "change": change,
        "prior_settle": (settle - change) if change is not None else None,
        "trade_date": day.isoformat(),
        "url": url.split("&_t=")[0],
    }


# ---------------------------------------------------------------------------
# Session being reported
# ---------------------------------------------------------------------------

def reported_session(now_utc, override=None):
    """The last US equity session that has closed, from the S&P 500's own
    daily bars (so weekends and market holidays are handled by the
    exchange calendar, not by a hand-kept list)."""
    if override:
        return date.fromisoformat(override)
    now_ny = now_utc.astimezone(NY)
    _meta, _bars, series = daily_series("^GSPC", "index", now_ny.date() - timedelta(days=12), now_ny.date())
    cutoff = datetime.combine(now_ny.date(), SESSION_END["index"], NY) + timedelta(minutes=SETTLE_MINUTES)
    done = [d for d in series if d < now_ny.date() or (d == now_ny.date() and now_ny >= cutoff)]
    if not done:
        raise ValueError("no completed S&P 500 session in the last 12 days")
    return max(done)


def session_complete(kind, session, now_utc):
    end = datetime.combine(session, SESSION_END[kind], NY) + timedelta(minutes=SETTLE_MINUTES)
    return now_utc >= end.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Second source (FX only): Twelve Data's hourly bar at 5pm New York
# ---------------------------------------------------------------------------

def twelvedata_fx_5pm(symbol, day):
    if not TWELVE_DATA_API_KEY:
        raise ValueError("twelvedata: TWELVE_DATA_API_KEY is not set")
    params = {
        "symbol": symbol,
        "interval": "1h",
        "timezone": "America/New_York",
        "start_date": f"{day.isoformat()} 16:00:00",
        "end_date": f"{day.isoformat()} 16:59:00",
        "apikey": TWELVE_DATA_API_KEY,
    }
    url = "https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(params)
    data = json.loads(_http_get(url))
    values = data.get("values") if isinstance(data, dict) else None
    if not values:
        code = data.get("code") if isinstance(data, dict) else "?"
        message = data.get("message") if isinstance(data, dict) else str(data)[:150]
        raise ValueError(f"twelvedata: no 4pm-5pm bar (code={code}, message={message})")
    bar = values[0]
    return float(bar["close"]), bar.get("datetime")


# ---------------------------------------------------------------------------
# One row
# ---------------------------------------------------------------------------

def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return round((a / b - 1.0) * 100.0, 2)


def build_row(row, session, now_utc, log):
    kind, sym, dp = row["kind"], row["yahoo"], row["decimals"]
    out = {
        "key": row["key"],
        "label": row["label"],
        "decimals": dp,
        "kind": kind,
        "close_definition": CLOSE_DEFINITION[kind],
        "session_date": session.isoformat(),
        "session_complete": session_complete(kind, session, now_utc),
        "source_a": {"name": "Yahoo Finance", "symbol": sym},
        "source_b": {"name": "none"},
    }
    ya = year_ago(session)
    try:
        if kind in ("index", "futures"):
            meta, bars, series = daily_series(sym, kind, weekday_on_or_before(ya) - timedelta(days=7), session)
            out["source_a"]["instrument"] = {
                k: meta.get(k) for k in ("shortName", "longName", "exchangeName", "instrumentType", "currency")
                if meta.get(k) is not None
            }
            for start_utc, close in bars[-4:]:
                log.append(f"  {sym} bar start {start_utc:%Y-%m-%d %H:%M} UTC "
                           f"({start_utc.astimezone(NY):%a %H:%M} NY) -> trading date "
                           f"{trading_date(start_utc, kind)} close {close}")
            if session not in series:
                raise ValueError(f"yahoo {sym}: no daily bar for {session}")
            close = series[session]
            earlier = sorted(d for d in series if d < session)
            prev_day = earlier[-1] if earlier else None
            ya_days = sorted(d for d in series if d <= ya)
            ya_day = ya_days[-1] if ya_days else None
            prev_close = series.get(prev_day) if prev_day else None
            ya_close = series.get(ya_day) if ya_day else None
            out["source_a"]["close_time"] = (
                "16:00 New York" if kind == "index" else "futures trading day ending 17:00 New York"
            )
        else:
            close, bar_ny = fx_close_at_5pm(sym, session)
            out["source_a"]["close_time"] = f"{(bar_ny + timedelta(hours=1)):%H:%M} New York"
            prev_day = previous_weekday(session)
            prev_close, _ = fx_close_at_5pm(sym, prev_day)
            ya_day = weekday_on_or_before(ya)
            ya_close, _ = fx_close_at_5pm(sym, ya_day)
            log.append(f"  {sym} 5pm NY {session}: {close}; prev {prev_day}: {prev_close}; year-ago {ya_day}: {ya_close}")

        out["source_a"]["value"] = round(close, dp)
        out["source_a"]["as_of"] = session.isoformat()
        if kind == "futures" and sym in CME_PRODUCTS:
            try:
                st = cme_settlement(sym, (out["source_a"].get("instrument") or {}).get("shortName"), session)
                # Same contract check: a settlement more than 3% from Yahoo's
                # bar is a different month, not a correction.
                if abs(st["settle"] / close - 1.0) > 0.03:
                    raise ValueError(
                        f"cme {st['month']} settlement {st['settle']} is more than 3% from Yahoo's {close}; "
                        "likely a different contract month"
                    )
                out["settlement"] = {
                    "source": "CME Group daily settlements",
                    "contract": st["month"],
                    "trade_date": st["trade_date"],
                    "settle": round(st["settle"], dp),
                    "prior_settle": round(st["prior_settle"], dp) if st["prior_settle"] is not None else None,
                    "url": st["url"],
                }
                log.append(f"  {sym} CME settlement {session} {st['month']}: {st['settle']} (change {st['change']})")
                close = st["settle"]
                if st["prior_settle"] is not None:
                    prev_close = st["prior_settle"]
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                out["settlement_error"] = str(exc)
                log.append(f"  {sym} CME settlement failed: {exc}")
        out["close"] = round(close, dp)
        out["prev_session_date"] = prev_day.isoformat() if prev_day else None
        out["prev_close"] = round(prev_close, dp) if prev_close is not None else None
        out["change_pct"] = pct(close, prev_close)
        out["year_ago_date"] = ya_day.isoformat() if ya_day else None
        out["year_ago_close"] = round(ya_close, dp) if ya_close is not None else None
        out["yoy_pct"] = pct(close, ya_close)
    except Exception as exc:  # noqa: BLE001 - recorded, not raised
        out["source_a"]["error"] = str(exc)
        out["close"] = None

    if row.get("twelvedata") and out.get("close") is not None:
        try:
            b_value, b_dt = twelvedata_fx_5pm(row["twelvedata"], session)
            out["source_b"] = {
                "name": "Twelve Data (hourly bar ending 5pm New York)",
                "symbol": row["twelvedata"],
                "value": round(b_value, dp),
                "as_of": b_dt,
            }
        except Exception as exc:  # noqa: BLE001
            out["source_b"] = {"name": "Twelve Data", "symbol": row["twelvedata"], "error": str(exc)}

    a = out.get("close")
    b = out["source_b"].get("value")
    st = out.get("settlement")
    if a is None:
        out["match"] = None
        out["status"] = f"FAILED — no figure for {session} ({out['source_a'].get('error')})"
    elif not out["session_complete"]:
        out["match"] = None
        out["status"] = f"NOT COMPLETE — the {session} session has not finished; do not print this as a close"
    elif st is not None:
        out["match"] = None
        out["status"] = (
            f"SETTLED — CME settlement {st['settle']} for the {st['contract']} contract on {session}; "
            f"Yahoo's bar at run time was {out['source_a']['value']}. Print the settlement"
        )
    elif b is not None:
        # FX has no single official close: dealers' 5pm rates differ by a
        # pip or two. Agreement within `tolerance` (5 pips) confirms the
        # figure; the printed level is Yahoo's 5pm New York rate.
        tol = row.get("tolerance", 0)
        out["tolerance"] = tol
        out["match"] = abs(a - b) <= tol + 1e-12
        out["status"] = (
            f"CONFIRMED — Twelve Data's 5pm rate {b} is within {tol} of Yahoo's; print {a} (5pm New York)"
            if out["match"]
            else f"DISAGREEMENT — Yahoo {a} vs Twelve Data {b} at the same 5pm New York cut-off, more than {tol} apart"
        )
    else:
        out["match"] = None
        out["status"] = "SINGLE-SOURCE (Yahoo) — add a dated published close as the second figure"
    return out


def main():
    now_utc = datetime.now(timezone.utc)
    override = (os.environ.get("SESSION_DATE") or "").strip() or None
    log = []
    try:
        session = reported_session(now_utc, override)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not work out the session: {exc}")
        return 0

    rows = []
    for row in ROWS:
        rows.append(build_row(row, session, now_utc, log))
        time.sleep(1)

    payload = {
        "generated_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session_date": session.isoformat(),
        "session_rule": (
            "The last US equity session that had closed (4pm New York plus "
            f"{SETTLE_MINUTES} minutes) when this ran"
            + (f"; recomputed for {session} on request" if override else "")
            + "."
        ),
        "note": (
            "Each row is that instrument's close for session_date as defined in "
            "close_definition, never the latest price. Print a row only if "
            "session_complete is true. change_pct is against prev_close on "
            "prev_session_date; yoy_pct against year_ago_close on year_ago_date."
        ),
        "rows": rows,
    }

    os.makedirs("data/closes", exist_ok=True)
    with open(f"data/closes/{session.isoformat()}.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    if not override:
        with open("data/latest.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")

    print(f"Session reported: {session} (generated {payload['generated_at']})")
    for r in rows:
        print(f"{r['label']:36s} close {r.get('close')}  prev {r.get('prev_session_date')} {r.get('prev_close')}  "
              f"chg {r.get('change_pct')}%  y/y {r.get('year_ago_date')} {r.get('yoy_pct')}%  | {r['status']}")
    print("Bars read (for checking the date mapping):")
    for line in log:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
