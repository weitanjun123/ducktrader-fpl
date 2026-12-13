"""The bot's own FPL team – "bot vs Tan".

The bot keeps a persistent 15-man squad (started from Tan's squad before GW16) and manages it
every gameweek with the same model it uses for Tan's suggestions: it makes (or rolls) transfers,
picks an XI and captain, remembers everything in bot_team.json, and after each gameweek scores
itself from FPL's live points (with auto-subs and vice-captain) against Tan's real score.

Prices: buys at current price, sells at current price (FPL's 50% sell-on profit rule is ignored),
so the bot's bank is a close approximation.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILE = ROOT / "bot_team.json"
ROLL_VALUE = 2.0   # a banked free transfer is worth about 2 pts next week
HIT = 4


def load():
    return json.loads(FILE.read_text()) if FILE.exists() else None


def save(bt):
    FILE.write_text(json.dumps(bt, indent=1))


def init(squad, bank, ft, gw):
    return {"start_gw": gw, "squad": list(squad), "bank": bank, "ft": ft, "gws": {}, "points": {}}


def choose_moves(ranked, ft, first_gw_gain):
    """Pick the bot's transfers from the ranked 3-GW options, or roll.

    A move set is taken only if its 3-GW net gain beats rolling (ROLL_VALUE per free transfer used,
    unless free transfers are already at the cap of 5) and it gains something in the coming GW
    (fixture timing rule)."""
    for net, moves, gross in ranked:
        free_used = min(len(moves), ft)
        bar = 0.8 if ft >= 5 else ROLL_VALUE * free_used
        if len(moves) > ft:
            bar = max(bar, 1.0)     # hits must clearly pay
        if net >= bar and first_gw_gain(moves) >= 0.5:
            return net, moves
    return 0.0, []


def plan(bt, next_gw, P, proj, gws, optimise, top_moves, per_gw_gain, best_xi, capt):
    """Plan (or re-plan, if run again before the deadline) the bot team's moves for next_gw."""
    key = str(next_gw)
    if key in bt["gws"]:
        before = bt["gws"][key]["before"]
    else:
        before = {"squad": bt["squad"], "bank": bt["bank"], "ft": bt["ft"]}
    squad, bank, ft = list(before["squad"]), before["bank"], before["ft"]
    base, singles, doubles = optimise(squad, bank, P, proj, gws[:3])
    ranked = top_moves({"base": base, "singles": singles, "doubles": doubles}, ft, 25)
    pos_of = {x: P[x]["element_type"] for x in P}
    net, moves = choose_moves(ranked, ft, lambda mv: per_gw_gain(squad, mv, proj, gws[:1], pos_of)[0])
    for o, i in moves:
        squad = [i if x == o else x for x in squad]
        bank += P[o]["now_cost"] - P[i]["now_cost"]
    hit = max(0, len(moves) - ft) * HIT
    ft_next = 1 if hit else min(5, max(0, ft - len(moves)) + 1)
    _, xi, _ = best_xi(squad, proj, next_gw, {x: P[x]["element_type"] for x in squad})
    cap_rank = sorted(xi, key=lambda x: -capt.get(x, proj[x].get(next_gw, 0)))
    bench = [x for x in squad if x not in xi]
    gk_bench = [x for x in bench if P[x]["element_type"] == 1]
    out_bench = sorted([x for x in bench if P[x]["element_type"] != 1], key=lambda x: -proj[x].get(next_gw, 0))
    pred = sum(proj[x].get(next_gw, 0) for x in xi) + proj[cap_rank[0]].get(next_gw, 0) - hit
    bt["gws"][key] = {"before": before, "moves": moves, "net3": round(net, 1), "hit": hit,
                      "squad": squad, "xi": xi, "bench": gk_bench + out_bench,
                      "captain": cap_rank[0], "vice": cap_rank[1], "pred": round(pred, 1)}
    bt["squad"], bt["bank"], bt["ft"] = squad, bank, ft_next
    return bt["gws"][key]


def _autosub_points(xi, bench, captain, vice, pts, mins, pos_of):
    """FPL-style auto-subs (formation kept legal) and vice-captain fallback."""
    team = list(xi)
    for starter in list(xi):
        if mins.get(starter, 0) > 0:
            continue
        for b in bench:
            if b in team or mins.get(b, 0) == 0:
                continue
            if (pos_of[starter] == 1) != (pos_of[b] == 1):
                continue
            trial = [b if x == starter else x for x in team]
            cnt = {k: sum(1 for x in trial if pos_of[x] == k) for k in (1, 2, 3, 4)}
            if cnt[1] == 1 and cnt[2] >= 3 and cnt[3] >= 2 and cnt[4] >= 1:
                team = trial
                break
    c = captain if mins.get(captain, 0) > 0 else vice if mins.get(vice, 0) > 0 else None
    return sum(pts.get(x, 0) for x in team) + (pts.get(c, 0) if c else 0)


def score_finished(bt, api, events, hist, P):
    """Score every planned GW that FPL has finished; returns list of newly scored GWs."""
    done = {e["id"] for e in events if e.get("finished") and e.get("data_checked")}
    you = {h["event"]: h["points"] - h.get("event_transfers_cost", 0) for h in (hist or {}).get("current", [])}
    new = []
    for key, g in bt["gws"].items():
        gw = int(key)
        if gw not in done or key in bt["points"]:
            continue
        live = api.get(f"event/{gw}/live/") or {}
        pts = {e["id"]: e["stats"]["total_points"] for e in live.get("elements", [])}
        mins = {e["id"]: e["stats"]["minutes"] for e in live.get("elements", [])}
        pos_of = {x: P[x]["element_type"] for x in g["squad"] if x in P}
        bot = _autosub_points(g["xi"], g["bench"], g["captain"], g["vice"], pts, mins, pos_of) - g["hit"]
        bt["points"][key] = {"bot": bot, "you": you.get(gw)}
        new.append(gw)
    return new


def lines(bt, next_gw, P, T, proj, capt):
    """Telegram section: running score + the bot team's plan for next_gw."""
    name = lambda x: P[x]["web_name"]
    tag = lambda x: f"{name(x)} ({T[P[x]['team']]['short_name']}, £{P[x]['now_cost'] / 10:.1f}m)"
    out = ["<b>🤖 BOT TEAM vs 🦆 YOU</b>"]
    scored = sorted(((int(k), v) for k, v in bt["points"].items() if v.get("you") is not None))
    if scored:
        tb = sum(v["bot"] for _, v in scored)
        ty = sum(v["you"] for _, v in scored)
        gw_last, last = scored[-1]
        out.append(f"Last: GW{gw_last} bot <b>{last['bot']}</b> · you <b>{last['you']}</b>")
        lead = "bot" if tb > ty else "you" if ty > tb else "level"
        out.append(f"Since GW{bt['start_gw']}: bot {tb} · you {ty} → <b>{lead}{f' +{abs(tb - ty)}' if tb != ty else ''}</b>")
    else:
        out.append(f"Started GW{bt['start_gw']} from your squad. First result after GW{bt['start_gw']}.")
    g = bt["gws"].get(str(next_gw))
    if g:
        if g["moves"]:
            mv = "; ".join(f"{name(o)} ➜ {tag(i)}" for o, i in g["moves"])
            out.append(f"Bot's GW{next_gw} moves: {mv}" + (f" (−{g['hit']} hit)" if g["hit"] else ""))
        else:
            out.append(f"Bot's GW{next_gw} moves: roll (FT next week: {bt['ft']})")
        xi = sorted(g["xi"], key=lambda x: (P[x]["element_type"], -proj[x].get(next_gw, 0)))
        out.append("XI: " + ", ".join(name(x) + (" (C)" if x == g["captain"] else " (V)" if x == g["vice"] else "")
                                      for x in xi))
        out.append("Bench: " + ", ".join(name(x) for x in g["bench"]) + f" · predicted {g['pred']:.0f}")
    out.append("")
    return out
