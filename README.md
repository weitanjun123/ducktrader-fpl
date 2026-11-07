# DuckTrader FPL transfer bot

DMs a transfer plan for FPL team **733983** about a day before every deadline.

**What it sends**
- Best move over the next **3** and **5** gameweeks (roll / 1 transfer / 2 transfers, hits counted at −4)
- Three runner-up single transfers
- Captain + vice, best XI and bench order, injury flags

**How it predicts (xPts)**
- Player xG/xA per 90 from the FPL API, 55% season / 45% last 6 GWs, shrunk toward position averages for low minutes
- Expected minutes from starts, recent minutes and injury % (injured players return gradually)
- Team attack/defence from goals + xG for/against; home +12%, away −10%
- FPL scoring: goals, assists, clean sheets, goals conceded, saves, appearance, bonus, cards, and the 2025/26 defensive contribution points (DEF 10+, MID/FWD 12+)
- Blank and double gameweeks handled through the fixture list

**Data**: free official FPL API only. Each run saves bootstrap, fixtures, your team and the projections to `data/GWxx_date/`.

## Setup
1. Repo secrets: `TELEGRAM_BOT_TOKEN` (bot token), `TELEGRAM_CHAT_ID` = `126977516` (your DM). Message the bot once first so it can DM you.
2. Optional repo variables: `FPL_TEAM_ID`, `FREE_TRANSFERS`.

## Test
Actions → **FPL transfer plan** → Run workflow. A test run does not stop the automatic send.
If the free-transfer count is wrong, type the right number in the box.

## Local test with sample data
```
python tests/make_sample.py /tmp/fplsample
FPL_DATA_DIR=/tmp/fplsample DRY_RUN=1 FORCE=1 python fpl_bot.py
```

Notes: prices use current cost (your sell price can be £0.1–0.2m lower). Free transfers are estimated from your transfer history; override if a chip or special top-up makes it wrong.
