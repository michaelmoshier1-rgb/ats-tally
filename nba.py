"""ATS Tally - NBA closing-line value.

Every 15 minutes (GitHub Actions): reads Cukey's recorded NBA games (a read-only copy of the cukey repo, checked out
next to this one), prices every game with Bet Slip's ratings (KenPom-style efficiency, Elo, luck, schedule strength,
team home court; no market ratings), and locks a bet at the last scan before tip when:
  - our number has VALUE (2+) points of value on one side at the current (closing) line, and
  - the line moved TOWARD our number since the opener (the value got smaller, not bigger, on the same side)
1 unit at the price locked. Graded on the final score. In the walk-forward test (2024-25 on, closing lines):
101-74, +18.4u, +10.5% ROI.

This season's games before the first run are filled in the same way (walk-forward, no hindsight: each week priced
with weights fit only on games before it, judged at ESPN's opener and DraftKings' close).

Writes docs/nba.json (bets, results, ratings) for the page. Never writes anything into the cukey repo.
Phone push for every new bet through ntfy ("NBA - Play" / "Pelicans +5.5 (-110)"): repo secret NTFY_TOPIC (blank = off)."""
import json
import os
import sys
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
CUKEY = os.environ.get("CUKEY_DIR", os.path.join(HERE, "cukey"))
sys.path.insert(0, CUKEY)

import numpy as np  # noqa: E402

from vault import slip as S, slip_ratings as SR  # noqa: E402
from vault.model import cur_of  # noqa: E402
from vault.store import Store  # noqa: E402
from vault.util import am_dec, parse_t  # noqa: E402

ET = ZoneInfo("America/New_York")
SP = "nba"
SEASON_START = "2026-10-01"
VALUE = 2.0          # points of value left at the close
MIN_GAMES = 10       # both teams (the tested rule: 4-9 games lost)
LOCK_MIN = 20        # lock at the last 15-minute scan before tip (tip within this many minutes)
OUT = os.path.join(HERE, "docs", "nba.json")

S.SP = SP
for _k in S.RULES:
    S.RULES[_k]["min_games"] = 1


def opener(g):
    o = (g.get("espn_open") or {}).get("spread")
    if o and o[0] is not None:
        return o
    s0 = (g.get("snaps") or [None])[0]
    return cur_of(s0, "spread") if s0 else None


def check(fr, o, c):
    """-> (side, edge at close, edge at open) if the rule says bet, else None."""
    if not o or not c or o[0] is None or c[0] is None:
        return None
    fh = fr["margin"]                        # our predicted home margin
    eo, ec = fh + o[0], fh + c[0]            # home's expected cover margin at the open / now (+ = home has value)
    if abs(ec) <= VALUE or (ec > 0) != (eo > 0) or abs(ec) >= abs(eo):
        return None
    return ("home" if ec > 0 else "away"), ec, eo


def bet_rec(g, side, line_now, how, ec, eo, fr, backfilled):
    home = side == "home"
    team = g["home"] if home else g["away"]
    o = opener(g)
    return dict(gid=g["id"], start=g["start"], date=g["start"][:10], tv=g.get("tv"),
                home=dict(abbr=g["home"]["abbr"], logo=g["home"].get("logo")), away=dict(abbr=g["away"]["abbr"], logo=g["away"].get("logo")),
                side=side, pick=team["abbr"], pick_name=team.get("short") or team.get("name") or team["abbr"], line=line_now[0] if home else -line_now[0],
                price=(line_now[1] if home else line_now[2]) or -110, hline=line_now[0],
                fair=round(-fr["margin"], 1), open=o[0] if o else None, value=round(abs(ec), 1), value_open=round(abs(eo), 1),
                locked_at=how, backfilled=backfilled, result="pending", units=None)


def notify(b):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    ln = "PK" if b["line"] == 0 else f"{b['line']:+g}"
    pr = f"{b['price']:+g}" if b["price"] > 0 else f"{b['price']:g}"
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=f"{b['pick_name']} {ln} ({pr})".encode("utf-8"), method="POST",
                                 headers={"Title": "NBA - Play", "Tags": "basketball", "Priority": "high",
                                          "Click": "https://michaelmoshier1-rgb.github.io/ats-tally/"})
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        print("notify failed:", e)


def grade(b, g):
    res = g.get("result") or {}
    if g.get("state") != "final" or res.get("hs") is None:
        return
    cov = (res["hs"] - res["as"] + b["hline"]) * (1 if b["side"] == "home" else -1)
    b["result"] = "win" if cov > 0 else "loss" if cov < 0 else "push"
    b["units"] = round(am_dec(b["price"]) - 1, 4) if cov > 0 else (-1.0 if cov < 0 else 0.0)


def backfill(games, pre, rows):
    """This season so far, walk-forward: weekly weights from games before each week; opener vs DraftKings' close."""
    out = {}
    season = [g for g in games if g["start"][:10] >= SEASON_START and g.get("state") == "final"
              and (g.get("close") or {}).get("spread") and g["close"]["spread"][0] is not None]
    weeks = {}
    for g in season:
        d = date.fromisoformat(g["start"][:10])
        weeks.setdefault(d - timedelta(days=d.weekday()), []).append(g)
    for wk, gs in sorted(weeks.items()):
        tr = [x for x in rows if x["d"] < wk.isoformat()]
        if len(tr) < S.MIN_TRAIN:
            continue
        w = S._fit_all(tr)
        for g in gs:
            r = pre.get(g["id"])
            if not r or r.get("n", 0) < MIN_GAMES:
                continue
            fr = S.fair(w, g, r, [0.0, 0.0])
            c = g["close"]["spread"]
            hit = check(fr, opener(g), c)
            if hit:
                b = bet_rec(g, hit[0], c, "close (filled in)", hit[1], hit[2], fr, True)
                grade(b, g)
                out[g["id"]] = b
    return out


def main():
    now = datetime.now(ET)
    games = sorted(Store().all(SP), key=lambda g: g["start"])
    pre, table, _ = SR.build(games)
    rows = S._train_rows(games, pre)
    state = json.load(open(OUT)) if os.path.exists(OUT) else {}
    bets = {b["gid"]: b for b in state.get("bets", [])}
    if not state.get("filled"):
        bets.update(backfill(games, pre, rows))
        state["filled"] = now.isoformat(timespec="minutes")
    today = now.strftime("%Y-%m-%d")
    w = S._fit_all([x for x in rows if x["d"] < today])
    by_id = {g["id"]: g for g in games}
    made = []
    for g in games:
        if g.get("state") != "pre" or g["id"] in bets or not g.get("snaps"):
            continue
        tip = parse_t(g["start"])
        if not (now < tip <= now + timedelta(minutes=LOCK_MIN)):
            continue
        r = pre.get(g["id"])
        if not r or r.get("n", 0) < MIN_GAMES:
            continue
        c = cur_of(g["snaps"][-1], "spread")
        fr = S.fair(w, g, r, [0.0, 0.0])
        hit = check(fr, opener(g), c)
        if hit:
            b = bet_rec(g, hit[0], c, now.isoformat(timespec="minutes"), hit[1], hit[2], fr, False)
            bets[g["id"]] = b
            made.append(b)
            notify(b)
    # catch-up: GitHub sometimes skips the runs in the last 20 minutes before tip. A game that tipped in the last
    # 12 hours with no bet is judged exactly as the last pre-tip scan would have judged it: same pre-game ratings,
    # priced at Cukey's close (its last 15-minute reading before tip). No alert (the game has already started).
    for g in games:
        if g["id"] in bets:
            continue
        tip = parse_t(g["start"])
        if not (now - timedelta(hours=12) <= tip <= now):
            continue
        c = (g.get("close") or {}).get("spread")
        if not c or c[0] is None:
            pre_tip = [s_ for s_ in (g.get("snaps") or []) if parse_t(s_[0]) <= tip]
            c = cur_of(pre_tip[-1], "spread") if pre_tip else None
        r = pre.get(g["id"])
        if not c or c[0] is None or not r or r.get("n", 0) < MIN_GAMES:
            continue
        fr = S.fair(w, g, r, [0.0, 0.0])
        hit = check(fr, opener(g), c)
        if hit:
            b = bet_rec(g, hit[0], c, "close (late run)", hit[1], hit[2], fr, False)
            bets[g["id"]] = b
            made.append(b)
    for b in bets.values():
        if b["result"] == "pending" and b["gid"] in by_id:
            grade(b, by_id[b["gid"]])
    upcoming = []                                  # today's games: where each stands right now (not bets yet)
    for g in games:
        if g.get("state") != "pre" or g["start"][:10] != today or not g.get("snaps"):
            continue
        r = pre.get(g["id"])
        c = cur_of(g["snaps"][-1], "spread")
        if not r or not c or c[0] is None:
            continue
        fr = S.fair(w, g, r, [0.0, 0.0])
        o = opener(g)
        fh = fr["margin"]
        ec = fh + c[0]
        upcoming.append(dict(gid=g["id"], start=g["start"], tv=g.get("tv"), away=g["away"]["abbr"], home=g["home"]["abbr"],
                             away_logo=g["away"].get("logo"), home_logo=g["home"].get("logo"), fair=round(-fh, 1), open=o[0] if o else None,
                             now=c[0], side=("home" if ec > 0 else "away"), value=round(abs(ec), 1), enough=r.get("n", 0) >= MIN_GAMES,
                             qualifies=bool(check(fr, o, c)) and r.get("n", 0) >= MIN_GAMES))
    rate = [dict(rk=t.get("rk"), abbr=t.get("abbr"), name=t.get("name"), logo=t.get("logo"), w=t.get("w"), l=t.get("l"),
                 em=t.get("adj_em"), o=t.get("adj_o"), d=t.get("adj_d"), pace=t.get("tempo"), elo=t.get("elo"))
            for t in table if t.get("abbr")]
    state.update(updated=now.isoformat(timespec="minutes"), rule=dict(value=VALUE, min_games=MIN_GAMES),
                 bets=sorted(bets.values(), key=lambda b: b["start"]), upcoming=upcoming, ratings=rate)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(state, open(OUT, "w"), separators=(",", ":"))
    print(f"{len(bets)} bets ({len(made)} new), {len(upcoming)} games today")


if __name__ == "__main__":
    main()
