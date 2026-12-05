#!/usr/bin/env python3
"""nba_update.py - builds nba/data/nba_today.json.
History : Basketball-Reference Daily Leaders, one page per date, cached in nba_history.json
          (finished dates are never re-fetched; yesterday is always re-fetched).
Today   : ESPN scoreboard (who plays) + ESPN injuries, refreshed on every run."""
import json, time, unicodedata, requests, pytz
import pandas as pd
from io import StringIO
from datetime import datetime, date, timedelta
from pathlib import Path

SEASON_START = date(2026, 10, 20)   # first date to load - edit if the season opened later
BBR = "https://www.basketball-reference.com/friv/dailyleaders.fcgi"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
PAUSE = 4  # seconds between Basketball-Reference requests (be polite; they rate-limit)
D = Path("nba/data"); D.mkdir(parents=True, exist_ok=True)
HIST, OUT = D / "nba_history.json", D / "nba_today.json"
S = requests.Session(); S.headers["User-Agent"] = "Mozilla/5.0 (personal stat tracker)"
ALIAS = {"PHO": "PHX", "BRK": "BKN", "CHO": "CHA", "GS": "GSW", "NY": "NYK", "SA": "SAS",
         "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}

def norm(t): t = str(t).upper(); return ALIAS.get(t, t)
def clean(n): return "".join(c for c in unicodedata.normalize("NFD", str(n)) if unicodedata.category(c) != "Mn").strip()
def num(x):
    try: return float(x)
    except (TypeError, ValueError): return 0.0
def mins(x):
    try: m, s = str(x).split(":"); return round(int(m) + int(s) / 60, 1)
    except ValueError: return 0.0

def bbr_day(d):
    r = S.get(BBR, params={"month": d.month, "day": d.day, "year": d.year, "type": "all"}, timeout=30)
    if r.status_code in (403, 429): raise RuntimeError(f"blocked by site (HTTP {r.status_code})")
    r.raise_for_status()
    try: tables = pd.read_html(StringIO(r.text))
    except ValueError: return []                      # no table = no games that day
    for t in tables:
        if {"Player", "PTS", "TRB"} <= set(map(str, t.columns)): break
    else: return []
    t = t[t.iloc[:, 0].astype(str) != "Rk"].reset_index(drop=True)
    out = []
    for i, row in t.iterrows():
        out.append({"name": clean(row["Player"]), "team": norm(row["Tm"]), "opp": norm(t.iloc[i, 4]),
                    "ha": "@" if str(t.iloc[i, 3]).strip() == "@" else "", "res": str(t.iloc[i, 5]).strip(),
                    "min": mins(row["MP"]), "pts": num(row["PTS"]), "reb": num(row["TRB"]), "ast": num(row["AST"]),
                    "blk": num(row["BLK"]), "stl": num(row["STL"]), "tpm": num(row["3P"])})
    return out

def espn(path, **p):
    r = S.get(f"{ESPN}/{path}", params=p, timeout=20); r.raise_for_status(); return r.json()

def todays_games(day):
    out = []
    for ev in espn("scoreboard", dates=day.replace("-", "")).get("events", []):
        t = {c["homeAway"]: norm(c["team"]["abbreviation"]) for c in ev["competitions"][0]["competitors"]}
        out.append({"tip": ev["date"], "state": ev["status"]["type"]["state"], "home": t["home"], "away": t["away"]})
    return out

def injuries():
    out = {}
    for t in espn("injuries").get("injuries", []):
        for i in t.get("injuries", []):
            out[clean(i.get("athlete", {}).get("displayName", ""))] = {
                "status": i.get("status", ""), "note": (i.get("shortComment") or "")[:200]}
    return out

def main():
    now = datetime.now(pytz.timezone("America/New_York")); today = now.date()
    hist = json.loads(HIST.read_text()) if HIST.exists() else {}
    new = 0
    try:
        for n in range((today - SEASON_START).days):             # season start .. yesterday
            d = SEASON_START + timedelta(n); k = str(d)
            if k in hist and d != today - timedelta(1): continue
            hist[k] = bbr_day(d); new += 1; time.sleep(PAUSE)
    except Exception as e:
        print("history fetch stopped:", e, "- progress saved, next run continues")
    HIST.write_text(json.dumps(hist)); print(f"history: {len(hist)} dates ({new} fetched)")

    games = todays_games(str(today)); print(f"{today}: {len(games)} games")
    try: inj = injuries()
    except Exception as e: print("injury fetch failed:", e); inj = {}

    logs = {}
    for k in sorted(hist, reverse=True):
        for g in hist[k]: logs.setdefault(g["name"], []).append({**g, "date": k})
    opp = {}
    for g in games: opp[g["home"]] = (g["away"], True, g); opp[g["away"]] = (g["home"], False, g)
    players = []
    for name, log in logs.items():
        team = log[0]["team"]                                    # most recent team
        if team not in opp: continue
        avg_min = sum(x["min"] for x in log) / len(log)
        if avg_min < 10 and name not in inj: continue
        o, home, g = opp[team]
        players.append({"id": str(len(players)), "name": name, "team": team, "opp": o, "home": home,
                        "tip": g["tip"], "state": g["state"], "injury": inj.get(name), "log": log})
    OUT.write_text(json.dumps({"updated": now.isoformat(), "date": str(today), "games": games, "players": players}))
    print(f"wrote {len(players)} players")

if __name__ == "__main__":
    main()
