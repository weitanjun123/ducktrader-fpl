#!/usr/bin/env python3
"""Compare projected vs actual FPL points, and propose better model settings.

Runs after each gameweek finishes. Never changes the model by itself:
better settings are written to proposal.json and only applied when Tan
approves (workflow input "apply_proposal" -> `python learn.py --apply`).

Outputs:
  scorecard.json             latest model check (shown in the weekly DM)
  proposal.json              suggested settings, if they beat the current ones
  data/backtest.csv          one row per finished GW: error measures
  data/history/GWxx.json.gz  every player's GW-by-GW stats (saved, reused)
"""
from __future__ import annotations

import csv
import gzip
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

import fpl_bot as fb

ROOT = fb.ROOT
SCORECARD = ROOT / "scorecard.json"
PROPOSAL = ROOT / "proposal.json"
LEARN_STATE = ROOT / "learn_state.json"
BACKTEST_CSV = ROOT / "data" / "backtest.csv"
HIST_DIR = ROOT / "data" / "history"
WINDOW = 8          # learn from the last N finished gameweeks
MIN_GWS = 4         # need at least this many to propose anything
MIN_GAIN = 0.02     # proposal must cut the average error by 2%+
SUM_KEYS = ["minutes", "starts", "goals_scored", "assists", "bonus", "saves", "yellow_cards",
            "expected_goals", "expected_assists", "expected_goals_conceded",
            "expected_goal_involvements", "defensive_contribution", "total_points"]
GRID = {
    "actual_w_player": [0.2, 0.35, 0.5, 0.65, 0.8],
    "actual_w_team": [0.35, 0.5, 0.65, 0.8],
    "team_shrink_games": [1, 2, 3, 5, 8],
    "recent_w": [0.25, 0.35, 0.45, 0.55, 0.7],
    "home_adv": [1.04, 1.08, 1.12, 1.16, 1.2],
}
NAMES = {
    "actual_w_player": "weight on real goals/assists vs xG",
    "actual_w_team": "weight on real team goals vs xG",
    "team_shrink_games": "pull of team ratings toward average (games)",
    "recent_w": "weight on last 6 GWs vs season",
    "home_adv": "home advantage",
}


# ------------------------------------------------------------------- data
def load_histories(api, boot, latest_gw):
    """Every player's element-summary history; cached per finished GW."""
    HIST_DIR.mkdir(parents=True, exist_ok=True)
    cache = HIST_DIR / f"GW{latest_gw:02d}.json.gz"
    if cache.exists():
        return {int(k): v for k, v in json.loads(gzip.decompress(cache.read_bytes())).items()}
    hist = {}
    for p in boot["elements"]:
        s = api.get(f"element-summary/{p['id']}/")
        hist[p["id"]] = (s or {}).get("history", [])
        if not api.data_dir:
            time.sleep(0.12)
    if not api.data_dir:
        cache.write_bytes(gzip.compress(json.dumps(hist, separators=(",", ":")).encode()))
    return hist


def snapshot(boot, fixtures, hist, gw):
    """Rebuild the world as it was before gameweek `gw` (no future data)."""
    players, hist_before = [], {}
    for p in boot["elements"]:
        rows = [r for r in hist.get(p["id"], []) if r["round"] < gw]
        q = {"id": p["id"], "web_name": p["web_name"], "team": p["team"],
             "element_type": p["element_type"], "status": "a",
             "chance_of_playing_next_round": None,
             "now_cost": rows[-1]["value"] if rows and "value" in rows[-1] else p["now_cost"]}
        for k in SUM_KEYS:
            q[k] = sum(fb.f(r.get(k)) for r in rows)
        players.append(q)
        hist_before[p["id"]] = rows
    fx = []
    for f in fixtures:
        g = dict(f)
        if not g.get("event") or g["event"] >= gw:
            g["finished"] = False
        fx.append(g)
    return players, fx, hist_before


def actual_points(hist, gw):
    out = {}
    for pid, rows in hist.items():
        r = [x for x in rows if x["round"] == gw]
        if r:
            out[pid] = (sum(x.get("total_points", 0) for x in r), sum(x.get("minutes", 0) for x in r))
    return out


# ---------------------------------------------------------------- scoring
def evaluate(params, cases, teams):
    """Error measures for a set of params over prepared backtest cases."""
    old = dict(fb.PARAMS)
    fb.PARAMS.clear(); fb.PARAMS.update(params)
    try:
        err = n = bias = 0.0
        by_pos = {k: [0.0, 0.0, 0.0, 0] for k in (1, 2, 3, 4)}   # abs err, proj, actual, n
        top_hits, top_n = 0.0, 0
        min_err = min_n = 0.0
        min_pred_sum = min_act_sum = 0.0
        for gw, players, fx, hb, act in cases:
            proj, _, _ = fb.project(players, teams, fx, hb, gw, gw)
            pos = {p["id"]: p["element_type"] for p in players}
            rows = []
            for pid, by in proj.items():
                pr = by.get(gw, 0.0)
                a, mins = act.get(pid, (0, 0))
                if mins == 0 and pr < 1.0:
                    continue                     # not involved and not expected to be
                min_err += abs(fb.LAST_EXP_MIN.get(pid, 0) - mins); min_n += 1
                min_pred_sum += fb.LAST_EXP_MIN.get(pid, 0); min_act_sum += mins
                rows.append((pr, a))
                e = abs(pr - a)
                err += e; bias += pr - a; n += 1
                bp = by_pos[pos[pid]]
                bp[0] += e; bp[1] += pr; bp[2] += a; bp[3] += 1
            rows.sort(key=lambda x: -x[0])
            top = rows[:30]                      # do the model's top picks actually score?
            top_hits += sum(a for _, a in top); top_n += len(top)
        return {
            "mae": err / max(n, 1), "bias": bias / max(n, 1), "n": int(n),
            "minutes_mae": min_err / max(min_n, 1),
            "minutes_pred_avg": min_pred_sum / max(min_n, 1), "minutes_act_avg": min_act_sum / max(min_n, 1),
            "top30_avg_actual": top_hits / max(top_n, 1),
            "by_pos": {fb.POS[k]: {"mae": v[0] / max(v[3], 1), "proj_avg": v[1] / max(v[3], 1),
                                   "actual_avg": v[2] / max(v[3], 1), "n": v[3]} for k, v in by_pos.items()},
        }
    finally:
        fb.PARAMS.clear(); fb.PARAMS.update(old)


def search(current, cases, teams):
    """Coordinate search over GRID, starting from the current settings."""
    best = dict(current)
    best_mae = evaluate(best, cases, teams)["mae"]
    for _ in range(2):
        improved = False
        for key, values in GRID.items():
            for v in values:
                if v == best[key]:
                    continue
                trial = dict(best, **{key: v})
                m = evaluate(trial, cases, teams)["mae"]
                if m < best_mae - 1e-4:
                    best, best_mae, improved = trial, m, True
        if not improved:
            break
    # position corrections: only if a position is clearly over/under-predicted
    res = evaluate(best, cases, teams)
    pm = dict(best["pos_mult"])
    for k, name in fb.POS.items():
        bp = res["by_pos"][name]
        if bp["n"] >= 100 and bp["proj_avg"] > 0:
            ratio = bp["actual_avg"] / bp["proj_avg"]
            if abs(ratio - 1) > 0.05:
                pm[str(k)] = round(max(0.85, min(1.15, pm.get(str(k), 1.0) * ratio)), 3)
    if pm != best["pos_mult"]:
        trial = dict(best, pos_mult=pm)
        if evaluate(trial, cases, teams)["mae"] < best_mae:
            best = trial
    return best


def calibrate_levels(params, cases, teams):
    """Auto-correct systematic over/under-prediction (Tan, Dec 2026).

    1) minutes: scale expected minutes so the average predicted minutes match reality;
    2) points per position: scale so each position's average prediction matches its average score.
    Applied when a gap is over 5%, capped at ±15% from neutral. Rankings within a position barely
    move; the predicted totals get honest."""
    p = json.loads(json.dumps(params))
    notes = []
    r = evaluate(p, cases, teams)
    if r["minutes_pred_avg"] > 0:
        ratio = r["minutes_act_avg"] / r["minutes_pred_avg"]
        if abs(ratio - 1) > 0.05:
            old = p.get("minutes_mult", 1.0)
            p["minutes_mult"] = round(max(0.85, min(1.15, old * ratio)), 3)
            notes.append(f"minutes ×{old} → ×{p['minutes_mult']}")
            r = evaluate(p, cases, teams)
    for _ in range(2):   # a second pass absorbs interaction with the minutes change
        pm = dict(p["pos_mult"])
        for k, name in fb.POS.items():
            bp = r["by_pos"][name]
            if bp["n"] >= 100 and bp["proj_avg"] > 0:
                ratio = bp["actual_avg"] / bp["proj_avg"]
                if abs(ratio - 1) > 0.05:
                    pm[str(k)] = round(max(0.85, min(1.15, pm.get(str(k), 1.0) * ratio)), 3)
        if pm == p["pos_mult"]:
            break
        for k in pm:
            if pm[k] != p["pos_mult"].get(k, 1.0):
                notes.append(f"{fb.POS[int(k)]} points ×{p['pos_mult'].get(k, 1.0)} → ×{pm[k]}")
        p["pos_mult"] = pm
        r = evaluate(p, cases, teams)
    return p, notes, r


# ---------------------------------------------------- real sends (live check)
def check_real_sends(api, hist, finished):
    """Projections the bot actually sent vs what happened, incl. Tan's team."""
    out = []
    team_id = int(os.environ.get("FPL_TEAM_ID", "733983"))
    for folder in sorted((ROOT / "data").glob("GW*_*")):
        gw = int(folder.name[2:4])
        pf = folder / "projections.json"
        if gw not in finished or not pf.exists():
            continue
        proj = json.loads(pf.read_text())
        act = actual_points(hist, gw)
        errs = [abs(by.get(str(gw), 0) - act.get(int(pid), (0, 0))[0])
                for pid, by in proj.items() if act.get(int(pid), (0, 0))[1] > 0 or by.get(str(gw), 0) >= 1]
        item = {"gw": gw, "mae": round(sum(errs) / max(len(errs), 1), 2)}
        picks = api.get(f"entry/{team_id}/event/{gw}/picks/")
        if picks:
            pred = actl = 0.0
            for pk in picks["picks"]:
                m = pk.get("multiplier", 1)
                pred += m * proj.get(str(pk["element"]), {}).get(str(gw), 0)
                actl += m * act.get(pk["element"], (0, 0))[0]
            item["team_pred"], item["team_actual"] = round(pred, 1), round(actl, 1)
            if picks.get("active_chip"):
                item["chip"] = picks["active_chip"]
            # Free Hit week: the squad we suggested vs the one Tan played
            if picks.get("active_chip") == "freehit":
                sugs = []
                for fn in ("recs.json", "freehit.json"):
                    f = folder / fn
                    if f.exists():
                        fh = json.loads(f.read_text()).get("free_hit")
                        sugs += fh if isinstance(fh, list) else [fh] if fh else []
                pts = lambda x: act.get(x, (0, 0))[0]
                seen = set()
                item["fh_picks"] = []
                for sug in sugs:
                    by = sug.get("by", "bot")
                    if by in seen:
                        continue
                    seen.add(by)
                    item["fh_picks"].append({"by": by, "pts": sum(pts(x) for x in sug["xi"]) + pts(sug["captain"])})
                if item["fh_picks"]:
                    item["fh_you"] = round(actl, 1)
        rf = folder / "recs.json"
        if rf.exists():
            recs = json.loads(rf.read_text())
            top = (recs.get("top_moves_3gw") or [None])[0]
            if top:
                item["top_move_gain_actual"] = sum(
                    act.get(i, (0, 0))[0] - act.get(o, (0, 0))[0] for o, i in top["moves"])
        out.append(item)
    return out[-6:]


# --------------------------------------------------------------------- main
def apply_proposal():
    if not PROPOSAL.exists():
        print("No proposal to apply.")
        return False
    prop = json.loads(PROPOSAL.read_text())
    cal = json.loads(fb.CALIBRATION_FILE.read_text()) if fb.CALIBRATION_FILE.exists() else {"history": []}
    cal["params"] = prop["params"]
    cal.setdefault("history", []).append({
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "change": prop["changes"],
        "error_before": prop["mae_before"], "error_after": prop["mae_after"], "approved_by": "Tan"})
    fb.CALIBRATION_FILE.write_text(json.dumps(cal, indent=2))
    PROPOSAL.unlink()
    print("Applied:", "; ".join(prop["changes"]))
    return True


def main():
    if "--apply" in sys.argv:
        apply_proposal()
        return
    api = fb.Fpl(os.environ.get("FPL_DATA_DIR"))
    boot = api.get("bootstrap-static/")
    finished = [e["id"] for e in boot["events"] if e.get("finished") and e.get("data_checked", True)]
    if not finished:
        print("No finished gameweeks yet.")
        return
    latest = max(finished)
    state = json.loads(LEARN_STATE.read_text()) if LEARN_STATE.exists() else {}
    if state.get("last_learned_gw") == latest and os.environ.get("FORCE_LEARN") != "1":
        print(f"Already learned from GW{latest}.")
        return

    fixtures = api.get("fixtures/")
    hist = load_histories(api, boot, latest)
    gws = [g for g in finished if g >= 3][-WINDOW:]
    cases = []
    for gw in gws:
        players, fx, hb = snapshot(boot, fixtures, hist, gw)
        cases.append((gw, players, fx, hb, actual_points(hist, gw)))

    current = fb.load_params()
    before = evaluate(current, cases, boot["teams"])
    calibrated, notes, cur = calibrate_levels(current, cases, boot["teams"])
    if notes:
        cal = json.loads(fb.CALIBRATION_FILE.read_text()) if fb.CALIBRATION_FILE.exists() else {"history": []}
        cal["params"] = calibrated
        cal.setdefault("history", []).append({
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "change": notes, "auto": "level calibration",
            "bias_before": round(before["bias"], 3), "bias_after": round(cur["bias"], 3),
            "mae_before": round(before["mae"], 3), "mae_after": round(cur["mae"], 3)})
        fb.CALIBRATION_FILE.write_text(json.dumps(cal, indent=2))
        print("Auto-calibrated:", "; ".join(notes))
        current = calibrated
    best = search(current, cases, boot["teams"]) if len(cases) >= MIN_GWS else current
    new = evaluate(best, cases, boot["teams"])

    # per-GW rows for the log
    BACKTEST_CSV.parent.mkdir(parents=True, exist_ok=True)
    new_file = not BACKTEST_CSV.exists()
    with BACKTEST_CSV.open("a", newline="") as fh:
        w = csv.writer(fh)
        if new_file:
            w.writerow(["learned_on", "gw", "mae", "bias", "top30_avg_actual", "players", "minutes_mae"])
        for c in cases:
            r = evaluate(current, [c], boot["teams"])
            w.writerow([datetime.now(timezone.utc).strftime("%Y-%m-%d"), c[0],
                        round(r["mae"], 3), round(r["bias"], 3), round(r["top30_avg_actual"], 2), r["n"], round(r["minutes_mae"], 1)])

    gain = (cur["mae"] - new["mae"]) / cur["mae"] if cur["mae"] else 0
    changes = []
    for k in GRID:
        if best[k] != current[k]:
            changes.append(f"{NAMES[k]}: {current[k]} → {best[k]}")
    for k, v in best["pos_mult"].items():
        if v != current["pos_mult"].get(k, 1.0):
            changes.append(f"{fb.POS[int(k)]} points ×{current['pos_mult'].get(k, 1.0)} → ×{v}")
    if changes and gain >= MIN_GAIN:
        PROPOSAL.write_text(json.dumps({
            "created": datetime.now(timezone.utc).isoformat(), "based_on_gws": gws,
            "params": best, "changes": changes,
            "mae_before": round(cur["mae"], 3), "mae_after": round(new["mae"], 3),
            "top30_before": round(cur["top30_avg_actual"], 2), "top30_after": round(new["top30_avg_actual"], 2),
        }, indent=2))
    elif PROPOSAL.exists():
        PROPOSAL.unlink()

    SCORECARD.write_text(json.dumps({
        "updated": datetime.now(timezone.utc).isoformat(), "latest_gw": latest, "gws": gws,
        "current": cur, "before_calibration": before if notes else None,
        "real_sends": check_real_sends(api, hist, set(finished)),
        "proposal": PROPOSAL.exists(),
    }, indent=2))
    state["last_learned_gw"] = latest
    LEARN_STATE.write_text(json.dumps(state, indent=2))
    print(f"GW{gws[0]}–{gws[-1]}: error {cur['mae']:.2f} pts/player"
          + (f"; proposal {new['mae']:.2f} ({gain:.0%} better): " + "; ".join(changes) if PROPOSAL.exists() else "; no change proposed"))


if __name__ == "__main__":
    main()
