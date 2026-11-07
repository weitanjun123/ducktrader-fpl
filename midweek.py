"""Midweek (non-Premier-League) minutes for PL players via API-Football's free plan.

Used once per gameweek, ~1 day before the FPL deadline. About 5-20 calls
per run (free plan: 100/day). Every response is saved under data/apifootball/
and reused. If the key is missing or the free plan can't see this season,
it returns {} and the bot carries on with FPL data only.
"""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = "https://v3.football.api-sports.io"
ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "data" / "apifootball"
PL_LEAGUE = 39
MAX_CALLS = 30


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", " ", s).strip()


class ApiFootball:
    def __init__(self, key):
        self.key = key
        self.calls = 0

    def get(self, path, params, cache_name=None):
        if cache_name and (CACHE / cache_name).exists():
            return json.loads((CACHE / cache_name).read_text())
        if self.calls >= MAX_CALLS:
            raise RuntimeError("API-Football call budget for this run used up")
        self.calls += 1
        r = requests.get(f"{BASE}/{path}", params=params, headers={"x-apisports-key": self.key}, timeout=30)
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            raise RuntimeError(f"API-Football: {data['errors']}")
        time.sleep(7)   # free plan: 10 calls/minute
        if cache_name:
            CACHE.mkdir(parents=True, exist_ok=True)
            (CACHE / cache_name).write_text(json.dumps(data, separators=(",", ":")))
        return data


ALIASES = {"man utd": "manchester united", "man city": "manchester city", "spurs": "tottenham",
           "nott m forest": "nottingham forest", "wolves": "wolverhampton", "newcastle": "newcastle",
           "brighton": "brighton", "west ham": "west ham", "sheffield utd": "sheffield utd",
           "leicester": "leicester", "ipswich": "ipswich", "leeds": "leeds", "luton": "luton"}


def match_team(fpl_team, af_teams):
    raw = norm(fpl_team["name"])
    for n in dict.fromkeys([raw, ALIASES.get(raw, raw)]):
        for t in af_teams:
            an = norm(t["team"]["name"])
            if an == n or an.startswith(n) or n.startswith(an):
                return t["team"]["id"]
    return None


def match_player(af_name, fpl_players):
    """Match an API-Football name ('B. Saka', 'Bukayo Saka') to a player of the same club."""
    a = norm(af_name).split()
    if not a:
        return None
    last = a[-1]
    cands = [p for p in fpl_players
             if last in norm(p.get("second_name", "")).split() or last == norm(p["web_name"]).split()[-1]]
    if len(cands) > 1 and len(a) > 1:
        first = a[0][0]
        cands = [p for p in cands if norm(p.get("first_name", "")).startswith(first)] or cands
    return cands[0]["id"] if len(cands) == 1 else None


def midweek_minutes(boot, next_deadline: datetime, season: int, days_back=5):
    """{fpl_player_id: minutes played in non-PL games in the days before the deadline}.

    Returns (minutes_by_player, note) where note explains anything that went wrong.
    """
    key = os.environ.get("APIFOOTBALL_KEY")
    if not key:
        return {}, "no API-Football key – midweek games not checked"
    api = ApiFootball(key)
    try:
        teams = api.get("teams", {"league": PL_LEAGUE, "season": season},
                        cache_name=f"teams_{season}.json")["response"]
        if not teams:
            return {}, f"API-Football free plan has no {season} Premier League data"
        idmap = {}
        for t in boot["teams"]:
            af = match_team(t, teams)
            if af:
                idmap[af] = t["id"]
        start = (next_deadline - timedelta(days=days_back)).date()
        today = datetime.now(timezone.utc).date()
        fixtures = []
        d = start
        while d <= min(today, next_deadline.date()):
            name = f"fixtures_{d.isoformat()}.json" if d < today else None   # today's may still change
            resp = api.get("fixtures", {"date": d.isoformat()}, cache_name=name)["response"]
            for fx in resp:
                if fx["league"]["id"] == PL_LEAGUE:
                    continue                                   # PL games are in the FPL data already
                if fx["fixture"]["status"]["short"] not in ("FT", "AET", "PEN"):
                    continue
                if fx["teams"]["home"]["id"] in idmap or fx["teams"]["away"]["id"] in idmap:
                    fixtures.append(fx)
            d += timedelta(days=1)
        by_team = {}
        for p in boot["elements"]:
            by_team.setdefault(p["team"], []).append(p)
        minutes, games = {}, []
        for fx in fixtures:
            fid = fx["fixture"]["id"]
            data = api.get("fixtures/players", {"fixture": fid}, cache_name=f"players_{fid}.json")["response"]
            for side in data:
                fpl_tid = idmap.get(side["team"]["id"])
                if not fpl_tid:
                    continue
                games.append(f"{side['team']['name']} ({fx['league']['name']})")
                for pl in side["players"]:
                    mins = (pl["statistics"][0]["games"].get("minutes") or 0) if pl.get("statistics") else 0
                    pid = match_player(pl["player"]["name"], by_team.get(fpl_tid, []))
                    if pid:
                        minutes[pid] = minutes.get(pid, 0) + mins
        note = (f"midweek: {len(games)} cup/European games checked" if games
                else "midweek: no cup/European games for PL clubs")
        return minutes, note + f" ({api.calls} API calls)"
    except Exception as e:  # never break the weekly DM over this
        return {}, f"midweek check skipped ({str(e)[:120]})"
