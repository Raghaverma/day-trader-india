"""Market data for the paper autopilot's measurements: the regime tags on every signal and the daily bar
archive. Yahoo's public chart endpoint, standard library only, polite (one request at a time).

Nothing here decides a trade. The tags are recorded on each signal so the report can split the results by
them ("did ORB do better when the Nifty was above its 50-day average?"); the archive keeps the bars Yahoo
drops after 30 days (1-minute) and 60 days (5-minute), so the setups can be tested over years later.
"""

import csv
import datetime
import gzip
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import autopilot_common as ac

nc = ac.nc
HOSTS = ("query2", "query1")
NIFTY, VIX = "^NSEI", "^INDIAVIX"


class MarketError(Exception):
    pass


def chart_url(sym, interval, rng=None, period=None, host="query2"):
    """rng like "5d", or period=(start_epoch, end_epoch) for a window (Yahoo serves 1-minute bars 7 days at a
    time, from the last 30 days)."""
    q = {"interval": interval}
    if period:
        q["period1"], q["period2"] = str(int(period[0])), str(int(period[1]))
    else:
        q["range"] = rng or "1d"
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?%s" % (
        host, urllib.parse.quote(nc.yahoo_symbol(sym), safe=""), urllib.parse.urlencode(q))


def fetch_chart(sym, interval="5m", rng=None, period=None, timeout=20):
    """A Yahoo v8 chart doc (from Kite when logged in, see nse_common.kite_answer). Tries the other
    Yahoo host once; raises MarketError with the reason."""
    served = nc.kite_answer(chart_url(sym, interval, rng, period))
    if served is not None:
        return json.loads(served)
    last = None
    for host in HOSTS:
        req = urllib.request.Request(chart_url(sym, interval, rng, period, host),
                                     headers={"User-Agent": nc.UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                doc = json.loads(r.read().decode("utf-8"))
            if (doc.get("chart") or {}).get("result"):
                return doc
            last = ((doc.get("chart") or {}).get("error") or {}).get("description") or "no result"
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = getattr(e, "reason", None) or e
    raise MarketError("Yahoo chart %s %s: %s" % (sym, interval, last))


def rows(doc):
    """[(epoch, open, high, low, close, volume)] from a chart doc, bars without a close dropped."""
    try:
        r = doc["chart"]["result"][0]
        ts = r.get("timestamp") or []
        q = r["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for i, t in enumerate(ts):
        def at(k):
            v = (q.get(k) or [None] * len(ts))
            return v[i] if i < len(v) else None
        c = at("close")
        if c is None:
            continue
        out.append((int(t), at("open"), at("high"), at("low"), float(c), at("volume") or 0))
    return out


# ---------------------------------------------------------------- the regime tags

def daily_closes(fetch, sym, before_day):
    """Daily closes of `sym` for sessions before `before_day` (a date): today's half-formed bar never counts."""
    doc = fetch(sym, "1d", "1y")
    out = []
    for t, _o, _h, _l, c, _v in rows(doc or {}):
        if nc.ist_from_epoch(t).date() < before_day:
            out.append(c)
    return out


def regime(fetch, day):
    """{"nifty_trend": "up"|"down", "nifty_vs_50d_pct", "vix", "vix_pctile", "vix_band": "low"|"mid"|"high"}
    from the sessions before `day`. A part that cannot be fetched is left out and named in "errors"."""
    out, errors = {}, []
    try:
        closes = daily_closes(fetch, NIFTY, day)
        if len(closes) >= 50:
            sma = sum(closes[-50:]) / 50.0
            out["nifty_close"] = round(closes[-1], 2)
            out["nifty_vs_50d_pct"] = round(100 * (closes[-1] / sma - 1), 2)
            out["nifty_trend"] = "up" if closes[-1] > sma else "down"
        else:
            errors.append("Nifty 50: %d daily closes, need 50" % len(closes))
    except Exception as e:                           # a tag is never worth stopping the day for
        errors.append("Nifty 50: %s" % e)
    try:
        vix = daily_closes(fetch, VIX, day)
        if len(vix) >= 60:
            last = vix[-1]
            pct = sum(1 for v in vix if v <= last) / float(len(vix))
            out["vix"] = round(last, 2)
            out["vix_pctile"] = round(pct, 3)
            out["vix_band"] = "high" if pct >= 0.7 else ("low" if pct <= 0.3 else "mid")
        else:
            errors.append("India VIX: %d daily closes, need 60" % len(vix))
    except Exception as e:
        errors.append("India VIX: %s" % e)
    if errors:
        out["errors"] = errors
    return out


def index_move(fetch, day, upto_hhmm):
    """The Nifty 50 from the day's first 5-minute bar's open to the close of the bar that closed at
    `upto_hhmm` (IST "HH:MM", the scan's bar close), as {"pct", "tag": "up"|"down"}; None without data."""
    doc = fetch(NIFTY, "5m", "1d")
    bars = [(nc.ist_from_epoch(t), o, c) for t, o, _h, _l, c, _v in rows(doc or {})]
    bars = [b for b in bars if b[0].date() == day]
    if not bars or bars[0][1] is None:
        return None
    end = datetime.datetime.combine(day, nc.parse_hhmm(upto_hhmm))
    done = [b for b in bars if b[0] + datetime.timedelta(minutes=5) <= end]
    if not done:
        return None
    pct = done[-1][2] / float(bars[0][1]) - 1
    return {"pct": round(100 * pct, 3), "tag": "up" if pct > 0 else "down"}


# ---------------------------------------------------------------- NSE's own close for the day

def nse_index_close(home, day, name="Nifty 50"):
    """NSE's own end-of-day figure for an index on `day` (ISO date), from the file the recorder (record.py) saves
    each evening into archive/nse-index: {"close", "prev_close", "pct", "source": "nse"}, pct a fraction as in
    report.nifty_move: NSE's own published Change(%), so a page shows exactly NSE's figure (worked out from the
    close only when that column is blank). None when the file is not there (yet), or has no usable row for it."""
    path = os.path.join(home, "archive", "nse-index", "%s.csv.gz" % day)
    if not os.path.isfile(path):
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            for row in csv.DictReader(fh):
                if (row.get("Index Name") or "").strip().lower() != name.lower():
                    continue
                close = float(row["Closing Index Value"])
                prev = close - float(row["Points Change"])
                if close <= 0 or prev <= 0:
                    return None
                try:
                    pct = round(float(row["Change(%)"]) / 100, 6)
                except (KeyError, TypeError, ValueError):
                    pct = round(close / prev - 1, 6)
                return {"close": round(close, 2), "prev_close": round(prev, 2), "pct": pct, "source": "nse"}
    except (OSError, EOFError, ValueError, TypeError, KeyError):
        return None
    return None


def prev_session(home, day, cfg=None):
    """The NSE session before `day` (a date), by the holiday calendar, as record.py finds sessions."""
    hol, _years = nc.load_holidays(cfg, os.path.join(home, "state"))
    d = day - datetime.timedelta(days=1)
    for _ in range(30):
        if nc.trading_day(d, hol, cfg)[0]:
            return d
        d -= datetime.timedelta(days=1)
    return None


# ---------------------------------------------------------------- the bar archive

def archive_path(home, interval, day, sym):
    return os.path.join(home, "archive", interval, day, nc.nse_symbol(sym).replace("^", "_") + ".json.gz")


def split_by_day(sym, interval, doc):
    """{date: [(epoch, o, h, l, c, v)]} for the bars of a chart doc, by IST session date."""
    days = {}
    for r in rows(doc):
        days.setdefault(nc.ist_from_epoch(r[0]).date().isoformat(), []).append(r)
    return days


# Where a day's bars came from, best first. Kite is the exchange's data through the broker; Yahoo is an unofficial
# feed (its stock bars stop at 15:15, its 09:15 bar has no volume). A better source replaces a worse one, never the
# other way round, and the copy it replaces is kept in archive/superseded/, so nothing fetched is ever lost.
SOURCE_RANK = {"kite": 2, "yahoo": 1}


def doc_source(doc):
    """"kite" for a chart doc nse_common.kite_answer served, else "yahoo"."""
    try:
        meta = doc["chart"]["result"][0].get("meta") or {}
    except (KeyError, IndexError, TypeError, AttributeError):
        return "yahoo"
    return str(meta.get("dataSource") or "yahoo").lower()


def superseded_path(home, interval, day, sym, source):
    return os.path.join(home, "archive", "superseded", interval, day,
                        "%s.%s.json.gz" % (nc.nse_symbol(sym).replace("^", "_"), source))


def clean_bars(bars):
    """Sorted by time, one bar a timestamp (the last copy wins: a feed's later copy of a bar is the finished one)."""
    by_t = {}
    for b in bars:
        by_t[int(b[0])] = list(b)
    return [by_t[t] for t in sorted(by_t)]


def _write_doc(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(doc, fh, separators=(",", ":"))
    os.replace(tmp, path)


def write_day(home, sym, interval, day, bars, fetched_at, source="yahoo"):
    """File one symbol's bars for one day, keeping the better copy and never losing one:
    - same source: (re)written only when this fetch has more bars than the file (as always);
    - a better source (Kite over Yahoo): replaces the file; the old copy moves to archive/superseded/;
    - a worse source never replaces a better one.
    Returns "written", "replaced" or False (the file was kept)."""
    source = (source or "yahoo").lower()
    bars = clean_bars(bars)
    path = archive_path(home, interval, day, sym)
    old = read_day(path)
    verdict = "written"
    if old is not None:
        old_source = str(old.get("source") or "yahoo").lower()
        new_rank, old_rank = SOURCE_RANK.get(source, 0), SOURCE_RANK.get(old_source, 0)
        if new_rank < old_rank:
            return False
        if new_rank == old_rank and len(old.get("bars") or []) >= len(bars):
            return False
        if new_rank > old_rank:
            keep = superseded_path(home, interval, day, sym, old_source)
            os.makedirs(os.path.dirname(keep), exist_ok=True)
            os.replace(path, keep)
            verdict = "replaced"
    _write_doc(path, {"symbol": nc.nse_symbol(sym), "interval": interval, "date": day, "source": source,
                      "fetched_at": fetched_at, "columns": ["epoch", "open", "high", "low", "close", "volume"],
                      "bars": bars})
    return verdict


def or_volume(rows):
    """Volume of the opening range's 5-minute bars from 09:20 to 09:30, from archive rows. 09:15 is left out on
    purpose: Yahoo's 09:15 bar has no volume on almost every day and Kite's has the full five minutes, so only
    09:20-09:30 measures the same thing every day, from either source, and a ratio of two of them is fair."""
    return sum((r[5] or 0) for r in rows if "09:20" <= nc.ist_from_epoch(r[0]).strftime("%H:%M") < "09:30"
               and None not in r[1:5])


def opening_rvol(home, fetch, sym, day, history=20, min_days=5):
    """Today's opening-range volume over its median for the `history` archived days before `day` (None with fewer
    than `min_days` of them, or no volume today). research.py found the signals with 1.5x or more the best."""
    import statistics
    root = os.path.join(home, "archive", "5m")
    past = []
    for d in sorted(x for x in (os.listdir(root) if os.path.isdir(root) else []) if x < day)[::-1]:
        doc = read_day(archive_path(home, "5m", d, sym))
        v = or_volume((doc or {}).get("bars") or [])
        if v:
            past.append(v)
        if len(past) >= history:
            break
    if len(past) < min_days:
        return None
    today = [r for r in rows(fetch(sym, "5m", "1d")) if nc.ist_from_epoch(r[0]).date().isoformat() == day]
    v = or_volume(today)
    return round(v / statistics.median(past), 2) if v else None


def or_width_tag(high, low):
    """How wide the opening range was, as % of its low (the dataset's or_range_pct): a lead of the 26 Dec 2026 study,
    measured on every signal and never used to choose one. None without both prices."""
    try:
        high, low = float(high), float(low)
    except (TypeError, ValueError):
        return None
    if low <= 0 or high < low:
        return None
    return "1.5% or wider" if round(100 * (high / low - 1), 6) >= 1.5 else "under 1.5%"


def rvol_band(x):
    if x is None:
        return None
    return "1.5x or more" if x >= 1.5 else ("0.8x to 1.5x" if x >= 0.8 else "under 0.8x")


def read_day(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, EOFError):
        return None


def archive(home, symbols, fetch, plan, pause=0.4, sleep=time.sleep, now=None):
    """Fetch each symbol for each (interval, rng-or-period) in `plan` and file the bars by day. Returns
    {"symbols", "requests", "failed": {sym: why}, "written": n day-files, "days": [dates]}."""
    stamp = nc.utc_iso(now)
    out = {"symbols": len(symbols), "requests": 0, "failed": {}, "written": 0, "replaced": 0, "days": set(),
           "sources": {}}
    for sym in symbols:
        for interval, rng, period in plan:
            if out["requests"]:
                sleep(pause)
            out["requests"] += 1
            try:
                doc = fetch(sym, interval, rng, period)
            except Exception as e:
                out["failed"][sym] = ac.tail(str(e), 160)
                continue
            source = doc_source(doc)
            out["sources"][source] = out["sources"].get(source, 0) + 1
            for day, bars in split_by_day(sym, interval, doc).items():
                got = write_day(home, sym, interval, day, bars, stamp, source)
                if got:
                    out["written"] += 1
                if got == "replaced":
                    out["replaced"] += 1
                out["days"].add(day)
    out["days"] = sorted(out["days"])
    return out


def daily_plan():
    """What the end of day fetches: the last 5 sessions, so a day missed (the Mac was off) is filled later."""
    return [("1m", "5d", None), ("5m", "5d", None)]


def backfill_plan(now=None):
    """Everything Yahoo still has: 60 days of 5-minute bars, and 1-minute bars over the last 28 days in four
    windows just under 7 days each (Yahoo's limit for one 1-minute request)."""
    end = int((now or nc.utc_now()).replace(tzinfo=datetime.timezone.utc).timestamp())
    week = 7 * 86400 - 60
    plan = [("5m", "60d", None)]
    for k in range(3, -1, -1):
        plan.append(("1m", None, (end - (k + 1) * week, end - k * week)))
    return plan
