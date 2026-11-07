"""Generate FPL-API-shaped sample data (10 GWs played) for offline testing."""
import json
import random
import sys
from pathlib import Path

random.seed(7)
out = Path(sys.argv[1] if len(sys.argv) > 1 else "sample")
out.mkdir(parents=True, exist_ok=True)

names = ["ARS", "AVL", "BOU", "BRE", "BHA", "BUR", "CHE", "CRY", "EVE", "FUL",
         "LEE", "LIV", "MCI", "MUN", "NEW", "NFO", "SUN", "TOT", "WHU", "WOL"]
strength = {n: random.uniform(0.6, 1.6) for n in names}
strength.update({"ARS": 1.7, "MCI": 1.65, "LIV": 1.6, "CHE": 1.4, "BUR": 0.6, "SUN": 0.7, "WOL": 0.65})
teams = [{"id": i + 1, "name": n, "short_name": n} for i, n in enumerate(names)]
tid = {n: i + 1 for i, n in enumerate(names)}

# fixtures: simple round robin, 38 GWs, first 10 finished
ids = list(range(1, 21))
rounds = []
arr = ids[:]
for r in range(19):
    pairs = [(arr[i], arr[19 - i]) for i in range(10)]
    rounds.append(pairs)
    arr = [arr[0]] + [arr[-1]] + arr[1:-1]
rounds += [[(a, h) for h, a in rd] for rd in rounds]
fixtures, fid = [], 1
S = {t["id"]: strength[t["short_name"]] for t in teams}
for gw, rd in enumerate(rounds, 1):
    for h, a in rd:
        fin = gw <= 10
        lh, la = 1.4 * S[h] / S[a] ** 0.6, 1.1 * S[a] / S[h] ** 0.6
        pois = lambda l: sum(1 for _ in range(10) if random.random() < l / 10)
        fixtures.append({"id": fid, "event": gw, "team_h": h, "team_a": a, "finished": fin,
                         "team_h_score": pois(lh) if fin else None,
                         "team_a_score": pois(la) if fin else None,
                         "team_h_difficulty": 3, "team_a_difficulty": 3,
                         "kickoff_time": f"2026-{8 + gw // 5:02d}-01T14:00:00Z"})
        fid += 1
# make GW13 a double for ARS/MUN by moving one GW15 fixture; blank in GW15
for fx in fixtures:
    if fx["event"] == 15 and tid["ARS"] in (fx["team_h"], fx["team_a"]):
        fx["event"] = 13
        break

players, pid = [], 1
for t in teams:
    s = strength[t["short_name"]]
    for pos, n in ((1, 2), (2, 8), (3, 9), (4, 4)):
        for k in range(n):
            starter = k < {1: 1, 2: 4, 3: 4, 4: 2}[pos]
            mins = random.randint(780, 900) if starter else random.randint(0, 400)
            starts = round(mins / 88)
            q = random.uniform(0.6, 1.5) * s
            xg90 = {1: 0, 2: 0.04, 3: 0.18, 4: 0.40}[pos] * q
            xa90 = {1: 0.01, 2: 0.07, 3: 0.17, 4: 0.12}[pos] * q
            xg = xg90 * mins / 90
            price = {1: 45, 2: 45, 3: 55, 4: 60}[pos] + int(q * {1: 6, 2: 10, 3: 30, 4: 35}[pos] / 1.6) * 5 // 5
            status, chance = "a", None
            if random.random() < 0.06:
                status, chance = "d", random.choice([0, 25, 50, 75])
            players.append({
                "id": pid, "web_name": t["short_name"] + "GDMF"[pos - 1] + str(k),
                "team": t["id"], "element_type": pos, "now_cost": price,
                "status": status, "chance_of_playing_next_round": chance,
                "minutes": mins, "starts": starts,
                "expected_goals": f"{xg:.2f}", "expected_assists": f"{xa90 * mins / 90:.2f}",
                "expected_goal_involvements": f"{(xg90 + xa90) * mins / 90:.2f}",
                "expected_goals_conceded": f"{1.3 / s * mins / 90:.2f}",
                "total_points": int(mins / 90 * (2 + 4 * (xg90 + xa90) * q)),
                "bonus": int(mins / 90 * 0.3 * q), "saves": int(mins / 90 * 3) if pos == 1 else 0,
                "defensive_contribution": int(mins / 90 * {1: 2, 2: 9, 3: 7, 4: 3}[pos]),
                "yellow_cards": random.randint(0, 3), "selected_by_percent": "5.0",
            })
            hist = []
            for gw in range(1, 11):
                m = (90 if starter else random.choice([0, 0, 15, 30])) * (0 if chance == 0 and gw > 8 else 1)
                gs = sum(1 for _ in range(3) if random.random() < xg90 * m / 90 / 3)
                ast = sum(1 for _ in range(3) if random.random() < xa90 * m / 90 / 3)
                pts = (0 if m == 0 else (2 if m >= 60 else 1)) + gs * {1: 6, 2: 6, 3: 5, 4: 4}[pos] + ast * 3 \
                    + (random.random() < 0.3 * s / 1.6) * (m >= 60) * {1: 4, 2: 4, 3: 1, 4: 0}[pos]
                hist.append({"round": gw, "minutes": m, "starts": int(m >= 60), "value": price,
                             "goals_scored": gs, "assists": ast, "total_points": pts,
                             "bonus": int(random.random() < 0.1 * q) * 2, "saves": 3 * (pos == 1) * (m > 0),
                             "yellow_cards": 0, "defensive_contribution": {1: 2, 2: 9, 3: 7, 4: 3}[pos] * (m > 0),
                             "expected_goals_conceded": f"{1.3 / s * m / 90:.2f}",
                             "expected_goals": f"{xg90 * m / 90:.2f}",
                             "expected_assists": f"{xa90 * m / 90:.2f}"})
            (out / f"element-summary_{pid}.json").write_text(json.dumps({"history": hist}))
            pid += 1

events = [{"id": g, "deadline_time": f"2026-11-{min(28, g):02d}T10:00:00Z" if g != 11 else "2026-11-21T10:00:00Z",
           "is_current": g == 10, "is_next": g == 11, "finished": g <= 10} for g in range(1, 39)]
(out / "bootstrap-static.json").write_text(json.dumps({"events": events, "teams": teams, "elements": players}))
(out / "fixtures.json").write_text(json.dumps(fixtures))

# a plausible squad: cheap-ish mix, under budget
def pick(pos, n, rank_from):
    c = [p for p in players if p["element_type"] == pos and p["minutes"] > 500]
    c.sort(key=lambda p: -p["total_points"])
    return [p["id"] for p in c[rank_from:rank_from + n * 3:3]][:n]
squad = pick(1, 2, 4) + pick(2, 5, 6) + pick(3, 5, 3) + pick(4, 3, 2)
team_count = {}
for s_ in squad:
    team_count[players[s_ - 1]["team"]] = team_count.get(players[s_ - 1]["team"], 0) + 1
assert max(team_count.values()) <= 3, team_count
(out / "entry_733983.json").write_text(json.dumps({"name": "Duck FC", "last_deadline_bank": 15}))
(out / "entry_733983_history.json").write_text(json.dumps({
    "current": [{"event": g, "event_transfers": 1 if g in (3, 6, 9) else 0} for g in range(1, 11)],
    "chips": []}))
(out / "entry_733983_event_10_picks.json").write_text(json.dumps({
    "active_chip": None, "entry_history": {"bank": 15},
    "picks": [{"element": s_, "position": i + 1} for i, s_ in enumerate(squad)]}))
print("squad cost", sum(players[s_ - 1]["now_cost"] for s_ in squad) / 10)
