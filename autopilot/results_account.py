#!/usr/bin/env python3
"""The results account: a second paper account beside the main one. It buys companies whose shares jump on strong
results and holds each for 60 trading days. Paper only. Standard library only, and it never goes to the network: it
reads what the NSE recorder (record.py) saved that evening.

The rules were fixed before their final test (26 Dec 2026). They are constants here, not settings, so that what this
account does is what was tested:

  * The 300 most traded companies on NSE: the median value traded a day over the last 126 sessions (a day without a
    trade counts as 0), series EQ, above Rs 20, no funds.
  * A company's results window is the day of the board meeting that takes up its results (the next session when NSE
    is closed that day, 4 days later at most) and the session after it.
  * Strong results: over the window the share beat the Nifty (NIFTYBEES) by 5 points or more, and on one of the two
    days it traded at least twice its usual volume (the mean of the 20 sessions before the window).
  * Buy at the next open, the strongest first, in 20 slots of 1/20 of the account each. Never a share it already
    holds; nothing when no slot is free or when the free cash is under half a slot.
  * Sell at the open 60 trading days after the buy. No stop and no target.
  * Every fill pays 0.15% of slippage on NSE's official opening price and Zerodha's delivery charges.

launchd runs `run.sh results` every minute (com.nse-autopilot-results). Nothing happens until the recorder has saved
the evening's files (19:00 on trading days); then, once per session and in this order:

  1. splits, bonuses, dividends, rights, demergers and new symbols on the shares it holds
  2. the orders decided the evening before, filled at that day's official open
  3. the account valued at the close
  4. new orders for the next open, from the results windows that closed today

An order only fills at an open that came after it was decided (`decided_at`), so nothing is bought with hindsight. A
Mac that was off catches up session by session; a buy that has missed more than 2 opens is dropped. A share locked at
its price limit all day does not fill. Idle cash earns nothing.

Its own folder, <trader folder>/accounts/results/, and nothing of the main account's is read or written:

    state.json          cash, holdings, orders for the next open, every closed trade, the value at each close
    days/<date>.json    each session in full: what it filled, every result it looked at with its numbers, what it
                        decided and when

In the journal's folder, "Results account/" has the same as a page to read (PDF with "journal": {"pdf": true}) and
its closed trades as a CSV. The 08:42 mail has a section on it; it sends a mail of its own on an evening when it
bought, sold, has something to buy or sell, or something needs a look.

    python3 autopilot/run_day.py results          # whatever is due (what launchd runs)
    python3 autopilot/run_day.py results --show   # the account in plain words

Settings in autopilot.json: "results_account": {"enabled": true, "cash": 1000000, "mail": true}. Like the rest of the
autopilot it runs only while config.json says "broker": "paper" and "autopilot": true. Not financial advice.
"""

import argparse
import collections
import csv
import datetime
import gzip
import json
import math
import os
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autopilot_common as ac  # noqa: E402
import record  # noqa: E402

nc = ac.nc

DIR = os.path.join("accounts", "results")
JOURNAL_DIR = "Results account"        # in the journal's folder
JOB = "com.nse-autopilot-results"

# ---- the tested rules
UNIVERSE = 300
RANK_DAYS, RANK_MIN_DAYS = 126, 60
MIN_PRICE = 20.0
BEAT_NIFTY = 0.05
VOLUME_X = 2.0
VOLUME_DAYS, VOLUME_MIN_DAYS = 20, 15
MEETING_GAP_DAYS = 4
HOLD_SESSIONS = 60
SLOTS = 20
MIN_SLOT = 0.5
SLIPPAGE = 0.0015
INDEX = "NIFTYBEES"
# what the final test showed (Mar 2021 to Dec 2026), to set the paper trades against
TEST = {"won_pct": 62, "avg_pct": 6.1, "a_year": 23, "nifty_a_year": 11, "worst_fall": 23, "months_under_water": 18}

# ---- charges on a delivery (CNC) order at Zerodha, on top of nse_common's exchange, SEBI and GST rates
STT = 0.001                 # both sides
STAMP = 0.00015             # buys
DP_FEE = 15.34              # the depository's fee for a share sold, a day

# ---- how it runs
HISTORY = 160               # sessions read each evening
OPEN_FROM = "09:00"         # orders for a day's open have to be decided by the start of the pre-open
LATE_OPENS = 2              # a buy that has missed more opens than this is dropped
WAIT_UNTIL = "23:00"        # an evening list still missing by then: go on without it
MAIL_TRIES, MAIL_GAP_MIN = 6, 10
ERROR_GAP_MIN = 10          # after a crash: try again this much later, not every minute
COMING_DAYS = 21            # results dates shown ahead
SPLIT_FITS = (0.72, 1.4)    # a split is applied only when the price moved by about that much
JUMP = (0.62, 1.6)          # an overnight move outside this with nothing on NSE's list is a question, not a price
SERIES = ("EQ", "BE", "BZ")
COLUMNS = ("SYMBOL", "SERIES", "PREV_CLOSE", "OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE",
           "TTL_TRD_QNTY", "TURNOVER_LACS")
FUND_NAME = re.compile(r"\bETFS?\b|EXCHANGE TRADED|MUTUAL FUND|\bBEES\b|\bFUND\b", re.I)
FUND_SYMBOL = re.compile(r"BEES$|ETF|^LIQUID|^NIFTY|SENSEX|MOM\d|CASE$|IETF$")

Row = collections.namedtuple("Row", "series prev open high low close volume value")


class ResultsError(ac.AutopilotError):
    pass


def settings_of(settings):
    s = {"enabled": False, "cash": 1000000, "mail": True}
    s.update((settings or {}).get("results_account") or {})
    return s


def home_of(home):
    return os.path.join(home, DIR)


def load_state(home):
    return ac.read_json(os.path.join(home_of(home), "state.json"))


def date_of(iso):
    return datetime.date.fromisoformat(iso)


# ---------------------------------------------------------------- what the recorder saved

def read_day(path):
    """{symbol: Row} for the shares (series EQ, BE, BZ) in one of NSE's end-of-day files."""
    out = {}
    with gzip.open(path, "rt", encoding="utf-8", errors="replace", newline="") as fh:
        rd = csv.reader(fh)
        head = [h.strip() for h in next(rd, [])]
        try:
            ix = [head.index(c) for c in COLUMNS]
        except ValueError:
            raise ResultsError("%s is not NSE's end-of-day file" % path)
        for r in rd:
            if len(r) < len(head):
                continue
            sym, series = r[ix[0]].strip(), r[ix[1]].strip()
            if series not in SERIES or (sym in out and series != "EQ"):
                continue
            try:
                row = Row(series, *[float(r[k]) for k in ix[2:]])
            except ValueError:
                continue
            if row.open > 0 and row.close > 0:
                out[sym] = row
    return out


def saved_days(home, upto=None):
    idx = record.load_index(home, "bhavcopy")
    return [k for k in sorted(idx) if (not upto or k <= upto) and record.saved(home, "bhavcopy", k, idx)]


def follows(before, after):
    """Whether no session is missing between two of NSE's daily files: every share's previous close in the later one
    is then its close in the earlier one."""
    both = [s for s in after if s in before]
    return bool(both) and sum(abs(after[s].prev - before[s].close) < 0.005 for s in both) >= len(both) / 2.0


def listed(home, name, field, first, last):
    """([(date, row)], [dates no list covers]) from the recorder's lists of what is ahead (board meetings, corporate
    actions), for the dates first..last. Each date is read from the newest saved list that covers it, so a meeting or
    an ex-date that was moved counts once, on its final date."""
    idx = record.load_index(home, name)
    ranges = []
    for key in sorted(idx, reverse=True):
        m = re.search(r"from_date=(\d\d-\d\d-\d{4})&to_date=(\d\d-\d\d-\d{4})", str((idx[key] or {}).get("url")))
        if m and record.saved(home, name, key, idx):
            ranges.append((record.parse_nse_date(m.group(1)), record.parse_nse_date(m.group(2)), key))
    out, missing, lists = [], [], {}
    d = first
    while d <= last:
        key = next((k for a, b, k in ranges if a <= d <= b), None)
        if key is None:
            missing.append(d)
        else:
            if key not in lists:
                with gzip.open(record.file_of(home, name, key), "rt", encoding="utf-8") as fh:
                    doc = json.load(fh)
                by = lists[key] = collections.defaultdict(list)
                for row in (doc.get("data") or [] if isinstance(doc, dict) else doc):
                    by[record.parse_nse_date(row.get(field))].append(row)
            out += [(d, row) for row in lists[key].get(d, [])]
        d += datetime.timedelta(days=1)
    return out, missing


def results_meetings(home, first, last):
    """({symbol: {"date", "name"}}, dates no list covers): the board meetings dated first..last that take up results."""
    rows, missing = listed(home, "board_meetings", "bm_date", first, last)
    out = {}
    for d, r in rows:
        if "result" in ("%s %s" % (r.get("bm_purpose") or "", r.get("bm_desc") or "")).lower():
            sym = str(r.get("bm_symbol") or "").strip()
            out[sym] = {"date": d.isoformat(), "name": (r.get("sm_name") or "").strip() or None}
    return out, missing


def security_names(home, upto=None):
    """{symbol: the name on NSE's price-band list}, from the newest one saved: it tells funds from companies."""
    idx = record.load_index(home, "sec_list")
    keys = [k for k in sorted(idx) if record.saved(home, "sec_list", k, idx)]
    keys = [k for k in keys if not upto or k <= upto] or keys[:1]
    if not keys:
        return {}
    with gzip.open(record.file_of(home, "sec_list", keys[-1]), "rt", encoding="utf-8", errors="replace",
                   newline="") as fh:
        return {r[0].strip(): r[2].strip() for r in csv.reader(fh) if len(r) > 2 and r[1].strip() in SERIES}


# ---------------------------------------------------------------- corporate actions

NUM = r"(\d+(?:\.\d+)?)"


def read_action(subject, face=0.0):
    """What a line of NSE's corporate-action list does to a share: {"split": what the price is multiplied by (0.5 for
    a 1:1 bonus), "rights": (new, held, price) or None, "demerger": bool, "dividend": rupees a share}."""
    t = re.sub(r"(?<=\d),(?=\d)", "", (subject or "").lower())
    split = 1.0
    m = re.search(r"bonus[^0-9]*" + NUM + r"\s*:\s*" + NUM, t)
    if m and not re.search(r"ncrps|debent|preference", t):
        new, held = float(m.group(1)), float(m.group(2))
        if held > 0:
            split *= held / (new + held)
    if re.search(r"split|spl-|sub-?division|consolid", t):
        m = re.search(r"(?:from)?\s*r[se]\.?\s*" + NUM + r".{0,25}?to\s*r[se]\.?\s*" + NUM, t)
        if m and float(m.group(1)) > 0 and float(m.group(2)) > 0:
            split *= float(m.group(2)) / float(m.group(1))
    rights = None
    m = re.search(r"rights[^0-9]*" + NUM + r"\s*:\s*" + NUM + r".{0,12}?prem\w*\s*(?:r[se]\.?)?\s*" + NUM, t)
    if m and float(m.group(2)) > 0:
        rights = (float(m.group(1)), float(m.group(2)), float(m.group(3)) + (face or 0.0))
    demerger = bool(re.search(r"demerg|arrangement|spin", t)) and "ncrps" not in t
    dividend = 0.0
    if "div" in t and not demerger:
        part = t.split("rights")[0].split("split")[0].split("bonus")[0]
        dividend = sum(float(x) for x in re.findall(r"r[se]\.?\s*" + NUM + r"(?!\s*to)", part))
        if not dividend:
            dividend = sum(float(x) / 100.0 * (face or 0.0) for x in re.findall(NUM + r"\s*%", t))
    return {"split": split, "rights": rights, "demerger": demerger, "dividend": round(dividend, 4)}


def corporate_actions(home, first, last):
    """[{"symbol", "ex", "subject", "split", "rights", "demerger", "dividend"}] for the shares, ex-dates first..last."""
    rows, _missing = listed(home, "corp_actions", "exDate", first, last)
    out, seen = [], set()
    for d, r in rows:
        sym, subject = str(r.get("symbol") or "").strip(), str(r.get("subject") or "").strip()
        if str(r.get("series") or "EQ").strip() not in SERIES or (sym, d, subject) in seen:
            continue
        seen.add((sym, d, subject))
        try:
            face = float(r.get("faceVal") or 0)
        except ValueError:
            face = 0.0
        a = read_action(subject, face)
        if a["split"] != 1 or a["rights"] or a["demerger"] or a["dividend"]:
            out.append(dict(a, symbol=sym, ex=d.isoformat(), subject=subject))
    return out


# ---------------------------------------------------------------- prices

class Prices(object):
    """NSE's end-of-day files, oldest first, and what is worked out from them. A day is its index in `days`."""

    def __init__(self, days, rows, names=None, actions=None):
        self.days, self.rows, self.names, self.actions = list(days), list(rows), names or {}, actions or []
        self.index = {d: i for i, d in enumerate(self.days)}
        self.renamed = self._renames()                    # {new symbol: (old symbol, the new one's first day)}
        self.newer = {old: (new, i) for new, (old, i) in self.renamed.items()}

    def _renames(self):
        """A share that changed its symbol: the old one stops trading and, within 10 days, exactly one symbol trades
        for the first time with a previous close equal to the old one's last close, to the paisa."""
        first, last = {}, {}
        for i, rows in enumerate(self.rows):
            for s in rows:
                first.setdefault(s, i)
                last[s] = i
        started = collections.defaultdict(list)
        for s, i in first.items():
            if i > 0:
                started[round(self.rows[i][s].prev, 2)].append((s, i))
        out = {}
        for old, k in last.items():
            if k == len(self.rows) - 1:
                continue
            close = self.rows[k][old].close
            hits = [(s, i) for s, i in started.get(round(close, 2), [])
                    if i > k and (date_of(self.days[i]) - date_of(self.days[k])).days <= 10
                    and 0.7 < self.rows[i][s].close / close < 1.4]
            if len(hits) == 1:
                out[hits[0][0]] = (old, hits[0][1])
        return out

    def current(self, sym, i):
        """The symbol a share trades under on day i."""
        for _ in range(8):
            new, day = self.newer.get(sym, (None, None))
            if new is None or day > i:
                break
            sym = new
        return sym

    def row(self, sym, i):
        """The share's Row on day i (its old symbol before a change of symbol), or None when it did not trade."""
        for _ in range(8):
            old, day = self.renamed.get(sym, (None, None))
            if old is None or i >= day:
                break
            sym = old
        return self.rows[i].get(sym) if 0 <= i < len(self.rows) else None

    def last_day(self, sym, i):
        """The last day up to i on which it traded, or None."""
        while i >= 0:
            if self.row(sym, i):
                return i
            i -= 1
        return None

    def is_fund(self, sym):
        name = self.names.get(sym)
        return bool(FUND_NAME.search(name) if name else FUND_SYMBOL.search(sym))

    def rank(self, i):
        """{symbol: 1 for the most traded company on day i, 2, ...}: the median value traded a day over the last
        RANK_DAYS sessions, a day without a trade counting as 0."""
        span = range(max(0, i - RANK_DAYS + 1), i + 1)
        med = {}
        for sym, r in self.rows[i].items():
            if r.series != "EQ" or self.is_fund(sym):
                continue
            values = []
            for j in span:
                x = self.row(sym, j)
                values.append(x.value if x else 0.0)
            m = statistics.median(values)
            if m > 0:
                med[sym] = m
        return {s: n for n, s in enumerate(sorted(med, key=lambda s: (-med[s], s)), 1)}

    def change(self, sym, k, i):
        """What NSE's corporate-action list did to a share between the close of day k and the open of day i, two days
        it traded: {"split": what the price is multiplied by, "given": the part of the old price handed out as
        something else (rights, a demerged business), "dividend": rupees a share, "why": [...], "doubts": [...]}.
        A split the price does not show is not applied, and a jump nothing explains is a doubt."""
        was, now = self.row(sym, k).close, self.row(sym, i)
        names = {sym}
        while sym in self.renamed:
            sym = self.renamed[sym][0]
            names.add(sym)
        acts = [a for a in self.actions if a["symbol"] in names and self.days[k] < a["ex"] <= self.days[i]]
        out = {"split": 1.0, "given": 0.0, "dividend": 0.0, "why": [], "doubts": []}
        jump = now.open / was
        split = 1.0
        for f in {a["split"] for a in acts}:
            split *= f
        if split != 1.0:
            words = "; ".join(a["subject"] for a in acts if a["split"] != 1.0)
            if SPLIT_FITS[0] < jump / split < SPLIT_FITS[1]:
                out["split"] = split
                out["why"].append(words)
            else:
                out["doubts"].append("NSE lists \"%s\" but the price did not move by that much, so it was not applied"
                                     % words)
        kept = 1.0
        for a in acts:
            if a["rights"] and split == 1.0:
                new, held, price = a["rights"]
                q = (held * was + new * price) / ((new + held) * was)
                if 0.4 < q < 1:
                    kept *= q
                    out["why"].append(a["subject"])
        if any(a["demerger"] for a in acts) and split == 1.0:
            at_close = now.close / was
            fall = at_close if jump > JUMP[0] > at_close else jump
            if fall < 0.97:
                kept *= fall
                out["why"].append("; ".join(a["subject"] for a in acts if a["demerger"]))
        out["given"] = 1.0 - kept
        dividend = sum(a["dividend"] for a in acts)
        if dividend:
            if dividend < 0.25 * was:
                out["dividend"] = dividend
                out["why"].append("; ".join(a["subject"] for a in acts if a["dividend"]))
            else:
                out["doubts"].append("a dividend of %s a share looks wrong and was not counted" % nc.inr(dividend, 2))
        left = jump / (out["split"] * kept)
        if not JUMP[0] <= left <= JUMP[1]:
            out["doubts"].append("it opened at %s after a close of %s, with nothing on NSE's list to explain it"
                                 % (nc.inr(now.open, 2), nc.inr(was, 2)))
        return out

    def reaction(self, sym, i):
        """How a share took its results, over days i-1 and i: {"rise", "nifty", "beat", "volume_x", "close",
        "doubts"}, or None when it did not trade today or has too little history."""
        def rise(s):
            """(close to close over the two days, adjusted; doubts)"""
            k = self.last_day(s, i - 2)
            if k is None or not self.row(s, i):
                return None, []
            f, j, doubts = 1.0, k, []
            for t in range(k + 1, i + 1):
                if self.row(s, t):
                    ch = self.change(s, j, t)
                    f *= ch["split"] * (1.0 - ch["given"])
                    doubts += ch["doubts"]
                    j = t
            return self.row(s, i).close / (self.row(s, k).close * f) - 1.0, doubts

        up, doubts = rise(sym)
        nifty, _ = rise(INDEX)
        if up is None or nifty is None:
            return None
        # volumes in today's shares: walking back, every split makes the older ones bigger
        volume, units, after = {}, 1.0, i
        for t in range(i, i - 2 - VOLUME_DAYS, -1):
            r = self.row(sym, t) if t >= 0 else None
            if not r:
                continue
            if t < after:
                ch = self.change(sym, t, after)
                units *= ch["split"]
                if after <= i - 2:
                    doubts += ch["doubts"]
                after = t
            volume[t] = r.volume / units
        usual = [v for t, v in volume.items() if t <= i - 2]
        if len(usual) < VOLUME_MIN_DAYS or not sum(usual):
            return None
        busiest = max(volume.get(i, 0.0), volume.get(i - 1, 0.0))
        return {"rise": up, "nifty": nifty, "beat": up - nifty, "volume_x": busiest / (sum(usual) / len(usual)),
                "close": self.row(sym, i).close, "doubts": doubts}


def load_prices(home, upto):
    days = saved_days(home, upto)[-HISTORY:]
    if not days:
        raise ResultsError("no end-of-day files in %s: is the NSE recorder on?" % record.folder_of(home, "bhavcopy"))
    rows = [read_day(record.file_of(home, "bhavcopy", d)) for d in days]
    actions = corporate_actions(home, date_of(days[max(0, len(days) - VOLUME_DAYS - 12)]), date_of(days[-1]))
    return Prices(days, rows, security_names(home, upto), actions)


# ---------------------------------------------------------------- money

def charges(side, qty, price, cfg=None):
    """Zerodha's charges on one delivery order: no brokerage; STT on both sides, stamp duty on a buy, the exchange,
    SEBI and investor-protection fees with GST, and the depository's fee on a sale."""
    r = nc.charge_rates(cfg)
    v = qty * price
    fees = v * (r["exchange_pct"] / 100.0 + (r["sebi_per_crore"] + r["ipft_per_crore"]) / 1e7)
    return round(v * STT + fees * (1 + r["gst_pct"] / 100.0) + (v * STAMP if side == "buy" else DP_FEE), 2)


def new_account(cash):
    return {"version": 1, "opened": None, "start_cash": float(cash), "cash": float(cash), "value": float(cash),
            "session": None, "n": 0, "index": 100.0, "positions": [], "orders": [], "closed": [], "days": [],
            "coming": []}


def held_value(st):
    return sum(p["qty"] * p["close"] for p in st["positions"])


# ---------------------------------------------------------------- one session

def opens_at(day):
    """When a day's orders have to be in, naive UTC."""
    return nc.to_utc(datetime.datetime.combine(date_of(day), nc.parse_hhmm(OPEN_FROM)))


def parse_utc(stamp):
    return datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")


def follow_symbols(st, px, i, rec):
    for x in st["positions"] + st["orders"]:
        new = px.current(x["symbol"], i)
        if new != x["symbol"]:
            rec["alerts"].append("%s now trades as %s." % (x["symbol"], new))
            x["symbol"] = new


def corporate(st, px, i, rec):
    """Splits, bonuses, dividends, rights and demergers on what is held since an earlier close, and the size of the
    buys waiting for this open."""
    for p in st["positions"]:
        sym, now = p["symbol"], px.row(p["symbol"], i)
        k = px.last_day(sym, i - 1)
        if not now or k is None:
            continue
        ch, was = px.change(sym, k, i), px.row(sym, k).close
        why = "; ".join(ch["why"])
        for d in ch["doubts"]:
            rec["alerts"].append("%s: %s." % (sym, d))
        if ch["dividend"]:
            got = round(p["qty"] * ch["dividend"], 2)
            st["cash"] += got
            p["income"] = round(p["income"] + got, 2)
            rec["notes"].append("%s paid %s in dividends (%s a share)." % (sym, nc.inr(got, 0),
                                                                          nc.inr(ch["dividend"], 2)))
        if ch["given"]:
            got = round(p["qty"] * was * ch["given"], 2)
            st["cash"] += got
            p["income"] = round(p["income"] + got, 2)
            rec["alerts"].append("%s: rights or a demerged business (%s). Counted as %s in cash, what the price fall "
                                 "says it is worth." % (sym, why, nc.inr(got, 0)))
        if ch["split"] != 1.0:
            exact = p["qty"] / ch["split"]
            whole = int(math.floor(exact + 1e-6))
            part = round((exact - whole) * now.open, 2) if exact - whole > 1e-6 else 0.0
            st["cash"] += part
            rec["notes"].append("%s: %s. %d shares became %d%s." % (
                sym, why, p["qty"], whole, " and %s for the fraction" % nc.inr(part, 2) if part else ""))
            p.update(qty=whole, price=p["price"] * ch["split"], income=round(p["income"] + part, 2))
    for o in st["orders"]:
        now, k = px.row(o["symbol"], i), px.last_day(o["symbol"], i - 1)
        if o["side"] == "buy" and now and k is not None:
            ch = px.change(o["symbol"], k, i)
            if ch["split"] != 1.0:
                o.update(qty=int(math.floor(o["qty"] / ch["split"] + 1e-6)), close=o["close"] * ch["split"])


def fill(st, px, i, index_open, rec, cfg=None):
    """The orders decided before this open, at the official opening price with slippage: sales first, then buys, the
    strongest first."""
    day = px.days[i]
    waiting = []

    def in_time(o):
        if parse_utc(o["decided_at"]) < opens_at(day):
            return True
        o["late"] = o.get("late", 0) + 1
        return False

    def drop(o, why):
        rec["dropped"].append({"symbol": o["symbol"], "name": o.get("name"), "why": why})

    for o in [o for o in st["orders"] if o["side"] == "sell"]:
        p = next((p for p in st["positions"] if p["symbol"] == o["symbol"]), None)
        r = px.row(o["symbol"], i)
        if p is None:
            continue
        if not in_time(o):
            waiting.append(o)
            continue
        if not r or (r.high == r.low and r.close < r.prev):
            rec["alerts"].append("%s could not be sold (%s): it is tried again at the next open."
                                % (o["symbol"], "locked at its lower limit all day" if r else "it did not trade"))
            waiting.append(o)
            continue
        price = round(r.open * (1 - SLIPPAGE), 2)
        fee = charges("sell", p["qty"], price, cfg)
        got = round(p["qty"] * price - fee, 2)
        net = round(got + p["income"] - p["cost"], 2)
        st["cash"] += got
        t = {"symbol": p["symbol"], "name": p.get("name"), "qty": p["qty"], "bought": p["bought"], "sold": day,
             "sessions": st["n"] - p["n"], "buy_price": round(p["price"], 2), "sell_price": price, "cost": p["cost"],
             "charges": round(p["charges"] + fee, 2), "income": p["income"], "net": net,
             "net_pct": round(100.0 * net / p["cost"], 2),
             "nifty_pct": round(100.0 * (index_open / p["index"] - 1), 2), "signal": p["signal"]}
        st["positions"].remove(p)
        st["closed"].append(t)
        rec["sold"].append(t)
    for o in [o for o in st["orders"] if o["side"] == "buy"]:
        r = px.row(o["symbol"], i)
        if not in_time(o):
            if o["late"] > LATE_OPENS:
                drop(o, "decided too late: it had missed %d opens" % o["late"])
            else:
                waiting.append(o)
            continue
        if not r:
            drop(o, "it did not trade")
            continue
        if r.high == r.low and r.close > r.prev:
            drop(o, "locked at its upper limit all day, so there was nobody to buy from")
            continue
        if len(st["positions"]) >= SLOTS:
            drop(o, "no free slot after all: a sale did not go through")
            continue
        price = round(r.open * (1 + SLIPPAGE), 2)
        qty = o["qty"]
        while qty > 0 and qty * price + charges("buy", qty, price, cfg) > st["cash"]:
            qty = min(qty - 1, int(st["cash"] / (price * 1.0013)))
        if qty <= 0 or (qty < o["qty"] and qty * price < MIN_SLOT * o["slot"]):
            drop(o, "not enough free cash")
            continue
        fee = charges("buy", qty, price, cfg)
        cost = round(qty * price + fee, 2)
        st["cash"] -= cost
        p = {"symbol": o["symbol"], "name": o.get("name"), "qty": qty, "bought": day, "n": st["n"], "price": price,
             "cost": cost, "charges": fee, "income": 0.0, "close": r.close, "index": index_open, "signal": o["signal"]}
        st["positions"].append(p)
        rec["bought"].append(dict(p))
    st["orders"] = waiting


def decide(st, px, i, meetings, now, rec):
    """Orders for the next open: a sale for every share that will have been held HOLD_SESSIONS by then, and a buy for
    every strong result there is a slot and cash for."""
    selling = {o["symbol"] for o in st["orders"] if o["side"] == "sell"}
    stamp = nc.utc_iso(now)
    cash = st["cash"]
    for p in st["positions"]:
        if p["symbol"] not in selling and st["n"] + 1 - p["n"] >= HOLD_SESSIONS:
            st["orders"].append({"side": "sell", "symbol": p["symbol"], "name": p.get("name"), "qty": p["qty"],
                                 "decided_at": stamp, "session": px.days[i],
                                 "why": "held for %d trading days" % HOLD_SESSIONS})
            selling.add(p["symbol"])
    for p in st["positions"]:
        if p["symbol"] in selling:
            cash += p["qty"] * p["close"] * (1 - SLIPPAGE - 0.0012)
    staying = {p["symbol"] for p in st["positions"]} - selling
    buying = {o["symbol"]: o for o in st["orders"] if o["side"] == "buy"}
    cash -= sum(o["qty"] * o["close"] for o in buying.values())
    if i + 1 < RANK_MIN_DAYS:
        rec["notes"].append("It needs %d saved sessions to know the most traded companies and has %d, so it buys "
                            "nothing yet." % (RANK_MIN_DAYS, i + 1))
        return
    rank = px.rank(i)
    for old, m in sorted(meetings.items()):
        sym = px.current(old, i)
        if rank.get(sym, UNIVERSE + 1) > UNIVERSE:
            continue
        x = px.reaction(sym, i)
        if x is None:
            continue
        rec["seen"].append({"symbol": sym, "name": m.get("name"), "results_on": m["date"], "rank": rank[sym],
                            "close": x["close"], "rise_pct": round(100 * x["rise"], 2),
                            "nifty_pct": round(100 * x["nifty"], 2), "beat_pts": round(100 * x["beat"], 2),
                            "volume_x": round(x["volume_x"], 2), "doubts": x["doubts"],
                            "strong": bool(x["beat"] >= BEAT_NIFTY and x["volume_x"] >= VOLUME_X
                                           and x["close"] > MIN_PRICE)})
    rec["seen"].sort(key=lambda s: -s["beat_pts"])
    slot = st["value"] / SLOTS
    for s in rec["seen"]:
        if not s["strong"]:
            continue
        budget = min(slot, cash)
        qty = int(budget // s["close"])
        if s["symbol"] in staying:
            s["decision"] = "already held"
        elif s["symbol"] in buying:
            s["decision"] = "already being bought"
        elif s["doubts"]:
            s["decision"] = "left out, its price needs a look: %s" % "; ".join(s["doubts"])
            rec["alerts"].append("%s was left out: %s." % (s["symbol"], "; ".join(s["doubts"])))
        elif len(staying) + len(buying) >= SLOTS:
            s["decision"] = "no free slot"
        elif budget <= MIN_SLOT * slot:
            s["decision"] = "not enough free cash"
        elif qty < 1:
            s["decision"] = "one share costs more than a slot"
        else:
            s["decision"] = "buy at the next open"
            o = {"side": "buy", "symbol": s["symbol"], "name": s["name"], "qty": qty, "close": s["close"],
                 "slot": round(slot, 2), "decided_at": stamp, "session": px.days[i],
                 "signal": {k: s[k] for k in ("results_on", "rise_pct", "nifty_pct", "beat_pts", "volume_x", "rank")}}
            o["signal"]["window"] = [px.days[i - 1], px.days[i]]
            st["orders"].append(o)
            buying[s["symbol"]] = o
            cash -= qty * s["close"]


def session(st, px, i, meetings, now, cfg=None):
    """Work on day i of the prices; changes st and returns the day's record."""
    day = px.days[i]
    rec = {"date": day, "worked_at": nc.utc_iso(now), "alerts": [], "notes": [], "bought": [], "sold": [],
           "dropped": [], "seen": [], "orders": []}
    st["n"] += 1
    st["opened"] = st["opened"] or day
    if st["session"] and i > 0 and not follows(px.rows[i - 1], px.rows[i]):
        rec["notes"].append("There was a session before %s with no saved file (a special one, such as Diwali's, or a "
                            "failed download); the account skipped it." % day_words(day))
    k, r = px.last_day(INDEX, i - 1), px.row(INDEX, i)
    index_open = index_close = st["index"]
    if st["session"] and k is not None and r:
        base = px.row(INDEX, k).close * px.change(INDEX, k, i)["split"]
        index_open, index_close = st["index"] * r.open / base, st["index"] * r.close / base
    if not r:
        rec["alerts"].append("NSE's file has no %s that day, so no result could be measured against the Nifty." % INDEX)
    follow_symbols(st, px, i, rec)
    corporate(st, px, i, rec)
    fill(st, px, i, index_open, rec, cfg)
    for p in st["positions"]:
        r = px.row(p["symbol"], i)
        if r:
            p["close"], p["missing"] = r.close, 0
        else:
            p["missing"] = p.get("missing", 0) + 1
            if p["missing"] in (1, 5, 20):
                rec["alerts"].append("%s has not traded for %d session%s; it is valued at its last price."
                                     % (p["symbol"], p["missing"], "" if p["missing"] == 1 else "s"))
    st["index"] = index_close
    st["cash"] = round(st["cash"], 2)
    st["value"] = round(st["cash"] + held_value(st), 2)
    decide(st, px, i, meetings, now, rec)
    st["session"] = day
    st["days"].append({"date": day, "value": st["value"], "cash": st["cash"], "held": len(st["positions"]),
                       "nifty": round(index_close, 4)})
    rec.update(orders=[dict(o) for o in st["orders"]], value=st["value"], cash=st["cash"], held=len(st["positions"]))
    return rec


# ---------------------------------------------------------------- when to work

def ready(home, day, last, now):
    """Whether `day` can be worked on: the evening's lists are saved, and no session is missing between it and the
    last one worked on. After 23:00 that evening it goes on without them, to be in time for the next open."""
    limit = nc.to_utc(datetime.datetime.combine(date_of(day), nc.parse_hhmm(WAIT_UNTIL)))
    if now >= limit:
        return True
    if not all(record.saved(home, n, day) for n in ("board_meetings", "corp_actions", "sec_list")):
        return False
    return not last or follows(read_day(record.file_of(home, "bhavcopy", last)),
                               read_day(record.file_of(home, "bhavcopy", day)))


def next_day(home, st, now):
    """The next saved session to work on, or None. A new account starts from the latest one."""
    days = saved_days(home, nc.to_ist(now).date().isoformat())
    todo = [d for d in days if d > st["session"]] if st.get("session") else days[-1:]
    return todo[0] if todo and ready(home, todo[0], st.get("session"), now) else None


def coming_results(home, px, i):
    """[{"date", "symbol", "name"}]: the results dates ahead among the 300 most traded, for the mails."""
    if i + 1 < RANK_MIN_DAYS:
        return []
    first = date_of(px.days[i])
    meet, _ = results_meetings(home, first, first + datetime.timedelta(days=COMING_DAYS))
    rank = px.rank(i)
    out = [{"date": m["date"], "symbol": s, "name": m.get("name")} for s, m in meet.items()
           if rank.get(px.current(s, i), UNIVERSE + 1) <= UNIVERSE]
    return sorted(out, key=lambda x: (x["date"], x["symbol"]))


def work(home, st, day, now, cfg=None):
    """One session from the recorder's files: (the day's record). Changes st, writes nothing."""
    px = load_prices(home, day)
    i = px.index[day]
    meetings = {}
    missing = []
    if i >= 2:
        last = date_of(px.days[i - 1])
        first = max(date_of(px.days[i - 2]) + datetime.timedelta(days=1),
                    last - datetime.timedelta(days=MEETING_GAP_DAYS))
        meetings, missing = results_meetings(home, first, last)
    rec = session(st, px, i, meetings, now, cfg)
    if missing:
        rec["alerts"].append("No saved list of board meetings covers %s, so results of that day were not seen."
                             % ", ".join(d.isoformat() for d in missing))
    st["coming"] = coming_results(home, px, i)
    return rec


def run(home, settings, cfg, now, sender=None, show=print):
    """Whatever is due. Returns the records of the sessions it worked on."""
    s = settings_of(settings)
    if not s["enabled"] or ac.guard(cfg):
        return []
    folder = home_of(home)
    st = load_state(home) or new_account(s["cash"])
    done = []
    while True:
        day = next_day(home, st, now)
        if not day:
            break
        rec = work(home, st, day, now, cfg)
        busy = bool(rec["bought"] or rec["sold"] or rec["dropped"] or rec["orders"] or rec["alerts"])
        if busy and s["mail"]:
            st["mail"] = {"sessions": ((st.get("mail") or {}).get("sessions") or []) + [day], "tries": 0}
        ac.write_json(os.path.join(folder, "days", "%s.json" % day), rec)
        ac.write_json(os.path.join(folder, "state.json"), st)
        done.append(rec)
        show("results account, %s: %d bought, %d sold, %d results looked at, %d orders for the next open, value %s" % (
            day, len(rec["bought"]), len(rec["sold"]), len(rec["seen"]), len(rec["orders"]), nc.inr(st["value"], 0)))
    if done:
        for e in write_pages(home, settings, st, cfg):
            show("results account: %s" % e)
    post(home, settings, st, cfg, now, sender, show)
    return done


def post(home, settings, st, cfg, now, sender=None, show=print):
    """Send the mail that is waiting, if any; a failed one is tried again every 10 minutes, 6 times at most."""
    m = st.get("mail")
    if not m or m["tries"] >= MAIL_TRIES:
        return
    if m.get("last") and (now - parse_utc(m["last"])).total_seconds() < MAIL_GAP_MIN * 60 - 5:
        return
    recs = [ac.read_json(os.path.join(home_of(home), "days", "%s.json" % d)) for d in m["sessions"]]
    recs = [r for r in recs if r]
    if not recs:
        return
    rec = together(recs)
    if sender is None:
        import progress
        pm = progress.cfg_of(settings)

        def sender(subject, text):
            return progress.send(settings, pm, subject, text)
    ok, why = sender(subject_of(st, rec), mail_text(home, st, rec, cfg))
    m.update(tries=m["tries"] + 1, last=nc.utc_iso(now))
    st["mail"] = None if ok else m
    ac.write_json(os.path.join(home_of(home), "state.json"), st)
    show("results account mail for %s: %s" % (rec["date"], why if ok else "FAILED: %s" % why))


# ---------------------------------------------------------------- words

def day_words(iso, year=False):
    d = date_of(iso)
    return "%s %d %s" % (d.strftime("%a"), d.day, d.strftime("%b %Y" if year else "%b"))


def signed(x):
    return ("+" if x > 0 else "") + nc.inr(x, 0)


def pct(x):
    x = round(x, 1)
    return "%+.1f%%" % x if x else "0.0%"


def label(x):
    """"TCS (Tata Consultancy Services)"."""
    name = re.sub(r"\s+(Limited|Ltd\.?)$", "", x.get("name") or "", flags=re.I)
    return "%s (%s)" % (x["symbol"], name) if name else x["symbol"]


def why_words(sig):
    """Why a share was bought, in one sentence."""
    a, b = sig["window"]
    return "Results on %s. Over %s and %s it %s %.1f%%, %.1f points more than the Nifty, on %.1fx its usual volume." % (
        day_words(sig["results_on"]), day_words(a), day_words(b), "rose" if sig["rise_pct"] >= 0 else "fell",
        abs(sig["rise_pct"]), sig["beat_pts"], sig["volume_x"])


def next_open(home, st, cfg):
    hol, _years = nc.load_holidays(cfg, os.path.join(home, "state"))
    return nc.next_trading_day(date_of(st["session"]), hol, cfg).isoformat()


def nifty_pct(st):
    """The Nifty fund since the account opened (its level starts at 100)."""
    return st["index"] - 100.0


def money_line(st, lead="Worth"):
    if st["n"] <= 1:
        return "%s %s, what it started with." % (lead, nc.inr(st["value"], 0))
    gain = st["value"] - st["start_cash"]
    return "%s %s: %s (%s) since %s. The Nifty fund over the same days: %s." % (
        lead, nc.inr(st["value"], 0), signed(gain), pct(100 * gain / st["start_cash"]),
        day_words(st["opened"], True), pct(nifty_pct(st)))


def holding_line(st):
    n = len(st["positions"])
    return "It holds %s (%d at most) and %s in cash." % (
        "%d compan%s" % (n, "y" if n == 1 else "ies") if n else "no shares", SLOTS, nc.inr(st["cash"], 0))


def order_lines(st):
    buys = [o for o in st["orders"] if o["side"] == "buy"]
    sells = [o for o in st["orders"] if o["side"] == "sell"]
    out = ["  Sell %s: %d shares, %s." % (label(o), o["qty"], o["why"]) for o in sells]
    out += ["  Buy %s: %d shares, about %s. %s" % (label(o), o["qty"], nc.inr(o["qty"] * o["close"], 0),
                                                 why_words(o["signal"])) for o in buys]
    return out


def coming_line(st, today, most=6):
    ahead = [c for c in st.get("coming") or [] if c["date"] >= today]
    if not ahead:
        return "None of the %d companies it watches has a results date in the next three weeks yet." % UNIVERSE
    words = ", ".join("%s %s" % (c["symbol"], day_words(c["date"])) for c in ahead[:most])
    return "Next results it will look at: %s%s." % (words, " and %d more" % (len(ahead) - most)
                                                   if len(ahead) > most else "")


def together(recs):
    """One mail for several sessions (a Mac that was off, a mail that failed the evening before): what happened on any
    of them, and the orders as they stand after the last."""
    out = dict(recs[-1], since=recs[0]["date"] if len(recs) > 1 else None)
    for k in ("bought", "sold", "dropped", "alerts", "notes", "seen"):
        out[k] = [x for r in recs for x in r[k]]
    return out


def subject_of(st, rec):
    bits = []
    for word, n in (("bought", len(rec["bought"])), ("sold", len(rec["sold"])),
                    ("to buy", sum(o["side"] == "buy" for o in rec["orders"])),
                    ("to sell", sum(o["side"] == "sell" for o in rec["orders"]))):
        if n:
            bits.append("%d %s" % (n, word) if word.startswith("to ") else "%s %d" % (word, n))
    gain = st["value"] / st["start_cash"] - 1
    return "[PAPER] Results account, %s: %s; %s (%s)" % (
        day_words(rec["date"]), ", ".join(bits) or "worth a look", nc.inr(st["value"], 0), pct(100 * gain))


def mail_text(home, st, rec, cfg=None):
    when = "SINCE %s" % day_words(rec["since"]).upper() if rec.get("since") else "TODAY"
    L = ["The results account (the second paper account), %s" % day_words(rec["date"], True), "", money_line(st),
         holding_line(st), ""]
    orders = order_lines(st)
    if orders:
        L += ["AT THE NEXT OPEN, %s" % day_words(next_open(home, st, cfg))] + orders + [""]
    if rec["bought"]:
        L.append("BOUGHT " + when)
        L += ["  %s: %d shares at %s, %s with charges." % (label(p), p["qty"], nc.inr(p["price"], 2),
                                                         nc.inr(p["cost"], 0)) for p in rec["bought"]] + [""]
    if rec["sold"]:
        L.append("SOLD " + when)
        L += ["  %s: %s (%s) after charges, held %d trading days. The Nifty fund over the same days: %s." % (
            label(t), signed(t["net"]), pct(t["net_pct"]), t["sessions"], pct(t["nifty_pct"])) for t in rec["sold"]]
        L.append("")
    if rec["dropped"]:
        L += ["NOT BOUGHT AFTER ALL"] + ["  %s: %s." % (label(d), d["why"]) for d in rec["dropped"]] + [""]
    left = [s for s in rec["seen"] if s["strong"] and s.get("decision") != "buy at the next open"]
    if left:
        L += ["STRONG RESULTS IT DID NOT BUY"] + ["  %s beat the Nifty by %.1f points: %s." % (
            label(s), s["beat_pts"], s["decision"]) for s in left] + [""]
    if rec["alerts"]:
        L += ["WORTH A LOOK"] + ["  " + n for n in rec["alerts"]] + [""]
    if rec["notes"]:
        L += ["ALSO"] + ["  " + n for n in rec["notes"]] + [""]
    L.append("It buys companies that jump on strong results and sells them %d trading days later. Paper only: no "
             "broker, no real money. Before tax. Not financial advice." % HOLD_SESSIONS)
    return "\n".join(L)


def morning_lines(home, settings, cfg, now):
    """The account's section in the 08:42 mail; [] when it is off."""
    s = settings_of(settings)
    if not s["enabled"]:
        return []
    out = ["RESULTS ACCOUNT (the second paper account: buys strong results, holds %d trading days)" % HOLD_SESSIONS]
    st = load_state(home)
    if not st or not st.get("session"):
        return out + ["!! It has not started yet: its job (%s) may not be running." % JOB]
    today = nc.to_ist(now).date().isoformat()
    hol, _years = nc.load_holidays(cfg, os.path.join(home, "state"))
    behind = [d for d in saved_days(home, today) if d > st["session"]]
    expected = record.prev_session(date_of(today), hol, cfg).isoformat()
    if behind:
        err = ac.read_json(os.path.join(home_of(home), "error.json")) or {}
        out.append("!! It has not worked on %s yet%s." % (day_words(behind[0]), ": " + err["error"]
                                                         if err.get("error") else ""))
    elif expected > st["session"]:
        out.append("!! NSE's file for %s is not saved yet, so it has no orders from that day." % day_words(expected))
    out.append(money_line(st, "At the close of %s it was worth" % day_words(st["session"])))
    orders = order_lines(st)
    when = nc.next_trading_day(date_of(today), hol, cfg, include_today=True).isoformat()
    when = "today's open" if when == today else "the next open, %s" % day_words(when)
    out.append(holding_line(st) + (" At %s:" % when if orders else " Nothing to buy or sell at %s." % when))
    out += orders
    out.append(coming_line(st, today))
    return out


# ---------------------------------------------------------------- the page in the journal's folder

TRADE_COLS = ["symbol", "name", "bought", "sold", "sessions", "qty", "buy_price", "sell_price", "cost", "charges",
              "income", "net", "net_pct", "nifty_pct", "results_on", "beat_pts", "volume_x"]


def page(home, st, cfg=None):
    """The account as one page of Markdown."""
    L = ["# The results account (paper)", "",
         "The second paper account. It buys companies whose shares jump on strong results and sells them %d trading "
         "days later. No broker and no real money." % HOLD_SESSIONS, "",
         "## At the close of %s" % day_words(st["session"], True), "", money_line(st), "", holding_line(st), ""]
    orders = order_lines(st)
    L += ["## At the next open, %s" % day_words(next_open(home, st, cfg)), ""]
    L += ["- " + o.strip() for o in orders] if orders else ["Nothing to buy or sell."]
    L += ["", coming_line(st, st["session"], 12), ""]
    if st["positions"]:
        L += ["## Shares it holds", "", "| Share | Bought | Shares | Paid | Now | Result | In % | Nifty fund | Days held |",
              "|---|---|---|---|---|---|---|---|---|"]
        for p in sorted(st["positions"], key=lambda p: p["cost"] - p["income"] - p["qty"] * p["close"]):
            net = p["qty"] * p["close"] + p["income"] - p["cost"]
            L.append("| %s | %s | %d | %s | %s | %s | %s | %s | %d of %d |" % (
                p["symbol"], day_words(p["bought"]), p["qty"], nc.inr(p["price"], 2), nc.inr(p["close"], 2),
                signed(net), pct(100 * net / p["cost"]), pct(100 * (st["index"] / p["index"] - 1)),
                st["n"] - p["n"], HOLD_SESSIONS))
        L += ["", "Why it bought each one:", ""]
        L += ["- **%s**: %s" % (label(p), why_words(p["signal"])) for p in st["positions"]]
        L.append("")
    closed = st["closed"]
    L += ["## Trades it has finished", ""]
    if closed:
        n, won = len(closed), sum(t["net"] > 0 for t in closed)
        avg = sum(t["net_pct"] for t in closed) / n
        L += ["%d finished, %d made money (%.0f%%). Average %s a trade after charges, against %s for the Nifty fund "
              "over the same days. In the test %d%% made money and the average was +%.1f%%." % (
                  n, won, 100.0 * won / n, pct(avg), pct(sum(t["nifty_pct"] for t in closed) / n), TEST["won_pct"],
                  TEST["avg_pct"]), "",
              "| Share | Bought | Sold | Result | In % | Nifty fund | Why it bought it |", "|---|---|---|---|---|---|---|"]
        L += ["| %s | %s | %s | %s | %s | %s | %s |" % (
            t["symbol"], day_words(t["bought"], True), day_words(t["sold"], True), signed(t["net"]),
            pct(t["net_pct"]), pct(t["nifty_pct"]), why_words(t["signal"])) for t in reversed(closed)]
    else:
        L.append("None yet. The first sale comes %d trading days after the first buy." % HOLD_SESSIONS)
    L += ["", "## How it works", "",
          "- It watches the %d most traded companies on NSE that cost more than ₹%d a share." % (UNIVERSE, MIN_PRICE),
          "- Results count as strong when, over the day of the board meeting and the day after, the share beat the "
          "Nifty by %d points or more and traded at least %gx its usual volume on one of the two days." % (
              round(100 * BEAT_NIFTY), VOLUME_X),
          "- It buys at the next open, the strongest first, with 1/%d of the account in each, and holds %d at most." % (
              SLOTS, SLOTS),
          "- It sells at the open %d trading days later, whatever the price. There is no stop." % HOLD_SESSIONS,
          "- Every buy and sale pays Zerodha's delivery charges and 0.15% of slippage. Orders are decided and saved "
          "the evening before the open they fill at.", "",
          "In a backtest these rules made about %d%% a year before tax from March 2021 to December 2026, against %d%% "
          "for the Nifty fund. The worst fall was %d%%, and it once spent %d months below an earlier high. A backtest "
          "is not a promise: this account is here to see whether it holds up." % (
              TEST["a_year"], TEST["nifty_a_year"], TEST["worst_fall"], TEST["months_under_water"]), "",
          "Paper only. Before tax. Not financial advice."]
    return "\n".join(L) + "\n"


def write_pages(home, settings, st, cfg=None):
    """The page (Markdown, and a PDF when the journal makes them) and the closed trades as a CSV, in the journal's
    folder. Returns what went wrong; never raises."""
    if not (settings.get("journal") or {}).get("enabled"):
        return []
    import journal
    text = page(home, st, cfg)
    rows = [dict(t["signal"], **t) for t in st["closed"]]
    errors = []
    for base in (journal.folder_of(settings, home), os.path.join(home, "journal")):
        folder = os.path.join(base, JOURNAL_DIR)
        try:
            os.makedirs(folder, exist_ok=True)
            for name, body in (("Results account.md", text), ("Trades.csv", journal.csv_text(TRADE_COLS, rows))):
                tmp = os.path.join(folder, name + ".tmp")
                with open(tmp, "w", encoding="utf-8", newline="") as fh:
                    fh.write(body)
                os.replace(tmp, os.path.join(folder, name))
            if (settings.get("journal") or {}).get("pdf"):
                errors += journal.write_pdfs(home, base, [(os.path.join(JOURNAL_DIR, "Results account.pdf"),
                                                           lambda: text, "The results account (paper)")])
            return errors
        except OSError as e:
            errors.append("could not write %s (%s)" % (folder, e.__class__.__name__))
    return errors


# ---------------------------------------------------------------- commands

def status(home, settings, cfg, now):
    s = settings_of(settings)
    st = load_state(home)
    print("The results account (paper), %s, folder %s" % ("on" if s["enabled"] else "OFF", home_of(home)))
    problem = ac.guard(cfg)
    if problem:
        print("  not running: %s" % problem)
    if not st or not st.get("session"):
        print("  not started yet")
        return 0
    for line in morning_lines(home, dict(settings, results_account=dict(s, enabled=True)), cfg, now)[1:]:
        print("  " + line)
    for p in st["positions"]:
        net = p["qty"] * p["close"] + p["income"] - p["cost"]
        print("  %-12s %5d at %10s, now %10s  %10s (%s), day %d of %d" % (
            p["symbol"], p["qty"], nc.inr(p["price"], 2), nc.inr(p["close"], 2), signed(net),
            pct(100 * net / p["cost"]), st["n"] - p["n"], HOLD_SESSIONS))
    print("  %d trades finished, %s after charges" % (len(st["closed"]), signed(sum(t["net"] for t in st["closed"]))))
    return 0


def main(argv=None):
    nc.utf8_stdout()
    ap = argparse.ArgumentParser(description="The results account: a second paper account that buys strong results.")
    ap.add_argument("--show", action="store_true", help="print the account in plain words; do nothing")
    ap.add_argument("--now", help="test only (NSE_TEST_MODE=1): an IST time like \"2026-12-28 19:05\"")
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    home = ac.trader_home()
    settings, cfg = ac.load_settings(home), ac.load_cfg(home)
    now = ac.parse_clock(a.now)
    if a.show:
        return status(home, settings, cfg, now)
    if not settings_of(settings)["enabled"]:
        return 0
    trouble = os.path.join(home_of(home), "error.json")
    last = (ac.read_json(trouble) or {}).get("at")
    if last and 0 <= (now - parse_utc(last)).total_seconds() < ERROR_GAP_MIN * 60 - 5:
        return 0
    with record.Lock(home, ".results-account.lock") as got:
        if not got:
            return 0
        try:
            run(home, settings, cfg, now)
        except Exception as e:
            ac.write_json(trouble, {"at": nc.utc_iso(now),
                                    "error": "%s: %s" % (type(e).__name__, ac.tail(str(e), 200))})
            raise
        if os.path.exists(trouble):
            os.remove(trouble)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ac.AutopilotError, ValueError, OSError) as e:
        print("results_account.py: %s" % e, file=sys.stderr)
        sys.exit(2)
