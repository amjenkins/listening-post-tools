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
  closed) and takes each instrument's figure *for that date*, never "the
  latest bar".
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

What changed on 24 December 2026, and why
----------------------------------------
On 23 December 2026 the S&P 500, Nasdaq Composite and DBA rows compared
Wednesday with Monday. Yahoo's daily series had no close for Tuesday 22
December when the feed ran at 5:49pm (it was there the night before and again
later that night), and the code took "the previous session" to be the newest
earlier date Yahoo had a close for. The dates now come from the exchange's
holiday rules (`is_session`), for every row, and never from which bars Yahoo
returned. If Yahoo lacks the previous session's close, the feed uses the one
it recorded for that date in data/closes/; if there is none, prev_close is
empty, never an older day's.

What changed on 31 December 2026, and why
----------------------------------------
Brent, WTI and gold were read from Yahoo's front-month symbols (BZ=F, CL=F,
GC=F). Yahoo decides which contract those stand for, changes it around expiry
without saying so, and splices contracts together in the history. On 31
December 2026 the Brent row compared March (90.26) with February's final
settlement (87.03): 3.71%, where March against March was about 7%. WTI did the
same on 20 to 22 December, when January gave way to February. Each futures row
now names its contract itself,
from the exchanges' expiry rules (`contract_for`), and asks Yahoo for that
contract by its own symbol (for example BZH27.NYM). The close and the previous
close are always the same contract. Only the year-ago close still comes from
the front-month symbol, because an expired contract's own symbol is not
expected to stay available. If the contract has no price, the row fails and
says which contract; it never falls back to the front-month symbol.

Gold had a different fault. Its 5pm price came from Yahoo's hourly bars, and
by 30 December Yahoo no longer returned bars shorter than a day for any
futures contract (tested 31 December on gold, silver, Brent and WTI: none at
1h, 30m, 15m, 5m or 1m). Gold now reads the contract's last trade with its
time stamp, which Yahoo sends with the daily series. Between 5pm and the 6pm
reopening that is the 5pm price, and the time stamp shows it.

Sources: Yahoo Finance's chart API for every row. A second source where a
like-for-like one is reachable: Twelve Data's hourly series at 5pm New York
for EUR/USD and USD/JPY (Max's free key; it does not cover indices or
commodities); for DXY, the index computed from Twelve Data's 5pm rates for
its six currencies with ICE's formula; for the farm row (DBA), Twelve Data's
daily close (both added 19 December 2026). Stooq, which refused GitHub's runners on every row since
September, is no longer called. Rows without a second source say so; the
Listening Post's build adds a dated published close for them (run steps,
Step 6, Macro Indicators g).

Output: data/latest.json (the session being reported) and
data/closes/<session_date>.json (a copy kept per session). The exit code is
always 0; failures are recorded in the file, not raised.
"""

import json
import os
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
#   "futures_5pm"  that contract's price at 17:00 New York
#   "fx"      the rate at 17:00 New York, from Yahoo's hourly bar 16:00-17:00
# Rows with a "root" are futures: the contract comes from contract_for(), and
# "yahoo" (the front-month symbol) is used only for the year-ago close.
ROWS = [
    {"key": "sp500", "label": "S&P 500", "yahoo": "^GSPC", "kind": "index", "decimals": 2},
    {"key": "nasdaq_composite", "label": "Nasdaq Composite", "yahoo": "^IXIC", "kind": "index", "decimals": 2},
    {"key": "brent_crude", "label": "Brent Crude (front-month futures)", "yahoo": "BZ=F", "kind": "futures", "decimals": 2,
     "root": "BZ", "exchange": "NYM"},
    {"key": "wti_crude", "label": "WTI Crude (front-month futures)", "yahoo": "CL=F", "kind": "futures", "decimals": 2,
     "root": "CL", "exchange": "NYM"},
    {"key": "gold", "label": "Gold (COMEX futures, most active month, 5pm New York)", "yahoo": "GC=F", "kind": "futures_5pm", "decimals": 2,
     "root": "GC", "exchange": "CMX"},
    # DXY's second source (added 19 December 2026, Max's yes): the index
    # computed from Twelve Data's 5pm rates with ICE's published formula.
    # Issues 88 to 94 left DXY out because no dated second close could be found.
    {"key": "dxy", "label": "US Dollar Index (DXY)", "yahoo": "DX-Y.NYB", "kind": "fx", "decimals": 2,
     "dxy_formula": True, "tolerance": 0.05},
    {"key": "eurusd", "label": "EUR/USD", "yahoo": "EURUSD=X", "kind": "fx", "decimals": 4, "twelvedata": "EUR/USD", "tolerance": 0.0005},
    {"key": "usdjpy", "label": "USD/JPY", "yahoo": "JPY=X", "kind": "fx", "decimals": 2, "twelvedata": "USD/JPY", "tolerance": 0.10},
    # Farm prices (added 19 December 2026, Max's yes): the Invesco DB
    # Agriculture Fund, a fund that holds a basket of crop and livestock
    # futures. The charter's "broad agricultural index" never named an
    # instrument, so the row was left out of every issue from 77 to 94.
    {"key": "agriculture", "label": "Farm prices (Invesco DB Agriculture Fund, DBA)", "yahoo": "DBA",
     "kind": "etf", "decimals": 2, "twelvedata_daily": "DBA", "tolerance": 0.0},
]

SESSION_END = {"index": dtime(16, 0), "etf": dtime(16, 0), "futures": dtime(17, 0), "futures_5pm": dtime(17, 0), "fx": dtime(17, 0)}

CLOSE_DEFINITION = {
    "index": "Official close at 4pm New York (Yahoo daily bar for the session date).",
    "futures": "Yahoo daily bar for the futures trading day that ends at 5pm New York on the session date. On the session night this can be the last trade rather than the exchange settlement; the settlement reported by Reuters, DTN, Dow Jones or CME is the figure to print.",
    "fx": "Rate at 5pm New York on the session date (close of Yahoo's 4pm-5pm hourly bar).",
    "etf": "Closing price at 4pm New York on the session date (Yahoo daily bar). Change and Y/Y use Yahoo's dividend-adjusted closes, so a distribution does not show as a fall.",
    # Added 14 December 2026 for gold. CME posts its free settlement data at
    # midnight Chicago time (1am New York), and Yahoo's daily bar takes the
    # settlement only overnight, so no free source has the 1:30pm settlement
    # by the 5:48pm build. The 5pm price is final when trading pauses at 5pm,
    # and the feed keeps the one it reads that evening.
    "futures_5pm": "Price at 5pm New York on the session date, when COMEX trading pauses for the day (the contract's last trade of that session, with Yahoo's time stamp). Not the 1:30pm settlement. Yahoo keeps no 5pm price for a year earlier, so year_ago_close is that day's settlement.",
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


def etf_daily(symbol, first_day, last_day):
    """(meta, {date: close}, {date: adjusted close}) for an ETF's daily bars.
    The adjusted series allows for distributions (DBA pays one in December)."""
    start = datetime.combine(first_day - timedelta(days=2), dtime(0, 0), NY)
    end = datetime.combine(last_day + timedelta(days=2), dtime(0, 0), NY)
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(symbol)}?period1={_epoch(start)}&period2={_epoch(end)}"
        "&interval=1d&includePrePost=false"
    )
    data = json.loads(_http_get(url))
    result = ((data.get("chart") or {}).get("result") or [None])[0]
    if not result:
        raise ValueError(f"yahoo {symbol}: no result")
    stamps = result.get("timestamp") or []
    ind = result.get("indicators") or {}
    closes = (ind.get("quote") or [{}])[0].get("close") or []
    adj = (ind.get("adjclose") or [{}])[0].get("adjclose") or closes
    close_s, adj_s = {}, {}
    for ts, c, a in zip(stamps, closes, adj):
        if c is None:
            continue
        d = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(NY).date()
        close_s[d] = float(c)
        adj_s[d] = float(a if a is not None else c)
    return result.get("meta") or {}, close_s, adj_s


def fx_close_at_5pm(symbol, day, to_5pm=False):
    """(close, bar_start_ny) of the hourly bar that ends at 5pm New York on
    `day`, or the last hourly bar before 5pm if that one is missing.
    With to_5pm, for currencies,
    which trade through 5pm on every session, a missing 4pm-5pm bar is an
    error: Yahoo can lack the last hours for a while (24 December 2026, 7:33pm:
    the newest bar ended at 3pm), and an earlier hour is not the 5pm rate."""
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
    if to_5pm and best[1].time() < dtime(16, 0):
        raise ValueError(f"yahoo {symbol}: no 4pm-5pm bar on {day}; the last starts at {best[1]:%H:%M}")
    return best


def night_window(day):
    """The evening when `day`'s 5pm futures price can be read as it was:
    from 5pm New York until midnight. Yahoo can later replace a session's
    last bar with the 1:30pm settlement (found 14 December 2026: Friday
    11 December's 4:55pm bar read 3,743.70, the settlement, on Monday; the
    feed's 5:49pm run that Friday had 3,753.40). CME posts free settlement
    data at midnight Chicago time, so nothing is replaced before midnight
    New York."""
    return (
        datetime.combine(day, dtime(17, 0), NY).astimezone(timezone.utc),
        datetime.combine(day + timedelta(days=1), dtime(0, 0), NY).astimezone(timezone.utc),
    )


def stored_contract(r):
    """The contract month a stored row is for, such as "Feb 27". Rows stored
    before the contract was recorded carry it in Yahoo's name ("Gold Feb 27")."""
    month = (r.get("contract") or {}).get("month")
    if month:
        return month
    name = ((r.get("source_a") or {}).get("instrument") or {}).get("shortName") or ""
    return " ".join(name.split()[-2:])


def recorded_5pm(key, day, month):
    """(close, observed_at) for `day` from data/closes/<day>.json if that
    figure is for contract `month` and was read on its session night, else
    None. Each night the next contract's price is stored too, so the first
    day on a new contract has a previous close from that same contract."""
    path = f"data/closes/{day.isoformat()}.json"
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, ValueError):
        return None
    start, end = night_window(day)
    for r in stored.get("rows", []):
        if r.get("key") != key or r.get("kind") != "futures_5pm":
            continue
        nxt = r.get("next_contract") or {}
        if r.get("close") is not None and stored_contract(r) == month:
            close, obs = r["close"], (r.get("source_a") or {}).get("observed_at")
        elif nxt.get("close") is not None and nxt.get("month") == month:
            close, obs = nxt["close"], nxt.get("observed_at")
        else:
            continue
        if not obs:
            return None
        try:
            obs_dt = datetime.strptime(obs, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if start <= obs_dt < end:
            return close, obs
    return None


def recorded_row(key, day, month=None):
    """The row the feed stored for `day` in data/closes/, if it has a finished
    close (and, for futures, is for contract `month`), else None."""
    try:
        with open(f"data/closes/{day.isoformat()}.json", encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, ValueError):
        return None
    for r in stored.get("rows", []):
        if r.get("key") == key and r.get("close") is not None and r.get("session_complete"):
            if month and stored_contract(r) != month:
                return None
            return r
    return None


def futures_5pm_price(contract, key, day, now_utc):
    """One contract's 5pm New York price on `day`, as a dict: close, basis,
    observed_at, how, close_time, meta.
    basis "5pm": recorded on the session night, or read now as the last trade
    while its time stamp still falls in `day`'s session (trading reopens at
    6pm, and the last trade then belongs to the next session).
    basis "settlement": Yahoo's daily bar, read after 6am the next morning.
    basis "unclear": the daily bar read in between, when it can be either."""
    rec = recorded_5pm(key, day, contract["month"])
    if rec:
        return {"close": rec[0], "basis": "5pm", "observed_at": rec[1], "how": "recorded on the session night",
                "close_time": None, "meta": None}
    meta, _bars, series = daily_series(contract["symbol"], "futures", day - timedelta(days=7), day)
    price, stamp = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    start, end = night_window(day)
    if price is not None and stamp and start <= now_utc < end:
        traded = datetime.fromtimestamp(stamp, tz=timezone.utc).astimezone(NY)
        if traded.date() == day and traded <= datetime.combine(day, dtime(17, 1), NY):
            return {"close": float(price), "basis": "5pm", "observed_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "how": f"last trade of the session, at {traded:%H:%M} New York, read on the session night",
                    "close_time": f"{traded:%H:%M} New York", "meta": meta}
    if day not in series:
        raise ValueError(f"yahoo {contract['symbol']}: no 5pm price and no daily bar for {day}")
    settled = now_utc >= datetime.combine(day + timedelta(days=1), dtime(6, 0), NY).astimezone(timezone.utc)
    return {"close": series[day], "basis": "settlement" if settled else "unclear", "observed_at": None,
            "how": "the settlement, from Yahoo's daily bar; no 5pm price was recorded" if settled
            else "Yahoo's daily bar, read after trading reopened; 5pm price or settlement",
            "close_time": None, "meta": meta}


# ---------------------------------------------------------------------------
# Trading calendar
# ---------------------------------------------------------------------------

# Closures the exchange announces at short notice (for example a national day
# of mourning). Add the date here; the rules below cannot know it.
UNSCHEDULED_CLOSURES = set()


def nyse_holidays(year):
    """The NYSE's full-day holidays in `year`, from its published rules. Every
    row, currencies and futures included, is compared on these dates."""
    def nth(month, weekday, n):
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))

    def observed(day):  # Saturday moves to Friday, Sunday to Monday
        return day + timedelta(days={5: -1, 6: 1}.get(day.weekday(), 0))

    # Easter Sunday (Gregorian calendar, anonymous algorithm)
    a, b, c = year % 19, year // 100, year % 100
    d = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    e = (32 + 2 * (b % 4) + 2 * (c // 4) - d - c % 4) % 7
    f = d + e - 7 * ((a + 11 * d + 22 * e) // 451) + 114
    easter = date(year, f // 31, f % 31 + 1)

    memorial = date(year, 5, 31)
    memorial -= timedelta(days=memorial.weekday())
    days = {
        nth(1, 0, 3),                    # Martin Luther King Jr. Day
        nth(2, 0, 3),                    # Washington's Birthday
        easter - timedelta(days=2),      # Good Friday
        memorial,                        # Memorial Day
        observed(date(year, 6, 19)),     # Juneteenth
        observed(date(year, 7, 4)),      # Independence Day
        nth(9, 0, 1),                    # Labor Day
        nth(11, 3, 4),                   # Thanksgiving
        observed(date(year, 12, 25)),    # Christmas
    }
    if date(year, 1, 1).weekday() != 5:  # a Saturday New Year's Day is not observed
        days.add(observed(date(year, 1, 1)))
    return days


def is_session(day):
    return day.weekday() < 5 and day not in nyse_holidays(day.year) and day not in UNSCHEDULED_CLOSURES


def session_on_or_before(day):
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def previous_session(day):
    return session_on_or_before(day - timedelta(days=1))


def year_ago(day):
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 February
        return day.replace(year=day.year - 1, day=28)


# ---------------------------------------------------------------------------
# Futures contracts
# ---------------------------------------------------------------------------

MONTH_CODES = "FGHJKMNQUVXZ"  # January to December
MONTH_NAMES = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()

# Gold trades mainly in these months; the others are thin.
GOLD_MONTHS = (2, 4, 6, 8, 12)


def business_days_back(day, n, is_open=is_session):
    """The n-th business day before `day` (not counting `day`)."""
    while n:
        day -= timedelta(days=1)
        if is_open(day):
            n -= 1
    return day


def month_before(year, month, n=1):
    m = year * 12 + (month - 1) - n
    return m // 12, m % 12 + 1


def last_business_day(year, month, is_open=is_session):
    first_next = date(year + month // 12, month % 12 + 1, 1)
    return business_days_back(first_next, 1, is_open)


def london_open(day):
    """London business days, as far as month ends need them: the New York
    calendar, and England's August bank holiday (the month's last Monday)."""
    return is_session(day) and not (day.month == 8 and day.weekday() == 0 and day.day > 24)


def brent_last_day(year, month):
    """ICE Brent, and NYMEX's BZ with it (ICE product 219; NYMEX rule 698102.E):
    the last London business day of the second month before the contract month,
    or the one before that if it is the last business day before New Year's Day.
    So February 2027 ended on Wednesday 30 December 2026."""
    y, m = month_before(year, month, 2)
    day = last_business_day(y, m, london_open)
    return business_days_back(day, 1, london_open) if m == 12 else day


def wti_last_day(year, month):
    """NYMEX rule 200102.F: the third business day before the 25th of the month
    before the contract month; if the 25th is not a business day, counted back
    from the last business day before it."""
    y, m = month_before(year, month)
    return business_days_back(session_on_or_before(date(y, m, 25)), 3)


def gold_first_notice(year, month):
    """The last business day of the month before delivery. By then trading has
    moved to the next active month."""
    return last_business_day(*month_before(year, month))


def contract_for(root, exchange, session, skip=0):
    """The contract a row follows on `session`, and its Yahoo symbol.
    Brent: the front month, through its last trading day.
    WTI: the front month, until the day before its last trading day; on the
    last day trading is already in the next month.
    Gold: the active month, until the day before its first notice day.
    `skip`=1 gives the contract after that one."""
    year, month = session.year, session.month
    while True:
        if root == "BZ":
            end = brent_last_day(year, month)
            good = session <= end
        elif root == "CL":
            end = wti_last_day(year, month)
            good = session < end
        elif root == "GC":
            end = gold_first_notice(year, month)
            good = month in GOLD_MONTHS and session < end
        else:
            raise ValueError(f"no contract rule for {root}")
        if good:
            if not skip:
                break
            skip -= 1
        year, month = month_before(year, month, -1)
    return {
        "symbol": f"{root}{MONTH_CODES[month - 1]}{year % 100:02d}.{exchange}",
        "month": f"{MONTH_NAMES[month - 1]} {year % 100:02d}",
        ("first_notice_day" if root == "GC" else "last_trading_day"): end.isoformat(),
    }


# ---------------------------------------------------------------------------
# Session being reported
# ---------------------------------------------------------------------------

def reported_session(now_utc, override=None):
    """The last US equity session that has closed, by the exchange calendar."""
    if override:
        return date.fromisoformat(override)
    now_ny = now_utc.astimezone(NY)
    cutoff = datetime.combine(now_ny.date(), SESSION_END["index"], NY) + timedelta(minutes=SETTLE_MINUTES)
    return session_on_or_before(now_ny.date() if now_ny >= cutoff else now_ny.date() - timedelta(days=1))


def session_complete(kind, session, now_utc):
    end = datetime.combine(session, SESSION_END[kind], NY) + timedelta(minutes=SETTLE_MINUTES)
    return now_utc >= end.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Second source (FX only): Twelve Data's hourly bar at 5pm New York
# ---------------------------------------------------------------------------

_TD_CACHE = {}


def _twelvedata_get(params):
    """One Twelve Data request, retried once after a minute if the free
    plan's 8-requests-a-minute limit is hit."""
    url = "https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(params)
    for attempt in range(2):
        data = json.loads(_http_get(url))
        if isinstance(data, dict) and str(data.get("code")) == "429" and attempt == 0:
            time.sleep(61)
            continue
        return data
    return data


def twelvedata_fx_5pm(symbol, day):
    key = ("fx", symbol, day)
    if key not in _TD_CACHE:
        _TD_CACHE[key] = _twelvedata_fx_5pm(symbol, day)
    return _TD_CACHE[key]


def twelvedata_daily_close(symbol, day):
    """(close, datetime) of Twelve Data's daily bar for `day`."""
    if not TWELVE_DATA_API_KEY:
        raise ValueError("twelvedata: TWELVE_DATA_API_KEY is not set")
    data = _twelvedata_get({
        "symbol": symbol,
        "interval": "1day",
        "timezone": "America/New_York",
        "start_date": day.isoformat(),
        "end_date": (day + timedelta(days=1)).isoformat(),
        "apikey": TWELVE_DATA_API_KEY,
    })
    values = data.get("values") if isinstance(data, dict) else None
    bars = [v for v in (values or []) if str(v.get("datetime", ""))[:10] == day.isoformat()]
    if not bars:
        code = data.get("code") if isinstance(data, dict) else "?"
        message = data.get("message") if isinstance(data, dict) else str(data)[:150]
        raise ValueError(f"twelvedata {symbol}: no daily bar for {day} (code={code}, message={message})")
    return float(bars[0]["close"]), bars[0].get("datetime")


# ICE's published formula for the US Dollar Index. Exponents are each
# currency's weight, negative where the dollar is the quote currency.
DXY_CONSTANT = 50.14348112
DXY_WEIGHTS = [
    ("EUR/USD", -0.576),
    ("USD/JPY", 0.136),
    ("GBP/USD", -0.119),
    ("USD/CAD", 0.091),
    ("USD/SEK", 0.042),
    ("USD/CHF", 0.036),
]


def dxy_from_twelvedata(day):
    """(value, {pair: rate}) for DXY computed from Twelve Data's 5pm rates."""
    value, rates = DXY_CONSTANT, {}
    for pair, weight in DXY_WEIGHTS:
        rate, _dt = twelvedata_fx_5pm(pair, day)
        rates[pair] = rate
        value *= rate ** weight
    return value, rates


def _twelvedata_fx_5pm(symbol, day):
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
    data = _twelvedata_get(params)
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
    # The two comparison dates come from the calendar, the same for every row.
    prev_day = previous_session(session)
    ya_day = session_on_or_before(year_ago(session))
    contract = None
    same_basis = True
    if row.get("root"):
        contract = contract_for(row["root"], row["exchange"], session)
        front, sym = sym, contract["symbol"]
        out["contract"] = contract
        out["source_a"]["symbol"] = sym
        out["source_a"]["year_ago_symbol"] = front
    try:
        if kind == "etf":
            meta, close_s, adj_s = etf_daily(sym, ya_day - timedelta(days=7), session)
            out["source_a"]["instrument"] = {
                k: meta.get(k) for k in ("shortName", "longName", "exchangeName", "instrumentType", "currency")
                if meta.get(k) is not None
            }
            if session not in close_s:
                raise ValueError(f"yahoo {sym}: no daily bar for {session}")
            close = close_s[session]
            # Change and Y/Y come from the adjusted series; the closes are
            # recorded for reference.
            prev_close = close_s.get(prev_day)
            ya_close = close_s.get(ya_day)
            out["source_a"]["close_time"] = "16:00 New York"
            out["adjusted"] = {
                "session": adj_s.get(session),
                "prev": adj_s.get(prev_day),
                "year_ago": adj_s.get(ya_day),
            }
            log.append(f"  {sym} close {session}: {close} (adj {adj_s.get(session)}); prev {prev_day}: "
                       f"{prev_close} (adj {out['adjusted']['prev']}); year-ago {ya_day}: {ya_close} "
                       f"(adj {out['adjusted']['year_ago']})")
        elif kind in ("index", "futures"):
            first = prev_day if contract else ya_day
            meta, bars, series = daily_series(sym, kind, first - timedelta(days=7), session)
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
            prev_close = series.get(prev_day)
            if contract:
                ya_close = None
                try:
                    ya_close = daily_series(front, kind, ya_day - timedelta(days=7), ya_day)[2].get(ya_day)
                except ValueError as exc:
                    log.append(f"  {front} year-ago session: {exc}")
                log.append(f"  {sym} {session}: {close}; prev {prev_day}: {prev_close}; year-ago {ya_day} ({front}): {ya_close}")
            else:
                ya_close = series.get(ya_day)
            out["source_a"]["close_time"] = (
                "16:00 New York" if kind == "index" else "futures trading day ending 17:00 New York"
            )
        elif kind == "futures_5pm":
            now_p = futures_5pm_price(contract, row["key"], session, now_utc)
            close = now_p["close"]
            meta = now_p["meta"] or daily_series(sym, "futures", session - timedelta(days=7), session)[0]
            out["source_a"]["observed_at"] = now_p["observed_at"]
            out["source_a"]["how"] = now_p["how"]
            out["source_a"]["instrument"] = {
                k: meta.get(k) for k in ("shortName", "longName", "exchangeName", "instrumentType", "currency")
                if meta.get(k) is not None
            }
            if now_p["close_time"]:
                out["source_a"]["close_time"] = now_p["close_time"]
            prev_close = ya_close = None
            try:
                prev_p = futures_5pm_price(contract, row["key"], prev_day, now_utc)
                prev_close = prev_p["close"]
                out["source_a"]["prev_how"] = prev_p["how"]
                # Change compares a 5pm price with a 5pm price, or a
                # settlement with a settlement, never one with the other.
                same_basis = now_p["basis"] == prev_p["basis"] != "unclear"
            except ValueError as exc:
                log.append(f"  {sym} previous session: {exc}")
            try:
                ya_close = daily_series(front, "futures", ya_day - timedelta(days=7), ya_day)[2].get(ya_day)
                out["source_a"]["year_ago_how"] = "the settlement, from Yahoo's daily bar"
            except ValueError as exc:
                log.append(f"  {front} year-ago session: {exc}")
            # Kept so that the first day on the next contract has a previous
            # 5pm price from that same contract.
            nxt = contract_for(row["root"], row["exchange"], session, skip=1)
            try:
                nxt_p = futures_5pm_price(nxt, row["key"], session, now_utc)
                if nxt_p["basis"] == "5pm":
                    out["next_contract"] = {**nxt, "close": round(nxt_p["close"], dp), "observed_at": nxt_p["observed_at"]}
            except ValueError as exc:
                log.append(f"  {nxt['symbol']} next contract: {exc}")
            log.append(f"  {sym} {session}: {close} ({now_p['how']}); prev {prev_day}: {prev_close} "
                       f"({out['source_a'].get('prev_how')}); year-ago {ya_day} ({front}): {ya_close}; "
                       f"last trade {meta.get('regularMarketPrice')} at {meta.get('regularMarketTime')}")
        else:
            to_5pm = bool(row.get("twelvedata"))
            close, bar_ny = fx_close_at_5pm(sym, session, to_5pm=to_5pm)
            out["source_a"]["close_time"] = f"{(bar_ny + timedelta(hours=1)):%H:%M} New York"
            prev_close = ya_close = None
            try:
                prev_close, _ = fx_close_at_5pm(sym, prev_day, to_5pm=to_5pm)
            except ValueError as exc:
                log.append(f"  {sym} previous session: {exc}")
            try:
                ya_close, _ = fx_close_at_5pm(sym, ya_day, to_5pm=to_5pm)
            except ValueError as exc:
                log.append(f"  {sym} year-ago session: {exc}")
            log.append(f"  {sym} 5pm NY {session}: {close}; prev {prev_day}: {prev_close}; year-ago {ya_day}: {ya_close}")

        # Yahoo can lack the previous session's close for a few hours. Use the
        # one this feed recorded for that date. Not for oil: its recorded
        # figure can be the last trade rather than the settlement. Gold looks up
        # its own recorded 5pm price above.
        if prev_close is None and not contract:
            rec = recorded_row(row["key"], prev_day)
            if rec:
                prev_close = rec["close"]
                out["source_a"]["prev_how"] = "recorded by this feed; Yahoo had no close for that date"
                if kind == "etf":
                    # Adjusted by the same factor as the days either side. If
                    # those differ, a distribution fell in between: leave it.
                    before = max((d for d in close_s if d < prev_day), default=None)
                    f0 = adj_s[before] / close_s[before] if before else None
                    f1 = adj_s[session] / close_s[session]
                    if f0 is not None and abs(f0 - f1) < 1e-4:
                        out["adjusted"]["prev"] = prev_close * f1

        out["source_a"]["value"] = round(close, dp)
        out["source_a"]["as_of"] = session.isoformat()
        out["close"] = round(close, dp)
        out["prev_session_date"] = prev_day.isoformat()
        out["prev_close"] = round(prev_close, dp) if prev_close is not None else None
        out["change_pct"] = pct(close, prev_close) if same_basis else None
        out["year_ago_date"] = ya_day.isoformat()
        out["year_ago_close"] = round(ya_close, dp) if ya_close is not None else None
        out["yoy_pct"] = pct(close, ya_close)
        if kind == "etf":
            adj = out["adjusted"]
            out["change_pct"] = pct(adj["session"], adj["prev"])
            out["yoy_pct"] = pct(adj["session"], adj["year_ago"])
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

    if row.get("dxy_formula") and out.get("close") is not None:
        try:
            b_value, rates = dxy_from_twelvedata(session)
            out["source_b"] = {
                "name": "Computed from Twelve Data's 5pm New York rates with ICE's DXY formula",
                "value": round(b_value, 3),
                "rates": rates,
                "as_of": session.isoformat(),
            }
        except Exception as exc:  # noqa: BLE001
            out["source_b"] = {"name": "Computed DXY (Twelve Data)", "error": str(exc)}

    if row.get("twelvedata_daily") and out.get("close") is not None:
        try:
            b_value, b_dt = twelvedata_daily_close(row["twelvedata_daily"], session)
            out["source_b"] = {
                "name": "Twelve Data (daily bar, 4pm New York close)",
                "symbol": row["twelvedata_daily"],
                "value": round(b_value, dp),
                "as_of": b_dt,
            }
        except Exception as exc:  # noqa: BLE001
            out["source_b"] = {"name": "Twelve Data", "symbol": row["twelvedata_daily"], "error": str(exc)}

    a = out.get("close")
    b = out["source_b"].get("value")
    if a is None:
        out["match"] = None
        out["status"] = f"FAILED — no figure for {session} ({out['source_a'].get('error')})"
    elif not out["session_complete"]:
        out["match"] = None
        out["status"] = f"NOT COMPLETE — the {session} session has not finished; do not print this as a close"
    elif b is not None:
        # FX has no single official close: dealers' 5pm rates differ by a
        # pip or two. Agreement within `tolerance` (5 pips) confirms the
        # figure; the printed level is Yahoo's 5pm New York rate.
        tol = row.get("tolerance", 0)
        out["tolerance"] = tol
        out["match"] = abs(a - b) <= tol + 1e-9
        if kind == "etf":
            out["status"] = (
                f"CONFIRMED — Twelve Data's 4pm close {b} matches Yahoo's to the cent; print {a}"
                if out["match"]
                else f"DISAGREEMENT — Yahoo {a} vs Twelve Data {b} for the {session} close; find a third dated close"
            )
        elif row.get("dxy_formula"):
            out["status"] = (
                f"CONFIRMED — the index computed from Twelve Data's 5pm rates, {b}, is within {tol} of Yahoo's; print {a} (5pm New York)"
                if out["match"]
                else f"DISAGREEMENT — Yahoo {a} vs computed {b}, more than {tol} apart; find a dated published close"
            )
        else:
            out["status"] = (
                f"CONFIRMED — Twelve Data's 5pm rate {b} is within {tol} of Yahoo's; print {a} (5pm New York)"
                if out["match"]
                else f"DISAGREEMENT — Yahoo {a} vs Twelve Data {b} at the same 5pm New York cut-off, more than {tol} apart"
            )
    elif kind == "futures" and now_utc < (
        datetime.combine(session + timedelta(days=1), dtime(6, 0), NY).astimezone(timezone.utc)
    ):
        # Added 9 December 2026. On the session night Yahoo's futures bar can
        # hold the last trade, not the exchange settlement: at 5:49pm on
        # 8 December it showed February gold at 3,783.60 (-0.03%) while the
        # settlement was 3,797.10 (+0.3%, Reuters). The bar had become the
        # settlement by the 2:58am run. CME's own settlement data refuses
        # GitHub's runners (HTTP 403, tested 9 December), so the build takes
        # the settlement from a published report instead.
        out["match"] = None
        out["status"] = (
            "LAST TRADE, NOT SETTLEMENT — on the session night this bar can be the last trade; "
            "print the exchange settlement from a published report (Reuters, DTN, Dow Jones or CME)"
        )
    else:
        out["match"] = None
        out["status"] = (
            (
                "5PM NEW YORK PRICE — print this; add the 1:30pm settlement from a published report as the second figure where found"
                if out["source_a"].get("observed_at")
                else "5PM PRICE NOT RECORDED ON THE SESSION NIGHT — close is " + str(out["source_a"].get("how")) + "; do not print this as the 5pm price"
            )
            if kind == "futures_5pm"
            else "SINGLE-SOURCE (Yahoo) — add a dated published close as the second figure"
        )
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
        built = build_row(row, session, now_utc, log)
        if built["close"] is None:
            # A later run must not wipe a close already recorded for this session.
            kept = recorded_row(row["key"], session, (built.get("contract") or {}).get("month"))
            if kept:
                log.append(f"  {row['yahoo']}: kept the close recorded earlier ({built['source_a'].get('error')})")
                built = kept
        rows.append(built)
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
