#!/usr/bin/env python3
"""DuckTrader FPL transfer bot.

Pulls the free official FPL API, projects every player's points for the
next 3 and 5 gameweeks, searches all legal 0/1/2-transfer moves for one
FPL team, and DMs the result to Telegram.

Env vars:
  FPL_TEAM_ID          FPL entry id (default 733983)
  TELEGRAM_BOT_TOKEN   bot token (no message is sent if missing)
  TELEGRAM_CHAT_ID     chat to DM (Tan's user id)
  FREE_TRANSFERS       optional override of free transfers available
  FORCE                "1" = send now even if the deadline is not ~24h away
  DRY_RUN              "1" = print the message instead of sending
  FPL_DATA_DIR         use saved JSON from this folder instead of the API (testing)
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

import requests

API = "https://fantasy.premierleague.com/api"
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
POS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
GOAL_PTS = {1: 6, 2: 6, 3: 5, 4: 4}
CS_PTS = {1: 4, 2: 4, 3: 1, 4: 0}
DC_THRESHOLD = {1: None, 2: 10, 3: 12, 4: 12}   # 2025/26 defensive contribution rule
HORIZONS = (3, 5)
HIT = 4
PREMIUM_COST = 90      # £9.0m+: flag if the model leaves him out of your best XI
CLOSE_CAPTAIN = 1.0
CAPTAIN_ACTUAL_W = 0.15   # captain ranking: 85% xG/xA, 15% real goals/assists (Tan, Dec 2026)
PEN_XG90 = {1: 0.09, 2: 0.02}   # extra xG per 90 for 1st / 2nd choice penalty takers
CAPT: dict[int, float] = {}     # captain score for the first projected GW
ROLL_VALUE = 2.0       # a banked free transfer is worth ~2 pts next week (Tan, Dec 2026)
DIFF_OWN = 15.0        # "differential" = owned by under 15% of managers
WAIT_GAIN = 0.5        # a move gaining less than this in the coming GW is flagged "buy next week"
TIMING_ROWS = 2        # moves per list that get a fixture/timing line    # xPts gap under which both captain options are shown
SEND_WINDOW_H = (16, 44)   # send when the deadline is this many hours away (bot wakes once a day)
RECENT_GWS = 6
CALIBRATION_FILE = ROOT / "calibration.json"
DEFAULT_PARAMS = {
    "actual_w_player": 0.5,   # share of real goals/assists vs xG/xA in player rates
    "actual_w_team": 0.65,    # share of real goals scored/conceded vs xG/xGC in team ratings
    "team_shrink_games": 3,   # games of pull toward league average for team ratings
    "recent_w": 0.45,         # weight of the last 6 GWs vs the whole season
    "home_adv": 1.12,         # home team goals multiplier (away gets 2 - home_adv - 0.02)
    "pos_mult": {"1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},  # per-position correction
    "midweek_full_mult": 0.92,  # minutes multiplier next GW after 75+ min in a cup/European game
}
LAST_EXP_MIN: dict[int, float] = {}   # expected minutes for the first projected GW (for the scorecard)
LAST_HAUL: dict[int, float] = {}      # chance of 10+ pts as captain (5+ raw) in the first projected GW


def load_params():
    p = json.loads(json.dumps(DEFAULT_PARAMS))
    if CALIBRATION_FILE.exists():
        p.update(json.loads(CALIBRATION_FILE.read_text()).get("params", {}))
    return p


PARAMS = load_params()
HEADERS = {"User-Agent": "ducktrader-fpl-bot"}


# --------------------------------------------------------------------- data
class Fpl:
    def __init__(self, data_dir: str | None = None):
        self.data_dir = Path(data_dir) if data_dir else None
        self.raw: dict[str, object] = {}

    def get(self, path: str):
        key = path.strip("/").replace("/", "_") + ".json"
        if self.data_dir:
            f = self.data_dir / key
            return json.loads(f.read_text()) if f.exists() else None
        for attempt in range(4):
            try:
                r = requests.get(f"{API}/{path}", headers=HEADERS, timeout=30)
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                data = r.json()
                self.raw[key] = data
                return data
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(3 * (attempt + 1))

    def save(self, folder: Path, names: tuple[str, ...]):
        folder.mkdir(parents=True, exist_ok=True)
        for k, v in self.raw.items():
            if any(k.startswith(n) for n in names):
                (folder / k).write_text(json.dumps(v, separators=(",", ":")))


def f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------- team model
def team_ratings(teams, fixtures, players):
    """Attack/defence multipliers per team from goals + xG (blended, shrunk)."""
    gp = {t["id"]: 0 for t in teams}
    gf = {t["id"]: 0.0 for t in teams}
    ga = {t["id"]: 0.0 for t in teams}
    for fx in fixtures:
        if not fx.get("finished") or fx.get("team_h_score") is None:
            continue
        h, a = fx["team_h"], fx["team_a"]
        gp[h] += 1; gp[a] += 1
        gf[h] += fx["team_h_score"]; ga[h] += fx["team_a_score"]
        gf[a] += fx["team_a_score"]; ga[a] += fx["team_h_score"]
    xg = {t["id"]: 0.0 for t in teams}
    xgc = {t["id"]: 0.0 for t in teams}
    for p in players:
        xg[p["team"]] += f(p.get("expected_goals"))
        if p["element_type"] == 1:      # keepers play 90: their xGC ~= team xGC
            xgc[p["team"]] += f(p.get("expected_goals_conceded"))
    tot_games = max(1, sum(gp.values()))
    league_avg = max(0.8, (sum(gf.values()) + sum(xg.values())) / 2 / tot_games)
    k = PARAMS["team_shrink_games"]
    wa, wx = PARAMS["actual_w_team"], 1 - PARAMS["actual_w_team"]
    att, dfn = {}, {}
    for tid in gp:
        n = gp[tid]
        f_for = (wa * gf[tid] + wx * xg[tid] + k * league_avg) / (n + k)
        f_ag = (wa * ga[tid] + wx * xgc[tid] + k * league_avg) / (n + k)
        att[tid] = f_for / league_avg
        dfn[tid] = f_ag / league_avg      # >1 = leaky defence
    return att, dfn, league_avg


def fixture_lambdas(fixtures, att, dfn, avg, gws):
    """{team: {gw: [(goals_for, goals_against), ...]}} for upcoming gws."""
    out: dict[int, dict[int, list]] = {}
    for fx in fixtures:
        gw = fx.get("event")
        if gw not in gws or fx.get("finished"):
            continue
        h, a = fx["team_h"], fx["team_a"]
        lh = avg * att[h] * dfn[a] * PARAMS["home_adv"]
        la = avg * att[a] * dfn[h] * (2 - PARAMS["home_adv"] - 0.02)
        out.setdefault(h, {}).setdefault(gw, []).append((lh, la, a, True))
        out.setdefault(a, {}).setdefault(gw, []).append((la, lh, h, False))
    return out


# ------------------------------------------------------------- player model
def poisson_ge(mu, k):
    if mu <= 0:
        return 0.0
    s, term = 0.0, math.exp(-mu)
    for i in range(k):
        s += term
        term *= mu / (i + 1)
    return max(0.0, 1 - s)


SUSPENDED_SEEN = {}   # player id -> number of games ignored as suspension (for the run log)


def suspension_games(hist):
    """Indexes of history rows the player missed through a red-card ban.

    Premier League bans: straight red = 3 games, red for a second yellow = 1 game.
    Those games say nothing about whether the manager picks him, so they must not
    lower his expected minutes."""
    out = set()
    for i, h in enumerate(hist or []):
        if f(h.get("red_cards")) >= 1:
            ban = 1 if f(h.get("yellow_cards")) >= 1 else 3
            j = i + 1
            while ban and j < len(hist):
                if f(hist[j].get("minutes")) == 0:
                    out.add(j)
                ban -= 1
                j += 1
    return out


INJURY_SEEN = {}   # player id -> number of games ignored as injury absence (for the run log)


def injury_games(hist, min_run=2, avail_start_rate=0.6):
    """Indexes of history rows missed through (likely) injury, not rotation.

    A run of min_run+ games in a row with 0 minutes, followed later by an appearance,
    counts as an injury absence when the player started most of the games he was
    available for. Rotation players (low start rate outside those runs) are left alone."""
    rows = hist or []
    runs, i = [], 0
    while i < len(rows):
        if f(rows[i].get("minutes")) == 0:
            j = i
            while j < len(rows) and f(rows[j].get("minutes")) == 0:
                j += 1
            if j - i >= min_run and j < len(rows):   # he came back afterwards
                runs.append(range(i, j))
            i = j
        else:
            i += 1
    if not runs:
        return set()
    out = {k for r in runs for k in r}
    rest = [h for k, h in enumerate(rows) if k not in out]
    if not rest:
        return set()
    started = sum(1 for h in rest if f(h.get("starts")) >= 1 or f(h.get("minutes")) >= 60)
    return out if started / len(rest) >= avail_start_rate else set()


def player_rates(p, hist, team_games, captain_mode=False):
    """Per-90 rates (blended season + recent) and minutes expectation.

    captain_mode: judge on underlying numbers – mostly xG/xA (luck stripped out), minutes from the
    last 3 games, and a penalty-taker bonus. Used only to rank captain options."""
    mins = f(p.get("minutes"))
    starts = f(p.get("starts"))
    susp = suspension_games(hist)
    if susp:   # drop red-card ban games: absent through suspension, not dropped
        hist = [h for i, h in enumerate(hist) if i not in susp]
        team_games = max(1, team_games - len(susp))
        SUSPENDED_SEEN[p["id"]] = len(susp)
    inj = injury_games(hist)
    if inj:   # drop injury absences: missing through injury says nothing about being picked
        hist = [h for i, h in enumerate(hist) if i not in inj]
        team_games = max(1, team_games - len(inj))
        INJURY_SEEN[p["id"]] = len(inj)
    pos = p["element_type"]
    prior = {1: (0.0, 0.03), 2: (0.04, 0.06), 3: (0.15, 0.13), 4: (0.33, 0.10)}[pos]
    k = 3.0  # 270 minutes of shrinkage
    n90 = mins / 90
    w = CAPTAIN_ACTUAL_W if captain_mode else PARAMS["actual_w_player"]
    mix_g = lambda d, xg_key="expected_goals", g_key="goals_scored": (1 - w) * f(d.get(xg_key)) + w * f(d.get(g_key))
    mix_a = lambda d: (1 - w) * f(d.get("expected_assists")) + w * f(d.get("assists"))
    xg90 = (mix_g(p) + prior[0] * k) / (n90 + k)
    xa90 = (mix_a(p) + prior[1] * k) / (n90 + k)

    # recent form from element-summary history
    rec_min = rec_xg = rec_xa = 0.0
    rec_games = 0
    if hist:
        last = hist[-RECENT_GWS:]
        rec_games = len({h["round"] for h in last})
        for h in last:
            rec_min += f(h.get("minutes"))
            rec_xg += mix_g(h)
            rec_xa += mix_a(h)
        if rec_min >= 180:
            r90 = rec_min / 90
            rw = PARAMS["recent_w"]
            xg90 = (1 - rw) * xg90 + rw * (rec_xg + prior[0] * k) / (r90 + k)
            xa90 = (1 - rw) * xa90 + rw * (rec_xa + prior[1] * k) / (r90 + k)

    # penalty takers: add the team's typical penalty xG (captain ranking only)
    if captain_mode:
        xg90 += PEN_XG90.get(p.get("penalties_order") or 0, 0.0)

    # minutes: share of team games started, leaning on recent games
    season_start_rate = starts / team_games if team_games else 0.5
    mins_per_app = mins / max(starts, 1) if starts else 60
    mins_per_app = min(90.0, max(45.0, mins_per_app))
    if rec_games:
        rec_rate = min(1.0, rec_min / (90 * rec_games))
        exp_share = 0.35 * min(1.0, season_start_rate * mins_per_app / 90) + 0.65 * rec_rate
    else:
        exp_share = min(1.0, season_start_rate * mins_per_app / 90)
    chance = p.get("chance_of_playing_next_round")
    status = p.get("status", "a")
    if status in ("i", "s", "u", "n") and chance is None:
        chance = 0
    avail = 1.0 if chance is None else f(chance) / 100
    if captain_mode and hist:
        last3 = [f(h.get("minutes")) for h in hist[-3:]]
        if last3:   # how long he actually stays on the pitch lately (early subs cut captain value)
            exp_share = 0.5 * exp_share + 0.5 * (sum(last3) / (90 * len(last3)))
    exp_min = min(90.0, 90 * exp_share * avail * PARAMS.get("minutes_mult", 1.0))
    p60 = min(0.97, exp_min / 90 * 1.05) if exp_min >= 50 else exp_min / 90 * 0.7

    per90 = lambda key: f(p.get(key)) / max(n90, 1)
    return {
        "xg90": xg90, "xa90": xa90, "exp_min": exp_min, "p60": p60,
        "avail_next": avail,
        "bonus90": (f(p.get("bonus")) + 0.2 * k) / (n90 + k),
        "saves90": per90("saves"),
        "dc90": per90("defensive_contribution"),
        "yc90": per90("yellow_cards"),
    }


def xpts_fixture(pos, r, lam_for, lam_ag, team_att):
    m = r["exp_min"] / 90
    if m <= 0:
        return 0.0
    scale = lam_for / max(0.3, team_att)   # fixture vs the team's usual output
    xg = r["xg90"] * m * scale
    xa = r["xa90"] * m * scale
    pts = 1 * min(1.0, m * 1.15) + 1 * r["p60"]          # appearance
    pts += GOAL_PTS[pos] * xg + 3 * xa
    cs = math.exp(-lam_ag) * r["p60"]
    pts += CS_PTS[pos] * cs
    if pos in (1, 2):
        pts -= 0.5 * lam_ag * m * 0.85                    # -1 per 2 conceded
    if pos == 1:
        pts += r["saves90"] * m / 3 * (0.6 + 0.4 * lam_ag / 1.4)
    thr = DC_THRESHOLD[pos]
    if thr:
        pts += 2 * poisson_ge(r["dc90"] * m, thr) * min(1, r["p60"] / 0.8 if r["p60"] else 0)
    pts += r["bonus90"] * m * (0.7 + 0.3 * scale)
    pts -= r["yc90"] * m
    return max(0.0, pts) * PARAMS["pos_mult"].get(str(pos), 1.0)


def haul_chance(pos, r, fixtures_lams, team_att):
    """Rough chance of a 5+ point return (= 10+ as captain): goal/assist, or clean sheet for GK/DEF."""
    miss = 1.0
    m = r["exp_min"] / 90
    for lf, la, *_ in fixtures_lams:
        if m <= 0:
            continue
        scale = lf / max(0.3, team_att)
        mu = (r["xg90"] + r["xa90"]) * m * scale
        no_ret = math.exp(-mu)
        if pos in (1, 2):
            no_ret *= 1 - math.exp(-la) * r["p60"]
        miss *= no_ret
    return 1 - miss


def free_hit_squad(players, proj, gw, budget):
    """Best one-week 15 for a Free Hit (MILP). Returns (squad, xi, captain) or None."""
    try:
        import numpy as np
        from scipy.optimize import Bounds, LinearConstraint, milp
    except ImportError:
        return None
    cand = [p for p in players if proj.get(p["id"], {}).get(gw, 0) > 0.5 or p["now_cost"] <= 45]
    n = len(cand)
    if n < 15:
        return None
    pts = np.array([proj.get(p["id"], {}).get(gw, 0.0) for p in cand])
    cost = np.array([p["now_cost"] for p in cand], dtype=float)
    pos = np.array([p["element_type"] for p in cand])
    team = np.array([p["team"] for p in cand])
    Z = np.zeros(n)
    rows, lo, hi = [], [], []

    def add(a, l, u):
        rows.append(np.concatenate(a)); lo.append(l); hi.append(u)
    add([cost, Z, Z], 0, budget)
    for t, (sq, mn, mx) in {1: (2, 1, 1), 2: (5, 3, 5), 3: (5, 2, 5), 4: (3, 1, 3)}.items():
        msk = (pos == t).astype(float)
        add([msk, Z, Z], sq, sq); add([Z, msk, Z], mn, mx)
    add([Z, np.ones(n), Z], 11, 11)
    add([Z, Z, np.ones(n)], 1, 1)
    for t in set(team.tolist()):
        add([(team == t).astype(float), Z, Z], 0, 3)
    eye = np.eye(n)
    for i in range(n):
        add([-eye[i], eye[i], Z], -1, 0)   # starter must be in squad
        add([Z, -eye[i], eye[i]], -1, 0)   # captain must start
    # tiny bench weight so the bench is cheap-but-useful, not empty money
    obj = -np.concatenate([0.01 * pts - 0.001 * cost / 10, 0.99 * pts, pts])
    res = milp(obj, constraints=LinearConstraint(np.array(rows), lo, hi),
               integrality=np.ones(3 * n), bounds=Bounds(0, 1))
    if not res.success:
        return None
    x, s, c = res.x[:n] > .5, res.x[n:2 * n] > .5, res.x[2 * n:] > .5
    ids = lambda m: [cand[i]["id"] for i in range(n) if m[i]]
    return ids(x), ids(s), ids(c)[0]


def project(players, teams, fixtures, histories, next_gw, last_gw, midweek=None):
    att, dfn, avg = team_ratings(teams, fixtures, players)
    gws = list(range(next_gw, min(next_gw + max(HORIZONS), last_gw + 1)))
    lam = fixture_lambdas(fixtures, att, dfn, avg, set(gws))
    team_games = {t["id"]: 0 for t in teams}
    for fx in fixtures:
        if fx.get("finished"):
            team_games[fx["team_h"]] += 1; team_games[fx["team_a"]] += 1
    proj = {}
    for p in players:
        r = player_rates(p, histories.get(p["id"]), team_games[p["team"]])
        mw = (midweek or {}).get(p["id"], 0)
        r0 = r
        if mw >= 75:   # tired legs / rotation after a full cup or European game
            m = PARAMS.get("midweek_full_mult", 1.0)
            r0 = dict(r, exp_min=r["exp_min"] * m, p60=r["p60"] * m)
        LAST_EXP_MIN[p["id"]] = r0["exp_min"]
        if gws:
            LAST_HAUL[p["id"]] = haul_chance(p["element_type"], r0, lam.get(p["team"], {}).get(gws[0], []),
                                             att[p["team"]])
        if gws:
            rc = player_rates(p, histories.get(p["id"]), team_games[p["team"]], captain_mode=True)
            if mw >= 75:
                m = PARAMS.get("midweek_full_mult", 1.0)
                rc = dict(rc, exp_min=rc["exp_min"] * m, p60=rc["p60"] * m)
            CAPT[p["id"]] = sum(xpts_fixture(p["element_type"], rc, lf, la, att[p["team"]])
                                for lf, la, _, _ in lam.get(p["team"], {}).get(gws[0], []))
        by_gw = {}
        for i, gw in enumerate(gws):
            rr = r0 if i == 0 else r
            if i > 0 and r["avail_next"] < 1:   # injured players: assume gradual return
                rr = dict(r, exp_min=r["exp_min"] / max(r["avail_next"], 0.25) * min(1, r["avail_next"] + 0.25 * i),
                          p60=min(0.95, r["p60"] / max(r["avail_next"], 0.25) * min(1, r["avail_next"] + 0.25 * i)))
            by_gw[gw] = sum(xpts_fixture(p["element_type"], rr, lf, la, att[p["team"]])
                            for lf, la, _, _ in lam.get(p["team"], {}).get(gw, []))
        proj[p["id"]] = by_gw
    return proj, gws, lam


# ---------------------------------------------------------------- optimiser
def best_xi(squad, proj, gw, pos_of):
    """Optimal XI for one GW (>=1/3/2/1, exactly 11). Returns (pts incl. captain, xi, captain)."""
    pts = {pid: proj[pid].get(gw, 0.0) for pid in squad}
    by = {1: [], 2: [], 3: [], 4: []}
    for pid in squad:
        by[pos_of[pid]].append(pid)
    for k in by:
        by[k].sort(key=lambda x: -pts[x])
    xi = by[1][:1] + by[2][:3] + by[3][:2] + by[4][:1]
    rest = by[2][3:] + by[3][2:] + by[4][1:]
    rest.sort(key=lambda x: -pts[x])
    xi += rest[:4]
    bench = by[1][1:] + rest[4:]
    cap = max(xi, key=lambda x: pts[x])
    total = sum(pts[x] for x in xi) + pts[cap] + 0.1 * sum(pts[x] for x in bench)
    return total, xi, cap


def squad_value(squad, proj, gws, pos_of):
    return sum(best_xi(squad, proj, gw, pos_of)[0] for gw in gws)


def legal(squad, team_of):
    counts = {}
    for pid in squad:
        counts[team_of[pid]] = counts.get(team_of[pid], 0) + 1
        if counts[team_of[pid]] > 3:
            return False
    return True


def optimise(squad, bank, players_by_id, proj, gws, n_cands=30):
    pos_of = {pid: p["element_type"] for pid, p in players_by_id.items()}
    team_of = {pid: p["team"] for pid, p in players_by_id.items()}
    cost = {pid: p["now_cost"] for pid, p in players_by_id.items()}
    base = squad_value(squad, proj, gws, pos_of)
    horizon_pts = {pid: sum(proj[pid].get(g, 0) for g in gws) for pid in proj}

    # candidate pool: best players per position by projected points
    pool = {}
    for pos in (1, 2, 3, 4):
        ids = [pid for pid in players_by_id if pos_of[pid] == pos and pid not in squad]
        ids.sort(key=lambda x: -horizon_pts[x])
        pool[pos] = ids[:n_cands]

    singles = []
    sset = set(squad)
    for out in squad:
        for inn in pool[pos_of[out]]:
            if cost[inn] > bank + cost[out]:
                continue
            new = [inn if x == out else x for x in squad]
            if not legal(new, team_of):
                continue
            gain = squad_value(new, proj, gws, pos_of) - base
            singles.append((gain, out, inn))
    singles.sort(reverse=True)

    doubles = []
    top = singles[:120]
    for (g1, o1, i1), (g2, o2, i2) in combinations(top, 2):
        if o1 == o2 or i1 == i2:
            continue
        if cost[i1] + cost[i2] > bank + cost[o1] + cost[o2]:
            continue
        new = [i1 if x == o1 else i2 if x == o2 else x for x in squad]
        if not legal(new, team_of):
            continue
        gain = squad_value(new, proj, gws, pos_of) - base
        doubles.append((gain, (o1, o2), (i1, i2)))
    doubles.sort(reverse=True)
    return base, singles, doubles


# ------------------------------------------------------------ free transfers
def estimate_free_transfers(history, next_gw, anchor=None):
    """Free transfers for next_gw. anchor = {"gw": g, "ft": n} = Tan told us he had n FTs for GW g."""
    if not history:
        return 1
    chips = {c["event"]: c["name"] for c in history.get("chips", [])}
    rows = {r["event"]: r for r in history.get("current", [])}
    if anchor and anchor.get("gw", 999) <= next_gw:
        ft, start = int(anchor["ft"]), int(anchor["gw"])
    else:
        ft, start = 1, (min(rows) + 1 if rows else next_gw)   # GW after the first one played
    for gw in range(start, next_gw):        # ft = free transfers available for `gw`
        row = rows.get(gw)
        if row is None:                     # blank week for us: still gain one
            ft = min(5, ft + 1)
            continue
        if chips.get(gw) in ("wildcard", "freehit"):
            ft = min(5, ft + 1)
            continue
        ft = min(5, max(0, ft - row.get("event_transfers", 0)) + 1)
    return max(1, ft)


# ------------------------------------------------------------------ message
def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def top_moves(res, ft, n=5):
    """All 1- and 2-transfer options ranked by net xPts (after hits)."""
    opts = []
    for g, o, i in res["singles"]:
        opts.append((g - max(0, 1 - ft) * HIT, [(o, i)], g))
    for g, os_, is_ in res["doubles"]:
        opts.append((g - max(0, 2 - ft) * HIT, list(zip(os_, is_)), g))
    opts.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for net, moves, g in opts:
        key = frozenset(moves)
        if key in seen:
            continue
        seen.add(key)
        out.append((net, moves, g))
        if len(out) == n:
            break
    return out


def model_check_lines():
    f_sc = ROOT / "scorecard.json"
    if not f_sc.exists():
        return []
    sc = json.loads(f_sc.read_text())
    cur = sc["current"]
    out = ["", f"📊 <b>Model check</b> (GW{sc['gws'][0]}–{sc['gws'][-1]}, {cur['n']} player-games)",
           f"Avg miss: <b>{cur['mae']:.2f} pts</b> per player · "
           + ("guesses a bit high" if cur["bias"] > 0.15 else "guesses a bit low" if cur["bias"] < -0.15 else "no overall lean")
           + f" ({cur['bias']:+.2f})",
           f"Its top-30 picks scored {cur['top30_avg_actual']:.1f} pts on average"
           + (f" · minutes off by {cur['minutes_mae']:.0f}′" if "minutes_mae" in cur else "")]
    worst = max(cur["by_pos"].items(), key=lambda kv: abs(kv[1]["proj_avg"] - kv[1]["actual_avg"]))
    if abs(worst[1]["proj_avg"] - worst[1]["actual_avg"]) > 0.2:
        out.append(f"Biggest gap: {worst[0]} – predicted {worst[1]['proj_avg']:.1f}, got {worst[1]['actual_avg']:.1f}")
    for r in sc.get("real_sends", [])[-1:]:
        if "team_pred" in r:
            out.append(f"Your GW{r['gw']} team: predicted {r['team_pred']:.0f}, scored {r['team_actual']:.0f}")
        if r.get("fh_picks"):
            rows = [("you", r["fh_you"])] + [(x["by"], x["pts"]) for x in r["fh_picks"]]
            rows.sort(key=lambda t: -t[1])
            out.append(f"🎯 Free Hit GW{r['gw']}: " + " · ".join(
                f"{'<b>' if i == 0 else ''}{who} {pts:.0f}{'</b>' if i == 0 else ''}" for i, (who, pts) in enumerate(rows)))
        if "top_move_gain_actual" in r:
            g = r["top_move_gain_actual"]
            out.append(f"My top transfer GW{r['gw']}: {'✅' if g > 0 else '❌'} {g:+.0f} pts vs keeping")
    f_pr = ROOT / "proposal.json"
    if f_pr.exists():
        pr = json.loads(f_pr.read_text())
        gain = (pr["mae_before"] - pr["mae_after"]) / pr["mae_before"]
        out.append(f"💡 <b>Suggested tweak</b> ({gain:.0%} smaller misses):")
        out += [f"   • {esc(c)}" for c in pr["changes"]]
        out.append("Not applied. To approve: GitHub → Actions → FPL transfer plan → Run workflow → tick “apply_proposal”.")
    return out


def per_gw_gain(squad, moves, proj, gws, pos_of):
    """XI gain per GW (any legal formation, bench counted at 10%) from making the moves now."""
    new = list(squad)
    for o, i in moves:
        new = [i if x == o else x for x in new]
    return [best_xi(new, proj, g, pos_of)[0] - best_xi(squad, proj, g, pos_of)[0] for g in gws]


def fixture_strip(pid, ctx, n=3):
    P, T, lam, proj = ctx["players"], ctx["teams"], ctx.get("lam") or {}, ctx["proj"]
    out = []
    for g in ctx["gws"][:n]:
        opp = [f"{T[o]['short_name']}({'H' if h else 'A'})" for _, _, o, h in lam.get(P[pid]["team"], {}).get(g, [])]
        out.append(f"{'+'.join(opp) or 'blank'} {proj[pid].get(g, 0):.1f}")
    return " · ".join(out)


def timing_lines(ctx, moves):
    """Fixture strip for each player bought + when the move actually pays off in your XI."""
    P, gws = ctx["players"], ctx["gws"]
    sq = ctx["orig_squad"]
    pos_of = {x: P[x]["element_type"] for x in set(sq) | {i for _, i in moves}}
    gains = per_gw_gain(sq, moves, ctx["proj"], gws[:3], pos_of)
    out = [f"      📅 {esc(P[i]['web_name'])}: {fixture_strip(i, ctx)}" for _, i in moves]
    out.append("      XI gain: " + " · ".join(f"GW{g} {v:+.1f}" for g, v in zip(gws, gains)))
    if len(gains) > 1 and gains[0] < WAIT_GAIN and max(gains[1:]) > gains[0] + 1:
        out.append(f"      ⏳ Little gain in GW{gws[0]} – make it next week instead and roll the transfer")
    return out


def captain_call_lines(xi_sorted, proj, gw, name):
    """When the top captain options are close, show them side by side with their haul chance."""
    cs = lambda x: CAPT.get(x, proj[x].get(gw, 0))
    top = xi_sorted[:3]
    if len(top) < 2:
        return []
    best = cs(top[0])
    close = [x for x in top if best - cs(x) <= CLOSE_CAPTAIN]
    if len(close) < 2:
        return []
    out = [f"⚖️ <b>Close captain call</b> (within {CLOSE_CAPTAIN:.0f} pt):"]
    for x in close:
        out.append(f"   • {name(x)} captain score {cs(x):.1f} · xPts {proj[x].get(gw, 0):.1f} · "
                   f"{LAST_HAUL.get(x, 0):.0%} chance of 10+ as captain")
    out.append("   Your call – go with the fixture you trust more.")
    return out


def free_hit_lines(ctx, name, tag):
    fh = ctx.get("free_hit")
    if not fh:
        return []
    P, proj, gw = ctx["players"], ctx["proj"], ctx["next_gw"]
    squad, xi, cap = fh
    total = sum(proj[x].get(gw, 0) for x in xi) + proj[cap].get(gw, 0)
    own = ctx.get("own_best", 0)
    out = ["", f"🎯 <b>Free Hit squad GW{gw}</b>: {total:.1f} xPts vs your team {own:.1f} "
               f"(<b>{total - own:+.1f}</b>)"]
    for pos in (1, 2, 3, 4):
        grp = sorted([x for x in xi if P[x]["element_type"] == pos], key=lambda x: -proj[x].get(gw, 0))
        out.append(f"{POS[pos]}: " + ", ".join(f"{name(x)}{' (C)' if x == cap else ''} {proj[x].get(gw, 0):.1f}"
                                            for x in grp))
    out.append("🪑 Bench: " + ", ".join(name(x) for x in squad if x not in xi))
    out.append("Worth playing only if the gain beats what this chip could earn in a later week.")
    return out


def build_message(ctx) -> str:
    P = ctx["players"]
    T = ctx["teams"]
    name = lambda pid: esc(P[pid]["web_name"])
    price = lambda pid: f"£{P[pid]['now_cost'] / 10:.1f}m"
    own = lambda pid: f"{float(P[pid].get('selected_by_percent') or 0):.0f}%"
    tag = lambda pid: f"{name(pid)} ({T[P[pid]['team']]['short_name']}, {price(pid)}, {own(pid)} owned)"
    gw = ctx["next_gw"]
    ft = ctx["ft"]
    lines = [f"⚽ <b>FPL GW{gw} TRANSFER PLAN</b>",
             f"🗓 Deadline: <b>{ctx['deadline_local']}</b> (SGT)",
             f"💰 Bank £{ctx['bank'] / 10:.1f}m · 🔄 Free transfers: <b>{ft}</b>{' (estimated)' if ctx['ft_est'] else ''}",
             ""]

    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    for H in HORIZONS:
        res = ctx["results"][H]
        lines.append(f"<b>📈 TOP 5 · next {H} GWs</b>  (your squad: {res['base']:.1f} xPts)")
        ranked = top_moves(res, ft, 5)
        if not ranked or ranked[0][0] < 0.8:
            lines.append("🛑 Best: <b>ROLL the transfer</b> – nothing gains enough.")
        for k, (net, moves, gross) in enumerate(ranked):
            n = len(moves)
            hit = max(0, n - ft) * HIT
            head = f"{medals[k]} <b>+{net:.1f}</b> net" + (f" (+{gross:.1f} − {hit} hit)" if hit else "")
            if n == 1:
                o, i = moves[0]
                lines.append(f"{head}: {name(o)} ➜ {tag(i)}")
            else:
                lines.append(f"{head}, 2 moves:")
                for o, i in moves:
                    lines.append(f"      {name(o)} ➜ {tag(i)}")
            if k < TIMING_ROWS and ctx.get("gws"):
                lines += timing_lines(ctx, moves)
        if H == 3 and ranked and ft < 5:
            free_best = [r for r in top_moves(res, ft, 25) if len(r[1]) <= ft]
            if free_best and free_best[0][0] < ROLL_VALUE * len(free_best[0][1]):
                lines.append(f"🧺 <b>Consider rolling</b>: best free move gains +{free_best[0][0]:.1f} over 3 GWs – "
                             f"a saved transfer is worth ~{ROLL_VALUE:.0f} pts (you'd have {min(5, ft + 1)} next week)")
        if H == 3:
            diff = [r for r in top_moves(res, ft, 60)
                    if all(float(P[i].get("selected_by_percent") or 0) < DIFF_OWN for _, i in r[1])]
            if diff:
                net, moves, _ = diff[0]
                lines.append(f"🎯 <b>Best differential</b> (&lt;{DIFF_OWN:.0f}% owned): <b>+{net:.1f}</b> – "
                             + "; ".join(f"{name(o)} ➜ {tag(i)}" for o, i in moves))
        lines.append("")

    # what actually helps THIS gameweek (your bench and any formation already counted)
    if 1 in ctx["results"]:
        res = ctx["results"][1]
        lines.append(f"<b>🗓 THIS WEEK ONLY · GW{gw}</b>  (best XI from your 15, any legal formation: {res['base']:.1f})")
        ranked = [r for r in top_moves(res, ft, 3) if r[0] >= WAIT_GAIN]
        if not ranked:
            lines.append("🛑 Nothing beats your current XI by much this week – your bench covers it. Roll.")
        for k, (net, moves, gross) in enumerate(ranked):
            lines.append(f"{medals[k]} <b>+{net:.1f}</b> this GW: " + "; ".join(f"{name(o)} ➜ {tag(i)}" for o, i in moves))
            lines.append(f"      📅 " + " | ".join(f"{name(i)}: {fixture_strip(i, ctx)}" for _, i in moves))
        lines.append("")

    # captain + XI for next GW using the 3-GW recommended squad
    sq = ctx["final_squad"]
    proj = ctx["proj"]
    _, xi, cap = best_xi(sq, proj, gw, {p: P[p]["element_type"] for p in sq})
    xi_sorted = sorted(xi, key=lambda x: -proj[x].get(gw, 0))
    cap_rank = sorted(xi, key=lambda x: -CAPT.get(x, proj[x].get(gw, 0)))
    cap, vice = cap_rank[0], cap_rank[1]
    cs = lambda x: CAPT.get(x, proj[x].get(gw, 0))
    lines.append(f"👑 <b>Captain GW{gw}:</b> {name(cap)} (captain score {cs(cap):.1f} · xPts {proj[cap].get(gw, 0):.1f})")
    lines.append(f"🥈 <b>Vice:</b> {name(vice)} ({cs(vice):.1f} · {proj[vice].get(gw, 0):.1f})")
    lines.append("<i>Captain score = xG/xA (luck stripped out) + recent minutes + penalties</i>")
    lines += captain_call_lines(cap_rank, proj, gw, name)
    # premium players the model ranks outside your best XI
    ranked = sorted(sq, key=lambda x: -proj[x].get(gw, 0))
    for x in sq:
        if P[x]["now_cost"] >= PREMIUM_COST and x not in xi:
            lines.append(f"💸 <b>{name(x)}</b> ({price(x)}) is only your #{ranked.index(x) + 1} player this GW "
                         f"({proj[x].get(gw, 0):.1f} xPts) – bench him or sell")
    lines.append("")
    moved = [x for x in sq if x not in ctx["orig_squad"]]
    lines.append(f"🧩 <b>Best XI GW{gw}</b> " + ("(after the 3-GW move)" if moved else "(your current 15 – no move needed this week)"))
    for pos in (1, 2, 3, 4):
        grp = [x for x in xi_sorted if P[x]["element_type"] == pos]
        grp.sort(key=lambda x: -proj[x].get(gw, 0))
        lines.append(f"{POS[pos]}: " + ", ".join(f"{name(x)} {proj[x].get(gw, 0):.1f}" for x in grp))
    bench = [x for x in sq if x not in xi]
    gk_b = [x for x in bench if P[x]["element_type"] == 1]
    out_b = sorted([x for x in bench if P[x]["element_type"] != 1], key=lambda x: -proj[x].get(gw, 0))
    lines.append("🪑 Bench: " + ", ".join(f"{name(x)}" for x in gk_b + out_b))

    lines += free_hit_lines(ctx, name, tag)
    lines += [""] + ctx.get("bot_lines", [])

    # team news for your squad + every player the plan suggests buying
    rec_in = []
    for H in HORIZONS:
        for _, moves, _ in top_moves(ctx["results"][H], ft, 5):
            rec_in += [i for _, i in moves]
    watch = list(dict.fromkeys(list(ctx["orig_squad"]) + sq + rec_in))
    news = [x for x in watch if P[x].get("news") or P[x].get("chance_of_playing_next_round") not in (None, 100)]
    if news:
        lines.append("")
        lines.append("🚑 <b>Team news</b> (FPL)")
        for x in news:
            ch = P[x].get("chance_of_playing_next_round")
            who = "your" if x in ctx["orig_squad"] else "target"
            lines.append(f"• {name(x)} ({who}): {esc(P[x].get('news') or '')}"
                         + (f" – {ch}% to play" if ch is not None and "%" not in (P[x].get("news") or "") else ""))
    mw = ctx.get("midweek") or {}
    tired = [x for x in watch if mw.get(x, 0) >= 60]
    if tired:
        lines.append("🔁 <b>Played midweek:</b> " + ", ".join(f"{name(x)} {mw[x]}′" for x in tired)
                     + " (rotation risk built in)")
    if ctx.get("mw_note"):
        lines.append(f"<i>{esc(ctx['mw_note'])}</i>")
    lines += model_check_lines()
    lines += ["", "<i>xPts = DuckTrader model using FPL API xG/xA, minutes and fixtures. "
              "Prices use current cost; your real sell price may be a little lower.</i>"]
    return "\n".join(lines)


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if os.environ.get("DRY_RUN") == "1" or not token or not chat:
        print(text)
        return
    # Telegram caps a message at 4096 chars: split on blank lines (whole sections stay together)
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        piece = block if not cur else cur + "\n\n" + block
        if len(piece) > 3800 and cur:
            chunks.append(cur)
            cur = block
        else:
            cur = piece
    if cur:
        chunks.append(cur)
    for part in chunks:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": part, "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=30)
        if not r.ok:
            print(r.text, file=sys.stderr)
            r.raise_for_status()
    print(f"Telegram DM sent ({len(chunks)} part{'s' if len(chunks) > 1 else ''}).")


# --------------------------------------------------------------------- main
def main():
    team_id = int(os.environ.get("FPL_TEAM_ID", "733983"))
    force = os.environ.get("FORCE") == "1"
    api = Fpl(os.environ.get("FPL_DATA_DIR"))

    boot = api.get("bootstrap-static/")
    events = boot["events"]
    nxt = next((e for e in events if e.get("is_next")), None)
    if not nxt:
        print("Season over – no next gameweek.")
        return
    next_gw = nxt["id"]
    deadline = datetime.fromisoformat(nxt["deadline_time"].replace("Z", "+00:00"))
    now = datetime.fromisoformat(os.environ["NOW"]) if os.environ.get("NOW") else datetime.now(timezone.utc)
    hours = (deadline - now).total_seconds() / 3600

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    if not force:
        if state.get("last_sent_gw") == next_gw:
            print(f"GW{next_gw} already sent.")
            return
        if not (SEND_WINDOW_H[0] <= hours <= SEND_WINDOW_H[1]):
            print(f"GW{next_gw} deadline in {hours:.1f}h – not in send window.")
            return

    fixtures = api.get("fixtures/")
    players = boot["elements"]
    P = {p["id"]: p for p in players}
    T = {t["id"]: t for t in boot["teams"]}

    entry = api.get(f"entry/{team_id}/")
    hist = api.get(f"entry/{team_id}/history/")
    cur_gw = next((e["id"] for e in events if e.get("is_current")), next_gw - 1)
    picks = api.get(f"entry/{team_id}/event/{cur_gw}/picks/")
    if picks and picks.get("active_chip") == "freehit":   # squad reverts after a free hit
        picks = api.get(f"entry/{team_id}/event/{cur_gw - 1}/picks/") or picks
    squad = [pk["element"] for pk in picks["picks"]]
    bank = (picks.get("entry_history") or {}).get("bank", entry.get("last_deadline_bank", 0))

    ft_override = os.environ.get("FREE_TRANSFERS")
    anchor_file = ROOT / "ft_anchor.json"
    anchor = json.loads(anchor_file.read_text()) if anchor_file.exists() else None
    if ft_override:
        ft = int(ft_override)
        if not api.data_dir:   # remember it: later weeks count forward from here
            anchor_file.write_text(json.dumps({"gw": next_gw, "ft": ft}))
    else:
        ft = estimate_free_transfers(hist, next_gw, anchor)

    # recent-form histories: squad + strongest candidates by season xGI / points
    rough = sorted(players, key=lambda p: -(f(p.get("expected_goal_involvements")) + 0.15 * f(p.get("total_points"))))
    want = set(squad) | {p["id"] for p in rough[:160]}
    for pos in (1, 2):
        want |= {p["id"] for p in sorted((p for p in players if p["element_type"] == pos),
                                          key=lambda p: -f(p.get("total_points")))[:30]}
    histories = {}
    for pid in want:
        s = api.get(f"element-summary/{pid}/")
        if s:
            histories[pid] = s.get("history", [])
        if not api.data_dir:
            time.sleep(0.15)

    last_gw = max(e["id"] for e in events)
    season = deadline.year if deadline.month >= 7 else deadline.year - 1
    if api.data_dir:
        midweek, mw_note = {}, "midweek: not checked in test mode"
    else:
        from midweek import midweek_minutes
        midweek, mw_note = midweek_minutes(boot, deadline, season)
    print(mw_note)
    proj, gws, lam = project(players, boot["teams"], fixtures, histories, next_gw, last_gw, midweek)
    if INJURY_SEEN:
        print("Injury absences ignored for minutes: " + ", ".join(
            f"{P[i]['web_name']} ({n})" for i, n in sorted(INJURY_SEEN.items(), key=lambda x: -x[1])[:40]))
    if SUSPENDED_SEEN:
        print("Red-card ban games ignored for minutes: " + ", ".join(
            f"{P[i]['web_name']} ({n})" for i, n in sorted(SUSPENDED_SEEN.items(), key=lambda x: -x[1])))

    results = {}
    for H in HORIZONS:
        g = gws[:H]
        base, singles, doubles = optimise(squad, bank, P, proj, g)
        results[H] = {"base": base, "singles": singles, "doubles": doubles}
    base, singles, doubles = optimise(squad, bank, P, proj, gws[:1])
    results[1] = {"base": base, "singles": singles, "doubles": doubles}

    # squad after the recommended 3-GW move (for captain / XI)
    final_squad = list(squad)
    r3 = results[3]
    best = top_moves(r3, ft, 1)
    if best:
        net, moves, _ = best[0]
        pos_of = {x: P[x]["element_type"] for x in set(squad) | {i for _, i in moves}}
        bar = 0.8 if ft >= 5 else max(0.8, ROLL_VALUE * min(len(moves), ft))
        if net >= bar and per_gw_gain(squad, moves, proj, gws[:1], pos_of)[0] >= WAIT_GAIN:
            for o, i in moves:
                final_squad = [i if x == o else x for x in final_squad]

    # the bot's own team (bot vs Tan): score finished GWs, then plan this one
    import botteam
    bt = botteam.load() or botteam.init(squad, bank, ft, next_gw)
    newly = botteam.score_finished(bt, api, events, hist, P)
    if newly:
        print("bot team scored:", newly)
    botteam.plan(bt, next_gw, P, proj, gws, optimise, top_moves, per_gw_gain, best_xi, CAPT)
    bot_lines = botteam.lines(bt, next_gw, P, T, proj, CAPT)
    if not api.data_dir:
        botteam.save(bt)

    # Free Hit: only while the chip for this half of the season is unused
    half_start, half_end = (1, 19) if next_gw <= 19 else (20, 38)
    used = any(c.get("name") == "freehit" and half_start <= c.get("event", 0) <= half_end
               for c in (hist or {}).get("chips", []))
    free_hit, own_best = None, 0.0
    if not used:
        sell_value = (picks.get("entry_history") or {}).get("value", entry.get("last_deadline_value", 1000))
        free_hit = free_hit_squad(players, proj, next_gw, sell_value + bank)
        own_best = best_xi(squad, proj, next_gw, {p: P[p]["element_type"] for p in squad})[0]
        own_best -= 0.1 * sum(proj[x].get(next_gw, 0) for x in squad
                              if x not in best_xi(squad, proj, next_gw, {p: P[p]["element_type"] for p in squad})[1])

    sgt = deadline.astimezone(timezone.utc).timestamp() + 8 * 3600
    deadline_local = datetime.fromtimestamp(sgt, tz=timezone.utc).strftime("%a %d %b, %H:%M")
    msg = build_message({
        "players": P, "teams": T, "next_gw": next_gw, "orig_squad": squad, "ft": ft, "ft_est": not ft_override,
        "bank": bank, "results": results, "final_squad": final_squad, "proj": proj,
        "deadline_local": deadline_local, "midweek": midweek, "mw_note": mw_note,
        "free_hit": free_hit, "own_best": own_best, "lam": lam, "gws": gws, "bot_lines": bot_lines,
    })
    print(f"GW{next_gw} plan built (deadline {deadline_local} SGT, {hours:.1f}h away).")
    send_telegram(msg)

    # keep a copy of the data and the projections in the repo
    if not api.data_dir:
        day = now.strftime("%Y-%m-%d")
        folder = ROOT / "data" / f"GW{next_gw:02d}_{day}"
        api.save(folder, ("bootstrap-static", "fixtures", "entry_"))
        (folder / "projections.json").write_text(json.dumps(
            {str(pid): {str(g): round(v, 2) for g, v in by.items()} for pid, by in proj.items()},
            separators=(",", ":")))
        (folder / "message.txt").write_text(msg)
        (folder / "recs.json").write_text(json.dumps({
            "squad": squad, "free_transfers": ft, "params": PARAMS,
            "free_hit": ({"squad": free_hit[0], "xi": free_hit[1], "captain": free_hit[2], "by": "bot"}
                         if free_hit else None),
            **{f"top_moves_{H}gw": [{"net": round(net, 2), "moves": moves}
                                     for net, moves, _ in top_moves(results[H], ft, 5)] for H in HORIZONS}}))
    if not force:   # manual test runs don't stop the scheduled send
        state.update({"last_sent_gw": next_gw, "last_sent_at": now.isoformat()})
        STATE_FILE.write_text(json.dumps(state, indent=2))


if __name__ == "__main__":
    main()
