"""The morning triage: which companies the deep pre-market's company desks read today. Fixed rules, no model.

The 50 company desks are about three quarters of the autopilot's Claude use (about 41k tokens each, every morning),
and most stocks have nothing new since the day before. The triage picks the ones that do, from each stock's
pre-market file alone:

- an important or tagged NSE filing, or a material one (results, board outcome, order, deal, management, rating,
  regulatory, clarification), since the previous session's close;
- a board meeting or a corporate action today;
- a big last session: a move of `move_pct` (3%) or more either way, or `volume_x` (2.5x) its 20-day volume;
- a bulk or block deal; the F&O ban;
- a stock file that could not be built (nothing is known, so it is read);
- a stock that sat out (a veto) in the last `carry_sessions` (3) sessions: the story may still be running.

Plus `sample` (10) of the other stocks, drawn at random with the date as the seed, so the desks keep being measured
on quiet stocks too (otherwise there would be no way to tell whether skipping them costs anything).

`"deep": {"triage": {"mode": "off"}}` (the default) changes nothing: every company is read, as before, and the
triage only records what it would have read in <day>/deep/triage.json. `"mode": "on"` reads only those. If the
triage cannot run, every company is read.
"""

import datetime
import os
import random
import re

DEFAULTS = {"mode": "off", "move_pct": 3.0, "volume_x": 2.5, "carry_sessions": 3, "sample": 10}
MATERIAL = re.compile(r"financial result|results|outcome of board meeting|board meeting outcome|award of order|"
                      r"receipt of order|bagging|acquisition|amalgamation|merger|scheme of arrangement|"
                      r"disinvestment|sale or disposal|joint venture|takeover|open offer|buy ?back|director|"
                      r"key managerial|resignation|appointment|cessation|change in management|auditor|"
                      r"credit rating|litigation|penalt|order passed|show cause|regulat|sebi|court|tribunal|"
                      r"search|inspection|fda|clarification|spurious", re.I)


def settings(deep):
    """The triage's settings from the deep settings, over the defaults (a partial dict keeps the rest)."""
    out = dict(DEFAULTS)
    out.update((deep or {}).get("triage") or {})
    out["mode"] = "on" if str(out.get("mode")).lower() == "on" else "off"
    return out


def triggers(dossier, day, prev_session, move_pct=3.0, volume_x=2.5):
    """Why a stock needs reading today ([] = nothing new). `day` and `prev_session` are ISO dates."""
    if not isinstance(dossier, dict) or dossier.get("status") == "no NSE stock file":
        return ["no stock file"]
    why = []
    since = "%s 15:30" % prev_session
    for f in dossier.get("filings") or []:
        t = str(f.get("time_ist") or "")[:16]
        if t >= since and (f.get("important") or f.get("tags") or MATERIAL.search(str(f.get("subject") or ""))):
            why.append("filing: %s" % (f.get("subject") or "?"))
    ev = dossier.get("events") or {}
    for bm in ev.get("board_meetings") or []:
        if bm.get("days") == 0 or bm.get("date") == day:
            why.append("board meeting today: %s" % (bm.get("purpose") or "?"))
    for a in ev.get("actions") or []:
        if a.get("days") == 0 or a.get("date") == day or a.get("ex_date") == day:
            why.append("corporate action today: %s" % (a.get("purpose") or a.get("subject") or "?"))
    p = dossier.get("price") or {}
    try:
        if abs(float(p.get("change_1d_pct") or 0)) >= move_pct:
            why.append("moved %+.1f%% last session" % float(p["change_1d_pct"]))
        if float(p.get("volume_x") or 0) >= volume_x:
            why.append("volume %.1fx last session" % float(p["volume_x"]))
    except (TypeError, ValueError):
        why.append("price unreadable")
    if dossier.get("deals"):
        why.append("bulk/block deal")
    if (dossier.get("fo_ban") or {}).get("banned"):
        why.append("F&O ban")
    if not dossier.get("price") and not dossier.get("filings"):
        why.append("stock file empty")
    return why


def recent_sit_outs(day_root, day, sessions, read_json):
    """{symbol: [days]} for the vetoes (the news check's and the deep desk's) of the last `sessions` days that have
    an autopilot folder before `day`. `day_root` is <trader folder>/autopilot."""
    try:
        days = sorted(d for d in os.listdir(day_root) if len(d) == 10 and d < day
                      and (os.path.exists(os.path.join(day_root, d, "vetoes.json"))
                           or os.path.exists(os.path.join(day_root, d, "deep", "vetoes.json"))))
    except OSError:
        return {}
    out = {}
    for d in days[-int(sessions):] if sessions else []:
        for path in (os.path.join(day_root, d, "vetoes.json"), os.path.join(day_root, d, "deep", "vetoes.json")):
            for v in (read_json(path) or {}).get("vetoes") or []:
                if v.get("symbol"):
                    out.setdefault(v["symbol"], [])
                    if d not in out[v["symbol"]]:
                        out[v["symbol"]].append(d)
    return out


def pick(dossiers, day, prev_session, cfg, sat_out=None):
    """The triage for one morning. `dossiers` is {symbol: stock file or None}. Returns
    {"mode", "day", "prev_session", "rule", "read": [symbols], "why": {sym: [reasons]}, "sample": [symbols],
     "quiet": [symbols not read], "applied": mode == "on"}."""
    cfg = dict(DEFAULTS, **(cfg or {}))
    why = {}
    for sym in sorted(dossiers):
        w = triggers(dossiers[sym], day, prev_session, float(cfg["move_pct"]), float(cfg["volume_x"]))
        for d in (sat_out or {}).get(sym) or []:
            w.append("sat out on %s: the story may still be running" % d)
        if w:
            why[sym] = w
    rest = sorted(s for s in dossiers if s not in why)
    k = min(int(cfg.get("sample") or 0), len(rest))
    sample = sorted(random.Random("triage-" + day).sample(rest, k)) if k else []
    read = sorted(set(why) | set(sample))
    return {"mode": cfg["mode"], "day": day, "prev_session": prev_session,
            "rule": {k2: cfg[k2] for k2 in ("move_pct", "volume_x", "carry_sessions", "sample")},
            "read": read, "why": why, "sample": sample, "quiet": [s for s in rest if s not in sample],
            "applied": cfg["mode"] == "on",
            "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
