#!/usr/bin/env python3
"""Does company news during the session carry information we could act on? A research tool, never part of a tick.

    python3 autopilot/intel.py collect --from 2026-10-21 --to 2026-11-27   NSE's announcements for every archived stock
    python3 autopilot/intel.py study [--latency 120]                       the event study and the rule tests

`collect` keeps NSE's own records as they came (research/announcements/<from>_<to>/<SYM>.json, with the URL and
the time fetched). `study` joins them with the archived 1-minute bars and the dataset's replayed ORB signals:

1. When news arrives: overnight, pre-open, in the session, after the close (by NSE's dissemination time).
2. The move after a session announcement, from the moment we could have known it: NSE's dissemination time plus a
   polling delay (`--latency`, 120 s), from the last finished minute's close. Each move is set against the same
   stock's ordinary move over the same length of time, at the same time of day (within 30 minutes), on the other
   archived days: a ratio near 1 is noise, well above 1 is information. Volume the same way.
3. How much moved before we could act (the 15 minutes up to the moment), and whether the first 5 minutes after it
   say anything about the next 25 (continuation or reversal).
4. Two rules on the replayed ORB signals: exit an open trade when material news lands; skip a signal when material
   news landed in the hour before it. Material is fixed before looking (MATERIAL); an exit at market pays
   `--slip` (0.03%) more; charges are the same either way (one round trip).

No look-ahead: nothing uses a price or a filing from after the decision moment. The universe is the archive's
(today's Nifty 50), which is the index as it stood over Oct-Nov 2026; earlier windows need the index's history.
"""

import argparse
import bisect
import csv
import datetime
import importlib.util
import json
import os
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autopilot_common as ac  # noqa: E402
import market  # noqa: E402

nc = ac.nc
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANN_URL = ("https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=%s"
           "&from_date=%s&to_date=%s")
CATEGORIES = [                                   # (category, pattern on NSE's subject), first match wins
    ("results", r"financial result|results"),
    ("board_outcome", r"outcome of board meeting|board meeting outcome"),
    ("board_intimation", r"board meeting"),
    ("order_win", r"award of order|receipt of order|bagging|order win"),
    ("deal", r"acquisition|amalgamation|merger|scheme of arrangement|disinvestment|sale or disposal|joint venture|"
             r"takeover|open offer|buyback|buy back"),
    ("management", r"director|key managerial|resignation|appointment|cessation|change in management|auditor"),
    ("rating", r"credit rating"),
    ("regulatory", r"litigation|penalt|order passed|show cause|notice|tax|gst|regulat|sebi|court|tribunal|"
                   r"search|inspection|fda"),
    ("clarification", r"clarification|spurious|price movement|volume movement"),
    ("press_release", r"press release|media release"),
    ("analyst_meet", r"analyst|institutional investor|con\. call|conference call|investor meet"),
    ("presentation", r"investor presentation|presentation"),
    ("routine", r"newspaper|trading window|certificate|shareholders meeting|esop|esos|esps|allotment|record date|"
                r"loss of share|duplicate|compliance|deviation|annual report|book closure|postal ballot|"
                r"agm|egm|dividend|reg\. 74|regulation 74|closure of trading"),
    ("updates", r"updates?$|general updates"),
]
MATERIAL = {"results", "board_outcome", "order_win", "deal", "management", "rating", "regulatory", "clarification"}
WINDOWS = (5, 15, 30, 60)


def category(subject):
    s = (subject or "").strip().lower()
    for name, pat in CATEGORIES:
        if re.search(pat, s):
            return name
    return "other"


def load_news_module():
    path = os.path.join(REPO, "nse-news", "news.py")
    sys.path.insert(0, os.path.dirname(path))
    spec = importlib.util.spec_from_file_location("nse_news_for_intel", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- collect

def collect(home, first, last, symbols, pause=1.2, refresh=False, fetcher=None):
    folder = os.path.join(home, "research", "announcements", "%s_%s" % (first, last))
    os.makedirs(folder, exist_ok=True)
    f = fetcher or load_news_module().Fetcher(pause=pause)
    d = lambda iso: datetime.date.fromisoformat(iso).strftime("%d-%m-%Y")
    out = {"written": 0, "kept": 0, "failed": {}, "items": 0}
    for sym in symbols:
        path = os.path.join(folder, sym.replace("&", "_and_") + ".json")
        if os.path.exists(path) and not refresh:
            out["kept"] += 1
            continue
        url = ANN_URL % (urllib_quote(sym), d(first), d(last))
        try:
            data = json.loads(f.get(url, sym, nse=True))
        except Exception as e:
            out["failed"][sym] = ac.tail(str(e), 200)
            continue
        items = data if isinstance(data, list) else (data.get("data") or [])
        ac.write_json(path, {"symbol": sym, "url": url, "source": "nse", "fetched_at": nc.utc_iso(nc.utc_now()),
                             "from": first, "to": last, "items": items})
        out["written"] += 1
        out["items"] += len(items)
    return out, folder


def urllib_quote(s):
    import urllib.parse
    return urllib.parse.quote(s, safe="")


def load_announcements(home):
    """[{symbol, at (naive IST), subject, category, text}] from every collected window, de-duplicated by seq_id."""
    root = os.path.join(home, "research", "announcements")
    seen, out = set(), []
    for w in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        for f in sorted(os.listdir(os.path.join(root, w))):
            doc = ac.read_json(os.path.join(root, w, f)) or {}
            for it in doc.get("items") or []:
                key = it.get("seq_id") or (it.get("symbol"), it.get("exchdisstime"), it.get("desc"))
                if key in seen:
                    continue
                seen.add(key)
                t = None
                for v in (it.get("exchdisstime"), it.get("an_dt")):
                    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
                        try:
                            t = datetime.datetime.strptime(str(v).strip(), fmt)
                            break
                        except (TypeError, ValueError):
                            continue
                    if t:
                        break
                if not t:
                    continue
                out.append({"symbol": it.get("symbol") or doc.get("symbol"), "at": t, "subject": it.get("desc"),
                            "category": category(it.get("desc")), "text": (it.get("attchmntText") or "")[:300]})
    out.sort(key=lambda x: x["at"])
    return out


# ---------------------------------------------------------------- the bars

class Bars(object):
    """1-minute closes and volumes by (symbol, day), from the archive."""

    def __init__(self, home):
        self.home = home
        root = os.path.join(home, "archive", "1m")
        self.days = sorted(d for d in (os.listdir(root) if os.path.isdir(root) else []) if len(d) == 10)
        self._c = {}

    def get(self, sym, day):
        k = (sym, day)
        if k not in self._c:
            doc = market.read_day(market.archive_path(self.home, "1m", day, sym)) or {}
            mins, close, opn, vol = [], [], [], []
            for b in doc.get("bars") or []:
                t = nc.ist_from_epoch(b[0])
                mins.append(t.hour * 60 + t.minute)
                opn.append(b[1])
                close.append(b[4])
                vol.append(b[5] or 0)
            self._c[k] = (mins, opn, close, vol)
        return self._c[k]

    def close_before(self, sym, day, minute):
        """Close of the last bar that finished by `minute` (the bar starting at minute-1), or None."""
        mins, _o, close, _v = self.get(sym, day)
        i = bisect.bisect_left(mins, minute) - 1
        return close[i] if i >= 0 and mins[i] == minute - 1 else None

    def volume(self, sym, day, a, b):
        mins, _o, _c, vol = self.get(sym, day)
        i, j = bisect.bisect_left(mins, a), bisect.bisect_left(mins, b)
        return sum(vol[i:j]) if j > i else None


def move(bars, sym, day, start, w):
    p0, p1 = bars.close_before(sym, day, start), bars.close_before(sym, day, start + w)
    return (p1 / p0 - 1) if p0 and p1 else None


def baseline(bars, sym, day, start, w, cache):
    """Mean |w-minute move| and median volume for the stock at starts within 30 minutes of `start`, other days."""
    key = (sym, day, start // 30, w)
    if key in cache:
        return cache[key]
    moves, vols = [], []
    for d in bars.days:
        if d == day:
            continue
        for s in range(max(start - 30, 9 * 60 + 16), min(start + 31, 15 * 60 + 14 - w), 5):
            m = move(bars, sym, d, s, w)
            if m is not None:
                moves.append(abs(m))
        v = bars.volume(sym, d, start, start + 15)
        if v:
            vols.append(v)
    cache[key] = (statistics.mean(moves) if len(moves) >= 20 else None,
                  statistics.median(vols) if len(vols) >= 5 else None)
    return cache[key]


# ---------------------------------------------------------------- the study

def when_bucket(t):
    hm = t.strftime("%H:%M")
    if hm < "09:00":
        return "before 09:00"
    if hm < "09:15":
        return "pre-open 09:00-09:15"
    if hm < "15:30":
        return "session 09:15-15:30"
    return "after 15:30"


def q(xs, p):
    xs = sorted(x for x in xs if x is not None)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None


def corr(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 8:
        return None, len(pairs)
    mx, my = statistics.mean(p[0] for p in pairs), statistics.mean(p[1] for p in pairs)
    sx = sum((p[0] - mx) ** 2 for p in pairs) ** 0.5
    sy = sum((p[1] - my) ** 2 for p in pairs) ** 0.5
    if not sx or not sy:
        return None, len(pairs)
    return round(sum((p[0] - mx) * (p[1] - my) for p in pairs) / (sx * sy), 3), len(pairs)


def signals(home):
    path = os.path.join(home, "dataset", "signals.csv")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [r for r in csv.DictReader(fh) if r.get("label_bars") == "1m" and r.get("label_filled") in ("1", "True")]


def hm2min(s):
    h, m = str(s).split(":")[:2]
    return int(h) * 60 + int(m)


def study(home, latency=120, slip=0.0003):
    anns = load_announcements(home)
    bars = Bars(home)
    days = set(bars.days)
    out = {"built_at": nc.utc_iso(nc.utc_now()), "latency_s": latency, "slip": slip,
           "announcements": len(anns), "archive_days_1m": len(bars.days),
           "first_day": bars.days[0] if bars.days else None, "last_day": bars.days[-1] if bars.days else None}
    # 1. when news arrives (on days the archive covers, and the evenings before them)
    timing = {}
    for a in anns:
        b = when_bucket(a["at"])
        t = timing.setdefault(b, {"all": 0, "material": 0})
        t["all"] += 1
        t["material"] += a["category"] in MATERIAL
    out["timing"] = timing
    # 2-3. session announcements on archived days
    cache, events = {}, []
    for a in anns:
        day = a["at"].date().isoformat()
        if day not in days:
            continue
        sec = a["at"].hour * 3600 + a["at"].minute * 60 + a["at"].second + latency
        start = -(-sec // 60)                                 # the first whole minute we could act at
        if not (9 * 60 + 16 <= start <= 15 * 60 + 14 - 5):
            continue
        ev = {"symbol": a["symbol"], "day": day, "at": a["at"].strftime("%H:%M:%S"), "category": a["category"],
              "material": a["category"] in MATERIAL, "subject": a["subject"], "act_at": "%02d:%02d" % divmod(start, 60)}
        for w in WINDOWS:
            if start + w > 15 * 60 + 14:
                continue
            m = move(bars, a["symbol"], day, start, w)
            base, vbase = baseline(bars, a["symbol"], day, start, w, cache)
            ev["r%d" % w] = m
            ev["ratio%d" % w] = (abs(m) / base) if (m is not None and base) else None
            if w == 15:
                v = bars.volume(a["symbol"], day, start, start + 15)
                ev["vol_ratio15"] = (v / vbase) if (v and vbase) else None
        pre = move(bars, a["symbol"], day, start - 15, 15)
        pbase, _ = baseline(bars, a["symbol"], day, start - 15, 15, cache)
        ev["pre_ratio15"] = (abs(pre) / pbase) if (pre is not None and pbase) else None
        ev["first5"] = ev.get("r5")
        r30 = ev.get("r30")
        ev["next25"] = ((1 + r30) / (1 + ev["r5"]) - 1) if (r30 is not None and ev.get("r5") is not None) else None
        events.append(ev)
    groups = {}
    for ev in events:
        for g in (ev["category"], "ALL material" if ev["material"] else "ALL other", "ALL"):
            groups.setdefault(g, []).append(ev)
    table = []
    for g, evs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        row = {"group": g, "n": len(evs), "symbols": len({e["symbol"] for e in evs})}
        for w in (15, 30, 60):
            rs = [e.get("ratio%d" % w) for e in evs]
            row["median_ratio%d" % w] = q(rs, 0.5)
            row["share_over_2x_%d" % w] = round(sum(1 for r in rs if r and r > 2) / max(1, sum(1 for r in rs if r)), 3)
        row["median_vol_ratio15"] = q([e.get("vol_ratio15") for e in evs], 0.5)
        row["median_pre_ratio15"] = q([e.get("pre_ratio15") for e in evs], 0.5)
        row["continuation_corr"], row["continuation_n"] = corr([e["first5"] for e in evs], [e["next25"] for e in evs])
        table.append(row)
    out["events_in_session"] = len(events)
    out["by_group"] = table
    out["top_moves"] = sorted((e for e in events if e.get("ratio30")), key=lambda e: -e["ratio30"])[:15]
    # 4. the rules on the replayed ORB signals
    by_sym = {}
    for a in anns:
        by_sym.setdefault((a["symbol"], a["at"].date().isoformat()), []).append(a)
    sigs = signals(home)
    exit_rule = {"trades": len(sigs), "hit": 0, "delta_r_price": [], "examples": []}
    skip_rule = {"signals": len(sigs), "skipped": 0, "skipped_r": [], "kept_r": []}
    for s in sigs:
        try:
            fill, stop = float(s["label_fill"]), float(s["stop"])
            entry, ex = float(s["entry"]), float(s["label_exit"])
            fill_m, exit_m, sig_m = hm2min(s["label_fill_at"]), hm2min(s["label_exit_at"]), hm2min(s["signal_at"])
            r = float(s["label_r"])
        except (KeyError, TypeError, ValueError):
            continue
        risk = entry - stop
        if risk <= 0:
            continue
        news = [a for a in by_sym.get((s["symbol"], s["date"]), []) if a["category"] in MATERIAL]
        act = [-(-(a["at"].hour * 3600 + a["at"].minute * 60 + a["at"].second + latency) // 60) for a in news]
        during = [m for m in act if fill_m < m < exit_m]
        before = [m for m in act if sig_m - 60 <= m <= sig_m + 5]
        if during:
            m = min(during)
            p = bars.close_before(s["symbol"], s["date"], m)
            if p:
                alt = (p * (1 - slip) - fill) / risk
                actual = (ex - fill) / risk
                exit_rule["hit"] += 1
                exit_rule["delta_r_price"].append(alt - actual)
                if len(exit_rule["examples"]) < 15:
                    exit_rule["examples"].append({"day": s["date"], "symbol": s["symbol"], "exit_on_news_at": "%02d:%02d"
                                                  % divmod(m, 60), "price_r_actual": round(actual, 2),
                                                  "price_r_if_exited": round(alt, 2), "result": s.get("label_result")})
        if before:
            skip_rule["skipped"] += 1
            skip_rule["skipped_r"].append(r)
        else:
            skip_rule["kept_r"].append(r)
    d = exit_rule.pop("delta_r_price")
    exit_rule["mean_delta_r_price"] = round(statistics.mean(d), 3) if d else None
    exit_rule["sum_delta_r_price"] = round(sum(d), 2) if d else None
    exit_rule["better"] = sum(1 for x in d if x > 0)
    for k in ("skipped_r", "kept_r"):
        v = skip_rule.pop(k)
        skip_rule[k.replace("_r", "_mean_r")] = round(statistics.mean(v), 3) if v else None
        skip_rule[k.replace("_r", "_n")] = len(v)
    out["exit_on_material_news"] = exit_rule
    out["skip_after_material_news"] = skip_rule
    return out


# ---------------------------------------------------------------- triage: which companies need Claude this morning

MOVE_PCT, VOLUME_X = 3.0, 2.5


def triggers(dossier, day, prev_session, refined=False, recent=None):
    """Why a stock deserves a Claude read this morning, from its pre-market stock file alone (no model): an
    important or tagged NSE filing since the previous session's close, a board meeting or corporate action today,
    a big last session (|move| >= 3% or volume >= 2.5x), a bulk or block deal, the F&O ban, or a stock file that
    could not be built (then nothing is known, so it is read). [] means nothing new: skip the model.
    refined (designed after seeing the first test's misses, so it needs days it has not seen): also a tagged
    headline since the close, and a stock that sat out in the 3 sessions before (`recent`: those days)."""
    if not isinstance(dossier, dict) or dossier.get("status") == "no NSE stock file":
        return ["no stock file"]
    why = []
    since = "%s 15:30" % prev_session
    for f in dossier.get("filings") or []:
        t = str(f.get("time_ist") or "")[:16]
        if t >= since and (f.get("important") or f.get("tags") or category(f.get("subject")) in MATERIAL):
            why.append("filing: %s" % (f.get("subject") or "?"))
    ev = dossier.get("events") or {}
    for bm in ev.get("board_meetings") or []:
        if bm.get("days") == 0 or bm.get("date") == day:
            why.append("board meeting today: %s" % (bm.get("purpose") or "?"))
    for a in ev.get("actions") or []:
        if a.get("days") == 0 or a.get("date") == day or a.get("ex_date") == day:
            why.append("corporate action today: %s" % (a.get("purpose") or a.get("subject") or "?"))
    p = dossier.get("price") or {}
    if abs(p.get("change_1d_pct") or 0) >= MOVE_PCT:
        why.append("moved %+.1f%% last session" % p["change_1d_pct"])
    if (p.get("volume_x") or 0) >= VOLUME_X:
        why.append("volume %.1fx last session" % p["volume_x"])
    if dossier.get("deals"):
        why.append("bulk/block deal")
    if (dossier.get("fo_ban") or {}).get("banned"):
        why.append("F&O ban")
    if not dossier.get("price") and not dossier.get("filings"):
        why.append("stock file empty")
    if refined:
        for h in dossier.get("headlines") or []:
            tags = h.get("tags")
            if str(h.get("time_ist") or "")[:16] >= since and tags and str(tags) not in ("[]", ""):
                why.append("tagged headline: %s" % str(h.get("title") or "?")[:60])
                break
        for sym_day in recent or ():
            why.append("sat out %s (story still running)" % sym_day)
    return why


def triage(home, refined=False):
    """For each past morning with stock files: which companies the triggers pick, whether the day's sit-outs were
    among them, and the company-desk tokens the others used."""
    root = os.path.join(home, "autopilot")
    out = {"days": [], "refined": refined, "trigger_rule": {"move_pct": MOVE_PCT, "volume_x": VOLUME_X}}
    days = sorted(d for d in os.listdir(root) if len(d) == 10 and os.path.isdir(os.path.join(root, d, "stocks")))
    for i, day in enumerate(days):
        folder = os.path.join(root, day, "stocks")
        prev = (datetime.date.fromisoformat(days[i - 1]) if i else
                datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
        hol, _ = nc.load_holidays(None)
        d0 = datetime.date.fromisoformat(day) - datetime.timedelta(days=1)
        while not nc.trading_day(d0, hol)[0]:
            d0 -= datetime.timedelta(days=1)
        prev = d0.isoformat()
        picked, all_syms = {}, []
        if i == 0:
            sat_out = {}
            for dd in days:
                for path in (os.path.join(root, dd, "vetoes.json"), os.path.join(root, dd, "deep", "vetoes.json")):
                    for v in (ac.read_json(path) or {}).get("vetoes") or []:
                        sat_out.setdefault(v.get("symbol"), []).append(dd)
        for f in sorted(os.listdir(folder)):
            if not f.endswith(".json"):
                continue
            sym = f[:-5].replace("_", "&") if f[:-5] == "M_M" else f[:-5]
            doc = ac.read_json(os.path.join(folder, f))
            all_syms.append(sym)
            why = triggers(doc, day, prev, refined, [d for d in sat_out.get(sym, []) if d in days[max(0, i - 3):i]])
            if why:
                picked[sym] = why
        vetoed = {}
        for path, src in ((os.path.join(root, day, "vetoes.json"), "news check"),
                          (os.path.join(root, day, "deep", "vetoes.json"), "deep")):
            for v in (ac.read_json(path) or {}).get("vetoes") or []:
                vetoed[v.get("symbol")] = src
        usage = ac.read_json(os.path.join(root, day, "deep", "usage.json")) or {}
        tok = {c["name"][len("company-"):].replace("_", "&"): int(c.get("tokens") or 0)
               for c in usage.get("calls") or [] if str(c.get("name", "")).startswith("company-")}
        saved = sum(t for s, t in tok.items() if s not in picked)
        out["days"].append({"day": day, "stocks": len(all_syms), "picked": len(picked),
                            "vetoed": vetoed, "vetoes_caught": sorted(s for s in vetoed if s in picked),
                            "vetoes_missed": sorted(s for s in vetoed if s not in picked),
                            "company_tokens": sum(tok.values()), "company_tokens_saved": saved,
                            "why": picked})
    return out


def report(s):
    L = ["# Intraday news: is it worth watching? (%s)" % s["built_at"], "",
         "%d NSE announcements; 1-minute archive %s to %s (%d days); act %ds after NSE's dissemination time." % (
             s["announcements"], s["first_day"], s["last_day"], s["archive_days_1m"], s["latency_s"]), "",
         "## When the news arrives", "", "| When (IST) | All | Material |", "|---|---|---|"]
    for k in ("before 09:00", "pre-open 09:00-09:15", "session 09:15-15:30", "after 15:30"):
        t = s["timing"].get(k) or {"all": 0, "material": 0}
        L.append("| %s | %d | %d |" % (k, t["all"], t["material"]))
    L += ["", "## The move after a session announcement, against the stock's ordinary move", "",
          "Ratio: |move| over the stock's mean |move| for the same length at the same time of day on other days (1 = "
          "ordinary). Pre: the 15 minutes before we could act. Continuation: correlation of the first 5 minutes with "
          "the next 25.", "",
          "| Group | n | Stocks | 15m | 30m | 60m | >2x at 30m | Volume 15m | Pre 15m | Continuation (n) |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for r in s["by_group"]:
        L.append("| %s | %d | %d | %s | %s | %s | %.0f%% | %s | %s | %s (%d) |" % (
            r["group"], r["n"], r["symbols"], r["median_ratio15"], r["median_ratio30"], r["median_ratio60"],
            100 * r["share_over_2x_30"], r["median_vol_ratio15"], r["median_pre_ratio15"], r["continuation_corr"],
            r["continuation_n"]))
    e, k = s["exit_on_material_news"], s["skip_after_material_news"]
    L += ["", "## The rules on the replayed ORB signals (1-minute days)", "",
          "- Exit when material news lands during the trade: %d of %d trades had some; the exit changed the result by "
          "%s R a share on average (%s in all; better on %d), after %.2f%% slippage on the exit." % (
              e["hit"], e["trades"], e["mean_delta_r_price"], e["sum_delta_r_price"], e["better"], 100 * s["slip"]),
          "- Skip a signal after material news in the hour before it: %d skipped (mean %s R), %d kept (mean %s R)." % (
              k["skipped_n"], k["skipped_mean_r"], k["kept_n"], k["kept_mean_r"]), ""]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("collect")
    p.add_argument("--from", dest="first", required=True)
    p.add_argument("--to", dest="last", required=True)
    p.add_argument("--refresh", action="store_true")
    p = sub.add_parser("study")
    p.add_argument("--latency", type=int, default=120)
    p.add_argument("--slip", type=float, default=0.0003)
    p = sub.add_parser("triage")
    p.add_argument("--refined", action="store_true")
    a = ap.parse_args(argv)
    home = os.path.abspath(os.path.expanduser(a.home)) if a.home else ac.trader_home()
    if a.cmd == "triage":
        t = triage(home, a.refined)
        os.makedirs(os.path.join(home, "research"), exist_ok=True)
        ac.write_json(os.path.join(home, "research", "triage%s.json" % ("-refined" if a.refined else "")), t)
        for d in t["days"]:
            print("%s: %d of %d stocks picked; sit-outs caught %s, missed %s; company-desk tokens %.2fM, %.2fM of "
                  "them on stocks not picked" % (d["day"], d["picked"], d["stocks"], d["vetoes_caught"] or "-",
                                                 d["vetoes_missed"] or "-", d["company_tokens"] / 1e6,
                                                 d["company_tokens_saved"] / 1e6))
        return 0
    if a.cmd == "collect":
        import backfill
        syms = [s for s in backfill.archive_symbols(home) if not s.startswith("^")]
        os.environ.setdefault(nc.DATA_ENV, "yahoo")      # announcements only; never a Kite call
        got, folder = collect(home, a.first, a.last, syms, refresh=a.refresh)
        print("announcements: %d files written (%d items), %d kept, %d failed -> %s" % (
            got["written"], got["items"], got["kept"], len(got["failed"]), folder))
        for k, v in sorted(got["failed"].items())[:10]:
            print("  failed %s: %s" % (k, v))
        return 0 if not got["failed"] else 1
    s = study(home, a.latency, a.slip)
    folder = os.path.join(home, "research")
    os.makedirs(folder, exist_ok=True)
    ac.write_json(os.path.join(folder, "intel-study.json"), s)
    text = report(s)
    with open(os.path.join(folder, "intel-study.md"), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
