#!/usr/bin/env python3
"""Backfill and check the bar archive: more history for the dataset, with every file's source kept.

The archive (<trader folder>/archive/1m and archive/5m, one gzip JSON per symbol per day) is what every replay, the
dataset and the opening-volume filter read. Yahoo serves only 30 days of 1-minute and 60 days of 5-minute bars, so
on Yahoo alone the archive grows one day at a time. Kite Connect serves years of both.

    python3 autopilot/backfill.py plan   [--sessions 115] [--source kite]   what is missing; nothing is fetched
    python3 autopilot/backfill.py bars   [--sessions 115] [--source kite|yahoo] [--intervals 1m,5m] [--symbols A,B]
    python3 autopilot/backfill.py daily  [--sessions 140]   NSE's own end-of-day files: the reference to check against
    python3 autopilot/backfill.py verify [--from DATE] [--to DATE] [--json]   checks every file; archive/verify.json

The rules it keeps:
- No silent substitution. `bars --source kite` writes only what Kite itself answered: with no Kite login, or any
  Kite error, nothing is written for that symbol and the run says why. Yahoo is used only when asked for.
- Every file says its source. A better source replaces a worse one (Kite over Yahoo) and the replaced copy is kept
  in archive/superseded/ (market.write_day); a worse source never replaces a better one.
- Nothing bad goes in: a day whose bars fail the hard checks (prices out of order, a bar on another day or off the
  bar grid) is not written, and the run lists it.
- Incremental and safe to repeat: only missing days, Yahoo-only days (with --source kite) and short files are
  fetched; each file is written whole or not at all; a failed symbol is fetched again by the next run.
- Never during the session: `bars` holds the autopilot's lock and refuses from 08:30 to 15:45 IST on a trading day.
- Every run is recorded in archive/runs/<UTC time>-<command>.json: what it asked for, what it got, what failed.

Survivorship: the symbols are the ones the archive already keeps (today's universe, the Nifty and India VIX), so a
stock that left the Nifty 50 inside the window is missing from the backfill; each run file says
"universe_basis": "current" so a study can say so.
"""

import argparse
import datetime
import gzip
import hashlib
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autopilot_common as ac  # noqa: E402
import market  # noqa: E402

nc = ac.nc
INTERVALS = ("1m", "5m")
STEP = {"1m": 1, "5m": 5}
SLOTS = {"1m": 375, "5m": 75}            # 09:15-15:29 and 09:15-15:25
OPEN, CLOSE = "09:15", "15:30"
TAIL = "15:15"                           # Yahoo's stock bars end here; trading is flat by 15:10
QUIET = ("08:30", "15:45")               # `bars` refuses inside this window on a trading day
YAHOO_REACH = {"1m": 29, "5m": 59}       # calendar days back Yahoo still serves
YAHOO_CHUNK = {"1m": 6, "5m": 59}        # calendar days in one Yahoo request
NSE_FILES = {
    # what, url (DDMMYYYY), folder under archive/
    "equities": ("https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_%s.csv", "nse-daily"),
    "indices": ("https://nsearchives.nseindia.com/content/indices/ind_close_all_%s.csv", "nse-index"),
}
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36")
TOL = 0.051                               # price tolerance: one 5-paise tick and float noise


# ---------------------------------------------------------------- the calendar and the universe

def sessions(now_utc, n, cfg=None):
    """The last `n` NSE sessions with a finished day, oldest first (today counts after 15:45 IST)."""
    hol, _years = nc.load_holidays(cfg)
    ist = nc.to_ist(now_utc)
    d = ist.date() if ist.strftime("%H:%M") >= QUIET[1] else ist.date() - datetime.timedelta(days=1)
    out = []
    while len(out) < n and d.year >= 2000:
        if nc.trading_day(d, hol, cfg)[0]:
            out.append(d.isoformat())
        d -= datetime.timedelta(days=1)
    return out[::-1]


def in_quiet_window(now_utc, cfg=None):
    hol, _years = nc.load_holidays(cfg)
    ist = nc.to_ist(now_utc)
    return nc.trading_day(ist.date(), hol, cfg)[0] and QUIET[0] <= ist.strftime("%H:%M") < QUIET[1]


def archive_symbols(home):
    """The symbols the archive keeps (its latest 5-minute day), as Yahoo-style names: ^NSEI, not _NSEI."""
    root = os.path.join(home, "archive", "5m")
    days = sorted(d for d in (os.listdir(root) if os.path.isdir(root) else []) if len(d) == 10)
    if not days:
        return []
    out = []
    for f in sorted(os.listdir(os.path.join(root, days[-1]))):
        if f.endswith(".json.gz"):
            name = f[:-len(".json.gz")]
            out.append("^" + name[1:] if name.startswith("_") else name)
    return out


def session_epochs(day):
    """(09:15, 15:30) IST of a session as Unix seconds."""
    d = datetime.date.fromisoformat(day)
    a = datetime.datetime.combine(d, datetime.time(9, 15))
    b = datetime.datetime.combine(d, datetime.time(15, 30))
    epoch = datetime.datetime(1970, 1, 1)
    return int((nc.to_utc(a) - epoch).total_seconds()), int((nc.to_utc(b) - epoch).total_seconds())


# ---------------------------------------------------------------- checks on one day's bars

def check_bars(bars, interval, day, index=False):
    """{"hard": {check: n}, "missing": [HH:MM], "zero_volume": n, "bars": n} for one symbol-day.
    Hard: a bar off the day, out of the session, off the bar grid, duplicated or out of order, prices that cannot
    be (low above open or close, high below them, a price <= 0), a negative or missing volume. An index may have
    one more bar at 15:30 (Yahoo files the closing value there): that is not out of the session."""
    hard = {}

    def bad(k):
        hard[k] = hard.get(k, 0) + 1

    seen, last = set(), None
    step = STEP[interval] * 60
    zero = 0
    for b in bars or []:
        try:
            t, o, h, l, c = int(b[0]), b[1], b[2], b[3], b[4]
            v = b[5] if len(b) > 5 else None
        except (TypeError, ValueError, IndexError):
            bad("unreadable_bar")
            continue
        ist = nc.ist_from_epoch(t)
        if ist.date().isoformat() != day:
            bad("off_day")
        hhmm = ist.strftime("%H:%M")
        if not (OPEN <= hhmm < CLOSE) and not (index and hhmm == CLOSE):
            bad("off_session")
        if t % step:
            bad("off_grid")
        if t in seen:
            bad("duplicate_time")
        if last is not None and t < last:
            bad("unsorted")
        seen.add(t)
        last = t
        if None in (o, h, l, c) or min(o, h, l, c) <= 0:
            bad("bad_price")
        elif l > min(o, c) + TOL or h < max(o, c) - TOL or l > h + TOL:
            bad("bad_ohlc")
        if v is None or v < 0:
            bad("bad_volume")
        elif v == 0 and hhmm != OPEN:
            zero += 1
    have = {nc.ist_from_epoch(int(b[0])).strftime("%H:%M") for b in bars or [] if b and b[0] is not None}
    start = datetime.datetime(2000, 1, 1, 9, 15)
    missing = [(start + datetime.timedelta(minutes=STEP[interval] * i)).strftime("%H:%M")
               for i in range(SLOTS[interval])]
    missing = [m for m in missing if m not in have]
    return {"hard": hard, "missing": missing, "zero_volume": zero, "bars": len(bars or [])}


def needs(doc, interval, source):
    """Why this symbol-day should be fetched from `source`, or None."""
    if doc is None:
        return "missing"
    have = str(doc.get("source") or "yahoo").lower()
    if market.SOURCE_RANK.get(source, 0) > market.SOURCE_RANK.get(have, 0):
        return "upgrade from %s" % have
    if have == source and source == "kite" and len(doc.get("bars") or []) < 0.9 * SLOTS[interval]:
        return "short (%d bars)" % len(doc.get("bars") or [])
    return None


# ---------------------------------------------------------------- planning and fetching bars

def plan(home, days, intervals, symbols, source, now_utc):
    """[(interval, symbol, [days], {day: why})] still to fetch, and {day: why} Yahoo can no longer serve."""
    todo, unreachable = [], {}
    today = nc.to_ist(now_utc).date()
    for iv in intervals:
        for sym in symbols:
            want, why = [], {}
            for d in days:
                w = needs(market.read_day(market.archive_path(home, iv, d, sym)), iv, source)
                if not w:
                    continue
                if source == "yahoo" and (today - datetime.date.fromisoformat(d)).days > YAHOO_REACH[iv]:
                    unreachable[d] = "Yahoo keeps %s bars for %d days only" % (iv, YAHOO_REACH[iv] + 1)
                    continue
                want.append(d)
                why[d] = w
            if want:
                todo.append((iv, sym, want, why))
    return todo, unreachable


def windows(days, interval, source):
    """[(first day, last day)] spans to request, each one request's worth for Yahoo (Kite splits by itself)."""
    if source == "kite":
        return [(days[0], days[-1])]
    out, start = [], None
    for d in days:
        if start is None:
            start = d
        elif (datetime.date.fromisoformat(d) - datetime.date.fromisoformat(start)).days >= YAHOO_CHUNK[interval]:
            out.append((start, prev))
            start = d
        prev = d
    out.append((start, prev))
    return out


def fetch_kite(sym, interval, a, b):
    """The chart doc Kite served, or raises: never Yahoo's."""
    url = market.chart_url(sym, interval, period=(a, b))
    text = nc.kite_answer(url)
    if text is None:
        why = nc._KITE.get("error") if hasattr(nc, "_KITE") else None
        raise RuntimeError("Kite did not answer (%s); nothing written" % (why or "no valid Kite login today"))
    doc = json.loads(text)
    if market.doc_source(doc) != "kite":
        raise RuntimeError("the answer was not from Kite; nothing written")
    return doc


def fetch_yahoo(sym, interval, a, b):
    old = os.environ.get(nc.DATA_ENV) if hasattr(nc, "DATA_ENV") else None
    if hasattr(nc, "DATA_ENV"):
        os.environ[nc.DATA_ENV] = "yahoo"           # asked for Yahoo: Kite must not answer instead
    try:
        return market.fetch_chart(sym, interval, period=(a, b))
    finally:
        if hasattr(nc, "DATA_ENV"):
            if old is None:
                os.environ.pop(nc.DATA_ENV, None)
            else:
                os.environ[nc.DATA_ENV] = old


def backfill_bars(home, todo, source, now_utc, fetchers=None, pause=0.4, sleep=time.sleep):
    """Fetch and file each planned symbol-day. Returns the run record (see the module docstring)."""
    fetchers = fetchers or {"kite": fetch_kite, "yahoo": fetch_yahoo}
    fetch = fetchers[source]
    stamp = nc.utc_iso(now_utc)
    rec = {"requests": 0, "written": 0, "replaced": 0, "kept": 0, "rejected": [], "empty": {}, "failed": {}}
    for iv, sym, days, why in todo:
        wanted = set(days)
        for first, last in windows(days, iv, source):
            a, _ = session_epochs(first)
            _, b = session_epochs(last)
            if rec["requests"] and source == "yahoo":
                sleep(pause)
            rec["requests"] += 1
            try:
                doc = fetch(sym, iv, a, b)
            except Exception as e:                    # one symbol failing never stops the rest
                rec["failed"]["%s %s %s..%s" % (iv, sym, first, last)] = ac.tail(str(e), 200)
                continue
            got = source if source == "yahoo" else market.doc_source(doc)
            by_day = market.split_by_day(sym, iv, doc)
            for d in sorted(wanted & {x for x in by_day if first <= x <= last}):
                bars = market.clean_bars(by_day[d])
                chk = check_bars(bars, iv, d)
                if chk["hard"]:
                    rec["rejected"].append({"interval": iv, "symbol": sym, "day": d, "hard": chk["hard"]})
                    continue
                w = market.write_day(home, sym, iv, d, bars, stamp, got)
                if w == "replaced":
                    rec["replaced"] += 1
                    rec["written"] += 1
                elif w:
                    rec["written"] += 1
                else:
                    rec["kept"] += 1
            for d in sorted(x for x in wanted if first <= x <= last and x not in by_day):
                rec["empty"].setdefault(d, []).append("%s %s" % (iv, sym))
    # a day no symbol had bars for was not a session at the source (a holiday the calendar did not know)
    n_sym = len({sym for _iv, sym, _d, _w in todo}) or 1
    rec["no_session_days"] = sorted(d for d, who in rec["empty"].items() if len(who) >= n_sym)
    return rec


# ---------------------------------------------------------------- NSE's end-of-day files

def nse_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept": "text/csv,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def nse_file_ok(kind, day, data):
    """A sanity check that the file is the one asked for: the header, and the date in it."""
    text = data[:4096].decode("utf-8", "replace")
    if kind == "equities":
        want = datetime.date.fromisoformat(day).strftime("%d-%b-%Y")
        return text.replace(" ", "").startswith("SYMBOL,SERIES,DATE1") and want in text
    want = datetime.date.fromisoformat(day).strftime("%d-%m-%Y")
    return text.startswith("Index Name") and want in text


def backfill_daily(home, days, now_utc, get=None, pause=1.0, sleep=time.sleep, kinds=("equities", "indices")):
    """NSE's sec_bhavdata_full (every stock's OHLC, volume, trades, delivery) and ind_close_all (every index's
    OHLC) for each session, kept as NSE published them (gzip) with the URL, the time and a SHA-256 in index.json."""
    get = get or nse_get
    rec = {"requests": 0, "written": 0, "kept": 0, "not_published": [], "failed": {}}
    for kind in kinds:
        url_fmt, folder = NSE_FILES[kind]
        root = os.path.join(home, "archive", folder)
        index_path = os.path.join(root, "index.json")
        index = ac.read_json(index_path) or {}
        for d in days:
            path = os.path.join(root, d + ".csv.gz")
            if os.path.exists(path) and (index.get(d) or {}).get("sha256"):
                rec["kept"] += 1
                continue
            url = url_fmt % datetime.date.fromisoformat(d).strftime("%d%m%Y")
            if rec["requests"]:
                sleep(pause)
            rec["requests"] += 1
            try:
                code, data = get(url)
            except Exception as e:
                rec["failed"]["%s %s" % (kind, d)] = ac.tail(str(e), 200)
                continue
            if code == 404:
                rec["not_published"].append("%s %s" % (kind, d))
                continue
            if code != 200 or not data or not nse_file_ok(kind, d, data):
                rec["failed"]["%s %s" % (kind, d)] = "HTTP %s, %d bytes, not the expected file" % (code, len(data))
                continue
            os.makedirs(root, exist_ok=True)
            tmp = path + ".tmp"
            with gzip.open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
            index[d] = {"url": url, "fetched_at": nc.utc_iso(now_utc), "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(), "source": "nse"}
            ac.write_json(index_path, dict(sorted(index.items())))
            rec["written"] += 1
    return rec


def nse_daily(home, day):
    """{SYMBOL: {"open", "high", "low", "close", "volume", "trades", "deliv_pct"}} for EQ rows of NSE's file for
    the day, or {} when the archive does not have it."""
    path = os.path.join(home, "archive", "nse-daily", day + ".csv.gz")
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    if not lines:
        return {}
    head = [h.strip() for h in lines[0].split(",")]
    out = {}
    for line in lines[1:]:
        cells = [x.strip() for x in line.split(",")]
        if len(cells) != len(head):
            continue
        r = dict(zip(head, cells))
        if r.get("SERIES") != "EQ":
            continue

        def num(k, cast=float):
            try:
                return cast(r[k])
            except (KeyError, ValueError):
                return None
        out[r["SYMBOL"]] = {"open": num("OPEN_PRICE"), "high": num("HIGH_PRICE"), "low": num("LOW_PRICE"),
                            "close": num("CLOSE_PRICE"), "volume": num("TTL_TRD_QNTY", int),
                            "trades": num("NO_OF_TRADES", int), "deliv_pct": num("DELIV_PER")}
    return out


# ---------------------------------------------------------------- verify the whole archive

def aggregate_5m(bars1):
    """{bucket epoch: (o, h, l, c, v)} from 1-minute bars, only for buckets with all five minutes."""
    by = {}
    for b in bars1:
        by.setdefault(int(b[0]) // 300 * 300, []).append(b)
    out = {}
    for t, bs in by.items():
        if len(bs) != 5:
            continue
        bs.sort(key=lambda x: x[0])
        out[t] = (bs[0][1], max(x[2] for x in bs), min(x[3] for x in bs), bs[-1][4], sum((x[5] or 0) for x in bs))
    return out


def verify(home, first=None, last=None, now_utc=None):
    """Check every archive file in [first, last]: the hard checks, completeness, 1m against 5m, and the bars
    against NSE's own end-of-day file where the archive has it. Returns the record written to archive/verify.json."""
    out = {"built_at": nc.utc_iso(now_utc), "range": [first, last], "files": 0, "intervals": {},
           "hard_counts": {}, "hard": [], "meta_mismatch": [], "sources_by_day": {}, "mixed_source_days": [],
           "agg_1m_vs_5m": {"compared": 0, "mismatched": 0, "examples": []},
           "vs_nse": {"days_with_nse_file": 0, "compared": 0, "outside_day_range": 0, "open_differs": 0,
                      "volume_ratio": None, "examples": []}}
    vol_ratios = []
    for iv in INTERVALS:
        root = os.path.join(home, "archive", iv)
        days = sorted(d for d in (os.listdir(root) if os.path.isdir(root) else []) if len(d) == 10)
        days = [d for d in days if (not first or d >= first) and (not last or d <= last)]
        st = {"days": len(days), "files": 0, "sources": {}, "complete": 0, "missing_only_from_1515": 0,
              "interior_gaps": 0, "median_bars": None, "zero_volume_bars": 0}
        counts = []
        for d in days:
            srcs = out["sources_by_day"].setdefault(d, {}).setdefault(iv, {})
            nse = nse_daily(home, d) if iv == "1m" else {}
            if nse and iv == "1m":
                out["vs_nse"]["days_with_nse_file"] += 1
            for f in sorted(os.listdir(os.path.join(root, d))):
                if not f.endswith(".json.gz"):
                    continue
                out["files"] += 1
                st["files"] += 1
                name = f[:-len(".json.gz")]
                doc = market.read_day(os.path.join(root, d, f))
                if doc is None:
                    out["hard_counts"]["unreadable_file"] = out["hard_counts"].get("unreadable_file", 0) + 1
                    out["hard"].append({"interval": iv, "day": d, "symbol": name, "check": "unreadable_file"})
                    continue
                src = str(doc.get("source") or "yahoo").lower()
                srcs[src] = srcs.get(src, 0) + 1
                st["sources"][src] = st["sources"].get(src, 0) + 1
                if (doc.get("interval") != iv or doc.get("date") != d
                        or nc.nse_symbol(doc.get("symbol") or "").replace("^", "_") != name):
                    out["meta_mismatch"].append({"interval": iv, "day": d, "file": f, "symbol": doc.get("symbol"),
                                                 "date": doc.get("date"), "doc_interval": doc.get("interval")})
                bars = doc.get("bars") or []
                chk = check_bars(bars, iv, d, index=name.startswith("_"))
                counts.append(chk["bars"])
                if not name.startswith("_"):                 # an index has no volume of its own
                    st["zero_volume_bars"] += chk["zero_volume"]
                for k, n in chk["hard"].items():
                    out["hard_counts"][k] = out["hard_counts"].get(k, 0) + n
                    if len(out["hard"]) < 200:
                        out["hard"].append({"interval": iv, "day": d, "symbol": name, "check": k, "bars": n})
                miss = chk["missing"]
                if not miss:
                    st["complete"] += 1
                elif min(miss) >= TAIL:
                    st["missing_only_from_1515"] += 1   # Yahoo's stock bars stop at 15:14 or 15:15
                else:
                    st["interior_gaps"] += 1
                # the bars against NSE's own day (stocks only; indices are not in the equities file)
                rec = nse.get(name) if nse else None
                if rec and bars and rec.get("high") and rec.get("low"):
                    out["vs_nse"]["compared"] += 1
                    hi, lo = max(b[2] for b in bars), min(b[3] for b in bars)
                    if hi > rec["high"] + TOL or lo < rec["low"] - TOL:
                        out["vs_nse"]["outside_day_range"] += 1
                        if len(out["vs_nse"]["examples"]) < 20:
                            out["vs_nse"]["examples"].append({"day": d, "symbol": name, "bars_high": hi,
                                                              "nse_high": rec["high"], "bars_low": lo,
                                                              "nse_low": rec["low"]})
                    if rec.get("open") and abs(bars[0][1] - rec["open"]) > TOL:
                        out["vs_nse"]["open_differs"] += 1
                    if rec.get("volume"):
                        vol_ratios.append(sum((b[5] or 0) for b in bars) / float(rec["volume"]))
                # 1-minute bars against the 5-minute file for the same symbol-day
                if iv == "1m":
                    doc5 = market.read_day(market.archive_path(home, "5m", d, doc.get("symbol") or name))
                    if doc5 and doc5.get("bars"):
                        agg = aggregate_5m(bars)
                        a = out["agg_1m_vs_5m"]
                        for b5 in doc5["bars"]:
                            t = int(b5[0])
                            if t not in agg or None in b5[1:5]:
                                continue
                            a["compared"] += 1
                            o, h, l, c, v = agg[t]
                            bad = (abs(o - b5[1]) > TOL or abs(h - b5[2]) > TOL or abs(l - b5[3]) > TOL
                                   or abs(c - b5[4]) > TOL)
                            if bad:
                                a["mismatched"] += 1
                                if len(a["examples"]) < 10:
                                    a["examples"].append({"day": d, "symbol": name,
                                                          "at": nc.ist_from_epoch(t).strftime("%H:%M"),
                                                          "from_1m": [o, h, l, c], "5m": list(b5[1:5])})
        if counts:
            st["median_bars"] = statistics.median(counts)
        out["intervals"][iv] = st
    for d, by in sorted(out["sources_by_day"].items()):
        names = {s for iv in by.values() for s in iv}
        if len(names) > 1:
            out["mixed_source_days"].append({"day": d, "sources": by})
    if vol_ratios:
        vol_ratios.sort()
        q = lambda p: round(vol_ratios[min(len(vol_ratios) - 1, int(p * len(vol_ratios)))], 3)
        out["vs_nse"]["volume_ratio"] = {"p10": q(0.10), "median": q(0.5), "p90": q(0.90), "n": len(vol_ratios)}
    out["ok"] = not out["hard_counts"] and not out["meta_mismatch"] and not out["vs_nse"]["outside_day_range"]
    return out


def summary(v):
    """A few lines for a person."""
    lines = ["archive check %s: %d files, %s" % (v["built_at"], v["files"], "OK" if v["ok"] else "PROBLEMS")]
    for iv, st in v["intervals"].items():
        lines.append("  %s: %d days, %d files, sources %s; complete %d, missing only from 15:15 on %d, gaps before 15:15 "
                     "%d; median %s bars" % (iv, st["days"], st["files"], st["sources"], st["complete"],
                                                     st["missing_only_from_1515"], st["interior_gaps"],
                                                     st["median_bars"]))
    if v["hard_counts"]:
        lines.append("  hard problems: %s" % v["hard_counts"])
    if v["meta_mismatch"]:
        lines.append("  files whose symbol, date or interval disagree with their place: %d" % len(v["meta_mismatch"]))
    a = v["agg_1m_vs_5m"]
    lines.append("  1m summed to 5m vs the 5m file: %d buckets compared, %d differ" % (a["compared"], a["mismatched"]))
    n = v["vs_nse"]
    lines.append("  vs NSE's end-of-day file: %d days have it, %d symbol-days compared, %d outside NSE's high-low, "
                 "%d first-bar opens differ from NSE's open, volume bars/NSE %s" % (
                     n["days_with_nse_file"], n["compared"], n["outside_day_range"], n["open_differs"],
                     n["volume_ratio"]))
    if v["mixed_source_days"]:
        lines.append("  days with more than one source: %s" % ", ".join(x["day"] for x in v["mixed_source_days"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- the command line

class Lock(object):
    """The autopilot's own tick lock (run_day.Lock): a backfill and a tick never run at once."""

    def __init__(self, home):
        self.path = os.path.join(home, "autopilot", ".lock")
        self.fh = None

    def __enter__(self):
        try:
            import fcntl
        except ImportError:                # pragma: no cover
            return True
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "a")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __exit__(self, *exc):
        if self.fh:
            self.fh.close()


def save_run(home, kind, rec, now_utc):
    stamp = nc.utc_iso(now_utc).replace(":", "").replace("-", "")
    path = os.path.join(home, "archive", "runs", "%s-%s.json" % (stamp, kind))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ac.write_json(path, rec)
    return path


def main(argv=None, now_utc=None, fetchers=None, get=None):
    """The command line. --home points this run (and its Kite session lookup) at another trader folder; the
    environment is put back as it was afterwards."""
    old = os.environ.get("NSE_TRADER_HOME")
    try:
        return _main(argv, now_utc, fetchers, get)
    finally:
        if old is None:
            os.environ.pop("NSE_TRADER_HOME", None)
        else:
            os.environ["NSE_TRADER_HOME"] = old


def _main(argv, now_utc, fetchers, get):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", help="the trader folder (default $NSE_TRADER_HOME)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "bars"):
        p = sub.add_parser(name)
        p.add_argument("--sessions", type=int, default=115, help="NSE sessions back from the last finished one")
        p.add_argument("--source", choices=("kite", "yahoo"), default="kite")
        p.add_argument("--intervals", default="1m,5m")
        p.add_argument("--symbols", help="comma-separated; default: the symbols the archive keeps")
    p = sub.add_parser("daily")
    p.add_argument("--sessions", type=int, default=140)
    p.add_argument("--kinds", default="equities,indices")
    p = sub.add_parser("verify")
    p.add_argument("--from", dest="first")
    p.add_argument("--to", dest="last")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    home = os.path.abspath(os.path.expanduser(a.home)) if a.home else ac.trader_home()
    if a.home:
        os.environ["NSE_TRADER_HOME"] = home          # so the Kite session is looked up in this folder too
    now = now_utc or nc.utc_now()
    cfg = ac.read_json(os.path.join(home, "config.json")) or {}

    if a.cmd == "verify":
        v = verify(home, a.first, a.last, now)
        ac.write_json(os.path.join(home, "archive", "verify.json"), v)
        print(json.dumps(v, indent=1) if a.json else summary(v))
        return 0 if v["ok"] else 1

    if a.cmd == "daily":
        days = sessions(now, a.sessions, cfg)
        rec = backfill_daily(home, days, now, get=get, kinds=tuple(k.strip() for k in a.kinds.split(",") if k))
        rec.update(command="daily", sessions=[days[0], days[-1]] if days else [], at=nc.utc_iso(now))
        print("NSE end-of-day files: %d written, %d already kept, %d not published, %d failed (%s)" % (
            rec["written"], rec["kept"], len(rec["not_published"]), len(rec["failed"]), save_run(home, "daily", rec, now)))
        for k, why in sorted(rec["failed"].items())[:10]:
            print("  failed %s: %s" % (k, why))
        return 0 if not rec["failed"] else 1

    intervals = [x.strip() for x in a.intervals.split(",") if x.strip() in INTERVALS]
    symbols = [s.strip() for s in a.symbols.split(",")] if a.symbols else archive_symbols(home)
    days = sessions(now, a.sessions, cfg)
    todo, unreachable = plan(home, days, intervals, symbols, a.source, now)
    n_days = len({d for _iv, _s, ds, _w in todo for d in ds})
    print("%d sessions (%s to %s), %d symbols, %s: %d symbol-days to fetch over %d days from %s" % (
        len(days), days[0] if days else "-", days[-1] if days else "-", len(symbols), ",".join(intervals),
        sum(len(ds) for _iv, _s, ds, _w in todo), n_days, a.source))
    if unreachable:
        print("  %d days are past what Yahoo still serves (Kite has them)" % len(unreachable))
    if a.cmd == "plan":
        reasons = {}
        for _iv, _s, _ds, why in todo:
            for w in why.values():
                k = w.split(" (")[0]
                reasons[k] = reasons.get(k, 0) + 1
        print("  why: %s" % (reasons or "nothing to do"))
        return 0
    if in_quiet_window(now, cfg):
        print("refusing: it is between %s and %s IST on a trading day (the autopilot's session)" % QUIET,
              file=sys.stderr)
        return 2
    if a.source == "kite" and fetchers is None and not nc.kite_session(home, now):
        print("no valid Kite login today: run `python3 autopilot/kite.py login` first (nothing fetched)",
              file=sys.stderr)
        return 2
    with Lock(home) as got:
        if not got:
            print("a tick is running; try again in a minute", file=sys.stderr)
            return 1
        rec = backfill_bars(home, todo, a.source, now, fetchers=fetchers)
    rec.update(command="bars", source=a.source, intervals=intervals, symbols=symbols, universe_basis="current",
               sessions=[days[0], days[-1]] if days else [], at=nc.utc_iso(now), unreachable=unreachable)
    touched = sorted({d for _iv, _s, ds, _w in todo for d in ds})
    if touched:
        v = verify(home, touched[0], touched[-1], now)
        rec["verify"] = {k: v[k] for k in ("ok", "files", "hard_counts", "intervals", "agg_1m_vs_5m", "vs_nse")}
        print(summary(v))
    path = save_run(home, "bars", rec, now)
    print("bars: %d requests, %d files written (%d replaced a worse source, kept in archive/superseded/), "
          "%d kept as they were, %d rejected by the checks, %d failed; %s" % (
              rec["requests"], rec["written"], rec["replaced"], rec["kept"], len(rec["rejected"]),
              len(rec["failed"]), path))
    for k, why in sorted(rec["failed"].items())[:10]:
        print("  failed %s: %s" % (k, why))
    return 0 if not rec["failed"] and not rec["rejected"] else 1


if __name__ == "__main__":
    sys.exit(main())
