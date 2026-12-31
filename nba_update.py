#!/usr/bin/env python3
"""nba_update.py - builds nba/data/nba_today.json.
History : Basketball-Reference Daily Leaders, one page per date, cached in nba_history.json
          (finished dates are never re-fetched; yesterday is always re-fetched).
Today   : ESPN scoreboard (who plays) + ESPN injuries, refreshed on every run."""
import os, json, time, unicodedata, requests, pytz
import pandas as pd
from io import StringIO
from datetime import datetime, date, timedelta
from pathlib import Path

SEASON_START = date(2026, 10, 15)   # first date to load - edit if the season opened later
BBR = "https://www.basketball-reference.com/friv/dailyleaders.fcgi"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
PAUSE = 7     # seconds between Basketball-Reference requests (they rate-limit)
MAX_NEW = 12  # max dates fetched per run, so the full season loads over a few runs
D = Path("nba/data"); D.mkdir(parents=True, exist_ok=True)
HIST, OUT, LINES = D / "nba_history.json", D / "nba_today.json", D / "nba_lines.json"
FLOOR = D / "nba_floor.json"     # who was on the floor, per game (from ESPN play-by-play)
MAX_PBP = 20                    # max new games of play-by-play fetched per run
TEAMS = D / "nba_teams.json"     # team pace + ratings, built from the box scores
TEAMKEYS = ("fga", "fta", "orb", "tov")   # kept in history, left out of the per-player logs the page loads
STATUS = D / "nba_status.json"   # last errors + missing dates, for troubleshooting
ET = pytz.timezone("America/New_York")
# Vegas player-prop lines (The Odds API). Cost = markets x 1 credit per game, so 4 markets = 4 credits/game.
ODDS = "https://api.the-odds-api.com/v4/sports/basketball_nba"
MARKETS = {"player_points": "pts", "player_rebounds": "reb", "player_assists": "ast", "player_threes": "tpm"}
# optional extras (+1 credit per game each): "player_blocks": "blk", "player_steals": "stl", "player_points_rebounds_assists": "pra"
BOOKS = "draftkings,fanduel"
REFRESH_HOURS = 0   # 0 = fetch lines once per day; e.g. 6 = refresh every 6h until tip-off (uses more credits)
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
    except (ValueError, ImportError): return []        # no table found = no games that day
    for t in tables:
        if {"Player", "PTS", "TRB"} <= set(map(str, t.columns)): break
    else: return []
    t = t[t.iloc[:, 0].astype(str) != "Rk"].reset_index(drop=True)
    out = []
    for i, row in t.iterrows():
        out.append({"name": clean(row["Player"]), "team": norm(row["Tm"]), "opp": norm(t.iloc[i, 4]),
                    "ha": "@" if str(t.iloc[i, 3]).strip() == "@" else "", "res": str(t.iloc[i, 5]).strip(),
                    "min": mins(row["MP"]), "pts": num(row["PTS"]), "reb": num(row["TRB"]), "ast": num(row["AST"]),
                    "blk": num(row["BLK"]), "stl": num(row["STL"]), "tpm": num(row["3P"]),
                    "fga": num(row.get("FGA")), "fta": num(row.get("FTA")), "orb": num(row.get("ORB")), "tov": num(row.get("TOV"))})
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

def gsec(p):   # a play's position as game-seconds elapsed (regulation 720s/quarter, OT 300s)
    per, c = p["period"]["number"], str(p["clock"]["displayValue"])
    left = int(c.split(":")[0]) * 60 + float(c.split(":")[1]) if ":" in c else float(c)
    return (per - 1) * 720 + 720 - left if per <= 4 else 2880 + (per - 5) * 300 + 300 - left

def floor_game(eid):
    """Stints on the floor for each player: {team: {player: [[start, end], ...]}} in game-seconds."""
    j = espn("summary", event=eid); team, on = {}, {}
    for t in j.get("boxscore", {}).get("players", []):
        ab = norm(t["team"]["abbreviation"])
        for grp in t.get("statistics", []):
            for a in grp.get("athletes", []):
                nm = clean(a["athlete"]["displayName"]); team[nm] = ab
                if a.get("starter"): on[nm] = 0
    plays = j.get("plays", [])
    if not plays or not on: raise ValueError("no plays/starters in ESPN summary")
    st, end = {}, 0
    for p in plays:
        t = gsec(p); end = max(end, t)
        if " enters the game for " in p.get("text", ""):
            a, b = [clean(x).rstrip(". ") for x in p["text"].split(" enters the game for ", 1)]
            if b in on: st.setdefault(b, []).append([on.pop(b), t])
            on[a] = t
    per = plays[-1]["period"]["number"]
    end = max(end, 2880 if per <= 4 else 2880 + (per - 4) * 300)
    for n, s in on.items(): st.setdefault(n, []).append([s, end])
    out = {}
    for n, s in st.items():
        if n in team: out.setdefault(team[n], {})[n] = [[int(a), int(b)] for a, b in s if b > a]
    return {"end": int(end), "teams": out}

def update_floor(tg, teams, today):
    fl = json.loads(FLOOR.read_text()) if FLOOR.exists() else {"events": {}, "_idx": {}}
    new, errs = 0, []
    for t in teams:
        for d in sorted(tg.get(t, {}), reverse=True)[:10]:          # that team's last 10 games
            if d >= str(today): continue
            try:
                if d not in fl["_idx"]:
                    fl["_idx"][d] = [{"id": e["id"], **{c["homeAway"]: norm(c["team"]["abbreviation"]) for c in e["competitions"][0]["competitors"]}}
                                     for e in espn("scoreboard", dates=d.replace("-", "")).get("events", [])]
                ev = next((e for e in fl["_idx"][d] if t in (e["home"], e["away"])), None)
                if not ev or ev["id"] in fl["events"]: continue
                if new >= MAX_PBP: continue
                fl["events"][ev["id"]] = {"date": d, "home": ev["home"], "away": ev["away"], **floor_game(ev["id"])}
                new += 1; time.sleep(0.5)
            except Exception as e: errs.append(f"{t} {d}: {type(e).__name__} {str(e)[:120]}")
    FLOOR.write_text(json.dumps(fl)); print(f"floor: {len(fl['events'])} games ({new} new), errors: {len(errs)}")
    return errs[:15]

def fetch_lines(today, now, lines):
    key = os.environ.get("ODDS_API_KEY")
    if not key: print("no ODDS_API_KEY set - skipping Vegas lines"); return
    day = lines.setdefault(str(today), {"_at": 0, "players": {}})
    if day["_at"] and (not REFRESH_HOURS or time.time() - day["_at"] < REFRESH_HOURS * 3600): return
    k = {"apiKey": key}; seen = set()
    evs = S.get(f"{ODDS}/events", params=k, timeout=20); evs.raise_for_status()
    for ev in evs.json():
        start = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
        if start.astimezone(ET).date() != today or start <= now: continue   # tonight's games not yet started
        r = S.get(f"{ODDS}/events/{ev['id']}/odds", timeout=30,
                  params={**k, "regions": "us", "bookmakers": BOOKS, "markets": ",".join(MARKETS)})
        if r.status_code != 200: print("odds failed", r.status_code, r.text[:150]); continue
        for bk in r.json().get("bookmakers", []):            # first book listed wins for each player/stat
            for m in bk.get("markets", []):
                for o in m.get("outcomes", []):
                    nm = clean(o.get("description", "")); st = MARKETS.get(m["key"])
                    if o.get("name") == "Over" and "point" in o and (nm, st) not in seen:
                        seen.add((nm, st)); day["players"].setdefault(nm, {})[st] = o["point"]
        time.sleep(1)
    day["_at"] = time.time(); print(f"lines saved for {len(day['players'])} players")

def team_table(hist):
    """Per-team pace and ratings. Possessions = FGA + 0.44*FTA - ORB + TOV for each team, averaged across
    the two teams in the game (an estimate - Basketball-Reference's own formula also uses DRB)."""
    tot = {}
    for k, rows in hist.items():
        for r in rows:
            t = tot.setdefault((k, r["team"]), {"opp": r["opp"], "fga": 0, "fta": 0, "orb": 0, "tov": 0, "pts": 0, "min": 0})
            for f in ("fga", "fta", "orb", "tov", "pts", "min"): t[f] += r.get(f, 0)
    per = {}
    for (k, tm), a in tot.items():
        b = tot.get((k, a["opp"]))
        if not b or a["fga"] <= 0 or b["fga"] <= 0 or a["min"] < 200: continue
        pa, pb = a["fga"] + .44 * a["fta"] - a["orb"] + a["tov"], b["fga"] + .44 * b["fta"] - b["orb"] + b["tov"]
        poss = (pa + pb) / 2
        per.setdefault(tm, []).append({"d": k, "poss": poss, "pace": poss * 48 / (a["min"] / 5), "pts": a["pts"], "opp": b["pts"]})
    out = {}
    for tm, g in per.items():
        g.sort(key=lambda x: x["d"]); P = sum(x["poss"] for x in g)
        out[tm] = {"gp": len(g), "pace": round(sum(x["pace"] for x in g) / len(g), 1),
                   "l10": round(sum(x["pace"] for x in g[-10:]) / len(g[-10:]), 1),
                   "ortg": round(100 * sum(x["pts"] for x in g) / P, 1), "drtg": round(100 * sum(x["opp"] for x in g) / P, 1)}
        out[tm]["net"] = round(out[tm]["ortg"] - out[tm]["drtg"], 1)
    lg = round(sum(v["pace"] for v in out.values()) / len(out), 1) if out else None
    return {"league_pace": lg, "teams": out}

def main():
    now = datetime.now(ET); today = now.date()
    hist = json.loads(HIST.read_text()) if HIST.exists() else {}
    status = json.loads(STATUS.read_text()) if STATUS.exists() else {}
    new, errs = 0, []
    if status.get("blocked_until", 0) > time.time():
        print("history paused (site blocked us earlier); retrying later")
    else:
        for n in range((today - SEASON_START).days):             # season start .. yesterday
            d = SEASON_START + timedelta(n); k = str(d)
            stale = bool(hist.get(k)) and "fga" not in hist[k][0]     # saved before team totals existed
            if k in hist and not stale and d != today - timedelta(1): continue
            if new >= MAX_NEW: break
            try: hist[k] = bbr_day(d); new += 1
            except RuntimeError as e:                              # blocked / rate-limited: back off 2 hours
                status["blocked_until"] = time.time() + 7200; errs.append(f"{k}: {e}"); break
            except Exception as e: errs.append(f"{k}: {type(e).__name__} {str(e)[:150]}")
            time.sleep(PAUSE)
    HIST.write_text(json.dumps(hist))
    try:
        tt = team_table(hist); tt["updated"] = now.isoformat(); TEAMS.write_text(json.dumps(tt))
        status["team_totals"] = f"{len(tt['teams'])} teams" if tt["teams"] else "none yet - FGA/FTA/ORB/TOV not found or still loading"
    except Exception as e: status["team_totals"] = f"failed: {type(e).__name__} {str(e)[:120]}"
    miss = [str(SEASON_START + timedelta(n)) for n in range((today - SEASON_START).days) if str(SEASON_START + timedelta(n)) not in hist]
    status.update({"checked": now.isoformat(), "errors": errs, "missing_dates": miss})
    STATUS.write_text(json.dumps(status)); print(f"history: {len(hist)} dates, {len(miss)} missing, errors: {errs}")

    lines = json.loads(LINES.read_text()) if LINES.exists() else {}
    try: fetch_lines(today, now, lines)
    except Exception as e: print("lines fetch failed:", e)
    LINES.write_text(json.dumps(lines))
    pl = lambda d, n: lines.get(d, {}).get("players", {}).get(n)

    games = todays_games(str(today)); print(f"{today}: {len(games)} games")
    try: inj = injuries()
    except Exception as e: print("injury fetch failed:", e); inj = {}

    logs = {}
    for k in sorted(hist, reverse=True):
        for g in hist[k]:
            e = {**{x: y for x, y in g.items() if x not in TEAMKEYS}, "date": k}; ln = pl(k, g["name"])
            if ln: e["ln"] = ln
            logs.setdefault(g["name"], []).append(e)
    tg = {}                                                     # team -> {date: row}: every game each team played
    for k in sorted(hist):
        for g in hist[k]: tg.setdefault(g["team"], {})[k] = g
    opp = {}
    for g in games: opp[g["home"]] = (g["away"], True, g); opp[g["away"]] = (g["home"], False, g)
    status["floor_errors"] = update_floor(tg, list(opp), today)
    STATUS.write_text(json.dumps(status))
    players = []
    for name, log in logs.items():
        team = log[0]["team"]                                    # most recent team
        if team not in opp: continue
        avg_min = sum(x["min"] for x in log) / len(log)
        if avg_min < 10 and name not in inj: continue
        first = min(x["date"] for x in log if x["team"] == team)      # missed team games since joining the team
        have = {x["date"] for x in log}
        zero = dict(min=0, pts=0, reb=0, ast=0, blk=0, stl=0, tpm=0, dnp=True)
        missed = [{**zero, "date": d, "opp": r["opp"], "ha": r["ha"], "res": r["res"]}
                  for d, r in tg.get(team, {}).items() if d >= first and d not in have]
        log = sorted(log + missed, key=lambda x: x["date"], reverse=True)
        o, home, g = opp[team]
        players.append({"id": str(len(players)), "name": name, "team": team, "opp": o, "home": home,
                        "tip": g["tip"], "state": g["state"], "injury": inj.get(name), "today": pl(str(today), name) or {}, "log": log})
    OUT.write_text(json.dumps({"updated": now.isoformat(), "date": str(today), "games": games, "players": players}))
    print(f"wrote {len(players)} players")

if __name__ == "__main__":
    main()
