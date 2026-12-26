#!/usr/bin/env python3
"""The NSE recorder: every day, what NSE publishes but does not keep, saved as NSE served it. It never trades, never
takes the tick's lock and never calls Claude. Standard library only.

launchd runs `run.sh record` every minute (com.nse-autopilot-record) and this decides what is due:

  09:09, trading days   The pre-open order book of every stock (market-data-pre-open?key=ALL): the indicative
                        open (IEP), the buy and sell quantity when order entry closes at 09:08, the best prices
                        around the IEP. NSE serves a session's book until the next pre-open, so a Mac that wakes
                        late still gets it the same day. Not kept by NSE.
  19:00, trading days   The session's files. Kept by NSE (dated, fetched again if missed): the end-of-day files
                        for stocks (sec_bhavdata_full) and indices (ind_close_all). Not kept by NSE (one copy, replaced
                        the next session): bulk and block deals, the FII/DII cash figures, the F&O ban list for the
                        next session, the price-band list (sec_list), the ASM and GSM surveillance lists, and the next
                        60 days of the event calendar, board meetings and corporate actions as known that evening.
  01:00, every day      The corporate announcements of every company disseminated the day before (one request a
                        day), and any day missing in the last 45.

A file that is not out yet is tried again every 30 minutes (the pre-open every 2), 12 times at most. One that NSE
has already replaced is recorded as missed. Files are checked before they are kept: the right header, and the date
NSE's own content gives (the bhavcopy's DATE1, the deals' Date, the FII/DII date, the ban list's trade date, the
pre-open's timestamp). Nothing is written from an error page.

Saved in the trader folder's archive/, a folder per kind, gzip, each with an index.json (URL, time fetched, bytes,
SHA-256, and the date NSE's content gives): nse-preopen, nse-announcements, nse-bulk, nse-block, nse-fiidii,
nse-fo-ban, nse-sec-list, nse-asm, nse-gsm, nse-calendar, nse-board-meetings, nse-corp-actions. A session's
evening files are named by that session (nse-fo-ban/2026-12-04.csv.gz is the list published after 4 Dec's close,
for the next session). The end-of-day files go to archive/nse-daily and archive/nse-index in backfill.py's layout.
What happened is in state/record.json; the morning progress mail has one line on it.

    python3 autopilot/record.py                       # whatever is due now (what launchd runs)
    python3 autopilot/record.py status                # what is saved and what is missing
    python3 autopilot/record.py announcements --from 2026-06-01 [--to 2026-12-05]   # fill in past days

Settings in autopilot.json, all optional:
  "record": {"enabled": true, "preopen_at": "09:09", "evening_at": "19:00", "night_at": "01:00", "retry_min": 30,
             "max_attempts": 12, "catchup_days": 45, "catchup_sessions": 30, "max_requests": 12, "pause_s": 1.0}
"""

import argparse
import datetime
import gzip
import hashlib
import http.cookiejar
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autopilot_common as ac  # noqa: E402

nc = ac.nc

DEFAULTS = {"enabled": True, "preopen_at": "09:09", "evening_at": "19:00", "night_at": "01:00", "retry_min": 30,
            "max_attempts": 12, "catchup_days": 45, "catchup_sessions": 30, "max_requests": 12, "pause_s": 1.0}
STATE_FILE = "record.json"
STALE_H = 3                  # no run for this long = a warning in the morning mail (the job is not running)
PREOPEN_RETRY_MIN = 2
PREOPEN_FINAL = "09:08"      # order entry closes at 09:08; a book stamped earlier is still moving
AHEAD_DAYS = 60              # calendar, board meetings and corporate actions: this far ahead of the session

API = "https://www.nseindia.com/api/"
ARCH = "https://nsearchives.nseindia.com/"
NSE_HOME = "https://www.nseindia.com/"

OK, NOT_YET, GONE, BAD = "ok", "not_yet", "gone", "bad"


class RecordError(ac.AutopilotError):
    pass


# ---------------------------------------------------------------- dates

def d_dmy(d):                      # 04-12-2026, what NSE's API takes
    return d.strftime("%d-%m-%Y")


def d_compact(d):                  # 04122026, in the archives' file names
    return d.strftime("%d%m%Y")


def parse_nse_date(text):
    """04-Dec-2026, 04-DEC-2026 or 04-12-2026 (with or without a time after it) -> date, or None."""
    s = str(text or "").strip().split(" ")[0]
    for fmt in ("%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.datetime.strptime(s.title() if fmt == "%d-%b-%Y" else s, fmt).date()
        except ValueError:
            continue
    return None


def is_session(d, hol, cfg):
    return nc.trading_day(d, hol, cfg)[0]


def prev_session(d, hol, cfg):
    d -= datetime.timedelta(days=1)
    for _ in range(30):
        if is_session(d, hol, cfg):
            return d
        d -= datetime.timedelta(days=1)
    raise RecordError("no NSE session in the 30 days before %s" % d)


def sessions_back(d, n, hol, cfg):
    """The n sessions up to and including d (d must be one), newest first."""
    out = [d]
    while len(out) < n:
        out.append(prev_session(out[-1], hol, cfg))
    return out


def mins(text):
    t = nc.parse_hhmm(text)
    return t.hour * 60 + t.minute


# ---------------------------------------------------------------- checks: (status, as_of date or None, why)

def _head(data, n=4096):
    return data[:n].decode("utf-8", "replace")


def chk_bhav(data, day):
    t = _head(data)
    if not t.replace(" ", "").startswith("SYMBOL,SERIES,DATE1"):
        return BAD, None, "not NSE's stock end-of-day file"
    if day.strftime("%d-%b-%Y") not in t:
        return BAD, None, "the file is not dated %s" % day
    return OK, day, ""


def chk_index(data, day):
    t = _head(data)
    if not t.startswith("Index Name"):
        return BAD, None, "not NSE's index end-of-day file"
    if d_dmy(day) not in t:
        return BAD, None, "the file is not dated %s" % day
    return OK, day, ""


def _by_date(found, day, what):
    if found is None:
        return BAD, None, "no date in %s" % what
    if found < day:
        return NOT_YET, found, "NSE still has %s's %s" % (found, what)
    if found > day:
        return GONE, found, "NSE has already replaced it with %s's %s" % (found, what)
    return OK, found, ""


def chk_deals(data, day):
    lines = [x for x in data.decode("utf-8", "replace").splitlines() if x.strip()]
    if not lines or not lines[0].replace(" ", "").lower().startswith("date,symbol"):
        return BAD, None, "not NSE's deals file"
    dates = {parse_nse_date(x.split(",")[0]) for x in lines[1:]}
    dates.discard(None)
    if not dates:                  # no deals at all that session: the file is only its header
        return OK, None, ""
    if len(dates) > 1:
        return BAD, None, "deals from %d different days" % len(dates)
    return _by_date(dates.pop(), day, "deals")


def chk_fiidii(data, day):
    try:
        rows = json.loads(data)
    except ValueError:
        return BAD, None, "not JSON"
    if not isinstance(rows, list) or not rows:
        return BAD, None, "no FII/DII rows"
    dates = {parse_nse_date(r.get("date")) for r in rows if isinstance(r, dict)}
    dates.discard(None)
    if len(dates) != 1:
        return BAD, None, "FII/DII rows with %d dates" % len(dates)
    return _by_date(dates.pop(), day, "FII/DII figures")


def chk_fo_ban(data, day):
    t = _head(data, 400)
    if "Ban For Trade Date" not in t:
        return BAD, None, "not NSE's F&O ban list"
    trade = parse_nse_date(t.split("Trade Date", 1)[1].strip().rstrip(":").split(":")[0].strip())
    if trade is None:
        return BAD, None, "the ban list's trade date could not be read"
    if trade <= day:               # the list for the session itself, not yet the one for the next
        return NOT_YET, trade, "NSE still has the ban list for %s" % trade
    return OK, trade, ""


def chk_sec_list(data, day):
    if not _head(data, 200).replace(" ", "").lower().startswith("symbol,series"):
        return BAD, None, "not NSE's price-band list"
    return OK, None, ""


def chk_json(data, day):
    try:
        doc = json.loads(data)
    except ValueError:
        return BAD, None, "not JSON"
    if not isinstance(doc, (list, dict)) or (isinstance(doc, dict) and not doc):
        return BAD, None, "an empty answer"
    return OK, None, ""


def chk_announcements(data, day):
    try:
        doc = json.loads(data)
    except ValueError:
        return BAD, None, "not JSON"
    if not isinstance(doc, list):
        return BAD, None, "not NSE's list of announcements"
    return OK, day, ""


def chk_preopen(data, day):
    try:
        doc = json.loads(data)
    except ValueError:
        return BAD, None, "not JSON"
    if not isinstance(doc, dict) or not doc.get("data"):
        return BAD, None, "no pre-open rows"
    stamp = str(doc.get("timestamp") or "")
    found = parse_nse_date(stamp)
    status, found, why = _by_date(found, day, "pre-open book")
    if status == OK and stamp[12:17] < PREOPEN_FINAL:
        return NOT_YET, found, "the book is from %s, before order entry closed" % stamp[12:17]
    return status, found, why


# ---------------------------------------------------------------- what is recorded

# name: (folder, extension, url(day), check, kind). "session" items are fetched for the latest finished session;
# "dated" ones also for any session missing in the last catchup_sessions (NSE keeps them by date).
ITEMS = {
    "bhavcopy": ("nse-daily", "csv", lambda d: ARCH + "products/content/sec_bhavdata_full_%s.csv" % d_compact(d),
                 chk_bhav, "dated"),
    "index_close": ("nse-index", "csv", lambda d: ARCH + "content/indices/ind_close_all_%s.csv" % d_compact(d),
                    chk_index, "dated"),
    "bulk": ("nse-bulk", "csv", lambda d: ARCH + "content/equities/bulk.csv", chk_deals, "session"),
    "block": ("nse-block", "csv", lambda d: ARCH + "content/equities/block.csv", chk_deals, "session"),
    "fiidii": ("nse-fiidii", "json", lambda d: API + "fiidiiTradeReact", chk_fiidii, "session"),
    "fo_ban": ("nse-fo-ban", "csv", lambda d: ARCH + "content/fo/fo_secban.csv", chk_fo_ban, "session"),
    "sec_list": ("nse-sec-list", "csv", lambda d: ARCH + "content/equities/sec_list.csv", chk_sec_list, "session"),
    "asm": ("nse-asm", "json", lambda d: API + "reportASM", chk_json, "session"),
    "gsm": ("nse-gsm", "json", lambda d: API + "reportGSM", chk_json, "session"),
    "calendar": ("nse-calendar", "json", lambda d: API + "event-calendar?index=equities&from_date=%s&to_date=%s" % (
        d_dmy(d + datetime.timedelta(days=1)), d_dmy(d + datetime.timedelta(days=AHEAD_DAYS))), chk_json, "session"),
    "board_meetings": ("nse-board-meetings", "json",
                       lambda d: API + "corporate-board-meetings?index=equities&from_date=%s&to_date=%s" % (
                           d_dmy(d + datetime.timedelta(days=1)), d_dmy(d + datetime.timedelta(days=AHEAD_DAYS))),
                       chk_json, "session"),
    "corp_actions": ("nse-corp-actions", "json",
                     lambda d: API + "corporates-corporateActions?index=equities&from_date=%s&to_date=%s" % (
                         d_dmy(d + datetime.timedelta(days=1)), d_dmy(d + datetime.timedelta(days=AHEAD_DAYS))),
                     chk_json, "session"),
    "preopen": ("nse-preopen", "json", lambda d: API + "market-data-pre-open?key=ALL", chk_preopen, "preopen"),
    "announcements": ("nse-announcements", "json",
                      lambda d: API + "corporate-announcements?index=equities&from_date=%s&to_date=%s" % (
                          d_dmy(d), d_dmy(d)), chk_announcements, "day"),
}
SESSION_ITEMS = [k for k, v in ITEMS.items() if v[4] in ("session", "dated")]
NOT_KEPT_BY_NSE = [k for k, v in ITEMS.items() if v[4] in ("session", "preopen")]


# ---------------------------------------------------------------- fetching

class Fetcher(object):
    """GET with a pause between requests, gzip, and NSE's cookie step (visit nseindia.com once) on a 401 or 403
    from its API. Returns (HTTP status, body bytes); a network failure raises RecordError."""

    def __init__(self, pause=1.0, timeout=30, sleep=time.sleep):
        self.pause, self.timeout, self.sleep = pause, timeout, sleep
        self.requests = 0
        self._primed = False
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _open(self, url, headers):
        if self.requests:
            self.sleep(self.pause)
        self.requests += 1
        req = urllib.request.Request(url, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                code, data, enc = resp.status, resp.read(), resp.headers.get("Content-Encoding")
        except urllib.error.HTTPError as e:
            return e.code, b""
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            raise RecordError("could not reach %s: %s" % (url.split("?")[0], getattr(e, "reason", e)))
        if enc == "gzip" or data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except (OSError, EOFError):
                raise RecordError("a broken gzip answer from %s" % url.split("?")[0])
        return code, data

    def get(self, url):
        api = url.startswith(API)
        headers = nc.nse_headers() if api else {"User-Agent": nc.UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
        code, data = self._open(url, headers)
        if api and code in (401, 403) and not self._primed:
            self._primed = True
            self._open(NSE_HOME, {"User-Agent": nc.UA, "Accept": "text/html", "Accept-Encoding": "gzip"})
            code, data = self._open(url, headers)
        return code, data


# ---------------------------------------------------------------- the archive

def folder_of(home, name):
    return os.path.join(home, "archive", ITEMS[name][0])


def file_of(home, name, key):
    return os.path.join(folder_of(home, name), "%s.%s.gz" % (key, ITEMS[name][1]))


def load_index(home, name):
    return ac.read_json(os.path.join(folder_of(home, name), "index.json")) or {}


def saved(home, name, key, index=None):
    idx = load_index(home, name) if index is None else index
    return bool((idx.get(key) or {}).get("sha256")) and os.path.exists(file_of(home, name, key))


def keep(home, name, key, url, data, as_of, now):
    path = file_of(home, name, key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with gzip.open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    idx = load_index(home, name)
    rec = {"url": url, "fetched_at": nc.utc_iso(now), "bytes": len(data),
           "sha256": hashlib.sha256(data).hexdigest(), "source": "nse"}
    if ITEMS[name][4] != "dated":          # backfill.py's layout for nse-daily / nse-index, as it is
        rec["as_of"] = as_of.isoformat() if isinstance(as_of, datetime.date) else as_of
    idx[key] = rec
    ac.write_json(os.path.join(folder_of(home, name), "index.json"), dict(sorted(idx.items())))
    return path


# ---------------------------------------------------------------- what is due

def settings_of(settings):
    r = dict(DEFAULTS)
    r.update((settings or {}).get("record") or {})
    return r


def latest_session(today, now_m, hol, cfg, rs):
    """The session whose evening files NSE has out: today after evening_at, else the one before."""
    if is_session(today, hol, cfg) and now_m >= mins(rs["evening_at"]):
        return today
    return prev_session(today, hol, cfg)


def latest_preopen(today, now_m, hol, cfg, rs):
    if is_session(today, hol, cfg) and now_m >= mins(rs["preopen_at"]):
        return today
    return prev_session(today, hol, cfg)


def wanted(home, now, hol, cfg, rs):
    """[(name, date)] not saved yet, most urgent first: today's pre-open, the latest session's files that NSE does
    not keep, then the dated files and announcement days that can still be fetched any time."""
    ist = nc.to_ist(now)
    today, now_m = ist.date(), ist.hour * 60 + ist.minute
    s = latest_session(today, now_m, hol, cfg, rs)
    out = [("preopen", latest_preopen(today, now_m, hol, cfg, rs))]
    out += [(n, s) for n in ITEMS if ITEMS[n][4] == "session"]
    for d in sessions_back(s, int(rs["catchup_sessions"]), hol, cfg):
        out += [(n, d) for n in ITEMS if ITEMS[n][4] == "dated"]
    last_day = today - datetime.timedelta(days=1 if now_m >= mins(rs["night_at"]) else 2)
    for i in range(int(rs["catchup_days"])):
        out.append(("announcements", last_day - datetime.timedelta(days=i)))
    idx = {}
    todo = []
    for name, d in out:
        if name not in idx:
            idx[name] = load_index(home, name)
        if not saved(home, name, d.isoformat(), idx[name]):
            todo.append((name, d))
    return todo


def may_try(att, name, now, rs):
    """Whether (name, day) may be fetched now, by its attempts so far."""
    if not att:
        return True
    if att.get("gone") or att.get("n", 0) >= int(rs["max_attempts"]):
        return False
    gap = PREOPEN_RETRY_MIN if name == "preopen" else float(rs["retry_min"])
    try:
        last = datetime.datetime.strptime(att["last"], "%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, ValueError):
        return True
    return (now - last).total_seconds() >= gap * 60 - 5


def fetch_one(home, name, d, fetcher, now):
    """(status, why, path or None). Writes the file only when its check passes."""
    folder, _ext, url_of, check, _kind = ITEMS[name]
    url = url_of(d)
    try:
        code, data = fetcher.get(url)
    except RecordError as e:
        return BAD, str(e), None
    if code == 404 and ITEMS[name][4] == "dated":
        return NOT_YET, "not published yet (HTTP 404)", None
    if code != 200 or not data:
        return BAD, "HTTP %s, %d bytes" % (code, len(data or b"")), None
    status, as_of, why = check(data, d)
    if status != OK:
        return status, why, None
    return OK, "", keep(home, name, d.isoformat(), url, data, as_of, now)


# ---------------------------------------------------------------- one run

def run(home, settings, cfg, now, fetcher=None, show=print):
    rs = settings_of(settings)
    if not rs.get("enabled"):
        return 0
    hol, _years = nc.load_holidays(cfg, os.path.join(home, "state"))
    state_path = os.path.join(home, "state", STATE_FILE)
    state = ac.read_json(state_path) or {}
    attempts = state.get("attempts") or {}
    fetcher = fetcher or Fetcher(pause=float(rs["pause_s"]))
    budget = int(rs["max_requests"])
    for name, d in wanted(home, now, hol, cfg, rs):
        key = "%s %s" % (name, d.isoformat())
        if not may_try(attempts.get(key), name, now, rs):
            continue
        if fetcher.requests >= budget:
            break
        status, why, path = fetch_one(home, name, d, fetcher, now)
        if status == OK:
            attempts.pop(key, None)
            show("saved %s for %s (%s)" % (name, d, os.path.relpath(path, home)))
            continue
        a = attempts.get(key) or {"n": 0}
        a.update(n=a["n"] + 1, last=nc.utc_iso(now), status=status, why=ac.tail(why, 200))
        if status == GONE:
            a["gone"] = True
        attempts[key] = a
        if status != NOT_YET or a["n"] >= int(rs["max_attempts"]):
            show("%s for %s: %s (attempt %d)" % (name, d, why, a["n"]))
    cutoff = (nc.to_ist(now).date() - datetime.timedelta(days=int(rs["catchup_days"]) + 15)).isoformat()
    attempts = {k: v for k, v in attempts.items() if k.split(" ")[-1] >= cutoff}
    state = {"last_run": nc.utc_iso(now), "requests": fetcher.requests, "attempts": attempts,
             "summary": summary(home, now, hol, cfg, rs, attempts)}
    ac.write_json(state_path, state)
    return 0


def summary(home, now, hol, cfg, rs, attempts):
    """What the morning mail says: the latest session's files, today's pre-open, the announcements."""
    ist = nc.to_ist(now)
    today, now_m = ist.date(), ist.hour * 60 + ist.minute
    s = latest_session(today, now_m, hol, cfg, rs)
    p = latest_preopen(today, now_m, hol, cfg, rs)
    sess = [n for n in SESSION_ITEMS]
    missing = [n for n in sess if not saved(home, n, s.isoformat())]
    pre = load_index(home, "preopen").get(p.isoformat()) or {}
    ann = load_index(home, "announcements")
    last_day = today - datetime.timedelta(days=1 if now_m >= mins(rs["night_at"]) else 2)
    days = [(last_day - datetime.timedelta(days=i)).isoformat() for i in range(int(rs["catchup_days"]))]
    given_up = sorted(k for k, v in attempts.items()
                      if v.get("gone") or v.get("n", 0) >= int(rs["max_attempts"]))
    return {"session": s.isoformat(), "session_files": len(sess), "session_missing": missing,
            "preopen_day": p.isoformat(), "preopen_saved_at": pre.get("fetched_at"),
            "announcement_days_missing": sum(1 for d in days if d not in ann),
            "announcements_through": max([d for d in ann if d <= last_day.isoformat()] or [None], key=lambda x: x or ""),
            "given_up": given_up[-20:]}


def nice(iso):
    try:
        return datetime.date.fromisoformat(iso).strftime("%a %d %b")
    except (TypeError, ValueError):
        return str(iso)


def mail_line(rec, now_utc):
    """One line for the morning progress mail from state/record.json, or None when the recorder never ran."""
    if not isinstance(rec, dict) or not rec.get("last_run"):
        return None
    try:
        last = datetime.datetime.strptime(rec["last_run"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return "!! The NSE recorder's status (state/record.json) could not be read."
    hours = (now_utc - last).total_seconds() / 3600.0
    if hours > STALE_H:
        return "!! The NSE recorder last ran %s IST, %d hours ago: its job (com.nse-autopilot-record) may not be " \
               "running." % (nc.to_ist(last).strftime("%d %b %H:%M"), hours)
    s = rec.get("summary") or {}
    n, miss = s.get("session_files", 0), s.get("session_missing") or []
    bits = ["%s: %s" % (nice(s.get("session")), "all %d files saved" % n if not miss else
                        "%d of %d files saved, missing %s" % (n - len(miss), n, ", ".join(miss)))]
    if s.get("preopen_saved_at"):
        at = datetime.datetime.strptime(s["preopen_saved_at"], "%Y-%m-%dT%H:%M:%SZ")
        bits.append("pre-open book for %s saved %s IST" % (nice(s.get("preopen_day")), nc.to_ist(at).strftime("%H:%M")))
    else:
        bits.append("pre-open book for %s not saved yet" % nice(s.get("preopen_day")))
    if s.get("announcements_through"):
        bits.append("announcements through %s%s" % (
            nice(s["announcements_through"]), "" if not s.get("announcement_days_missing") else
            " (%d days still to fetch)" % s["announcement_days_missing"]))
    return "NSE data recorder: " + "; ".join(bits) + "."


# ---------------------------------------------------------------- commands

def status(home, settings, cfg, now):
    rs = settings_of(settings)
    hol, _years = nc.load_holidays(cfg, os.path.join(home, "state"))
    rec = ac.read_json(os.path.join(home, "state", STATE_FILE)) or {}
    print("NSE recorder (%s), trader folder %s" % ("on" if rs.get("enabled") else "OFF", home))
    print("  last run: %s" % (rec.get("last_run") or "never"))
    line = mail_line(dict(rec, summary=summary(home, now, hol, cfg, rs, rec.get("attempts") or {}),
                          last_run=rec.get("last_run") or nc.utc_iso(now)), now)
    print("  " + (line or ""))
    for name in ITEMS:
        idx = load_index(home, name)
        keys = sorted(idx)
        print("  %-15s %4d saved%s" % (name, len(keys), (", %s .. %s" % (keys[0], keys[-1])) if keys else ""))
    todo = wanted(home, now, hol, cfg, rs)
    if todo:
        print("  still to fetch: %s" % ", ".join("%s %s" % (n, d) for n, d in todo[:15]) +
              (" and %d more" % (len(todo) - 15) if len(todo) > 15 else ""))
    for k, v in sorted((rec.get("attempts") or {}).items()):
        print("  tried %s: %d times, %s" % (k, v.get("n", 0), v.get("why") or v.get("status")))
    return 0


def backfill_announcements(home, first, last, now, fetcher=None, show=print):
    fetcher = fetcher or Fetcher(pause=1.0)
    d, got, failed = first, 0, []
    idx = load_index(home, "announcements")
    while d <= last:
        if not saved(home, "announcements", d.isoformat(), idx):
            status, why, _path = fetch_one(home, "announcements", d, fetcher, now)
            if status == OK:
                got += 1
            else:
                failed.append("%s: %s" % (d, why))
        d += datetime.timedelta(days=1)
    show("announcements %s to %s: %d days fetched, %d failed" % (first, last, got, len(failed)))
    for f in failed:
        show("  " + f)
    return 0 if not failed else 1


class Lock(object):
    def __init__(self, home, name=".record.lock"):
        self.path = os.path.join(home, "state", name)
        self.fh = None

    def __enter__(self):
        import fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __exit__(self, *exc):
        if self.fh:
            self.fh.close()


def main(argv=None):
    nc.utf8_stdout()
    ap = argparse.ArgumentParser(description="Save, every day, what NSE publishes but does not keep.")
    ap.add_argument("cmd", nargs="?", default="run", choices=("run", "status", "announcements"))
    ap.add_argument("--from", dest="first", help="announcements: the first day, YYYY-MM-DD")
    ap.add_argument("--to", dest="last", help="announcements: the last day (default: yesterday)")
    ap.add_argument("--now", help="test only (NSE_TEST_MODE=1): an IST time like \"2026-12-07 09:10\"")
    a = ap.parse_args(argv)
    home = ac.trader_home()
    settings = ac.load_settings(home)
    try:
        cfg = ac.load_cfg(home)
    except ac.AutopilotError:
        cfg = {}
    now = ac.parse_clock(a.now)
    if a.cmd == "status":
        return status(home, settings, cfg, now)
    with Lock(home) as got:
        if not got:                # the minute job is running: it says nothing, a command by hand says so
            if a.cmd != "run":
                print("the recorder is running right now; try again in a minute", file=sys.stderr)
                return 1
            return 0
        if a.cmd == "announcements":
            if not a.first:
                raise RecordError("announcements needs --from YYYY-MM-DD")
            first = datetime.date.fromisoformat(a.first)
            last = datetime.date.fromisoformat(a.last) if a.last else \
                nc.to_ist(now).date() - datetime.timedelta(days=1)
            return backfill_announcements(home, first, last, now)
        return run(home, settings, cfg, now)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RecordError, ac.AutopilotError, ValueError, OSError) as e:
        print("record.py: %s" % e, file=sys.stderr)
        sys.exit(2)
