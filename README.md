# Fantasy League

A holiday-themed fantasy league you run in the browser. One Python file (Flask + SQLite),
no accounts: a 6-digit **league code** gets people in, and each team has a 4-digit passcode.

Once a league is created everything runs by itself: the draft, the schedule, scoring and
finalizing. The league owner can **schedule the draft**, **pick for a team** on the clock, **veto trades**,
look at the hidden player values, and run a fake practice season.

## Run it

```bash
pip install -r requirements.txt
python app.py            # open http://localhost:5000
```

Settings (all optional, environment variables):

| Variable | Meaning | Default |
|---|---|---|
| `FANTASY_DATA` | folder for the database and secret key | the project folder |
| `FANTASY_DB` | full path of the database file | `<FANTASY_DATA>/fantasy.db` |
| `SECRET_KEY` | session signing key | generated into `<FANTASY_DATA>/.secret_key` |
| `HOST` / `PORT` | where `python app.py` listens | `127.0.0.1` / `5000` |
| `FANTASY_TICKER` | set to `1` to start the background clock (needed under gunicorn) | off |

## How it plays

* **Create a league**: pick a 6-digit code, a size (4 to 12 teams), and your own team.
  Share the code. Others type it, then add a team or sign in with their team passcode.
* **Draft**: the owner can schedule it (EST); otherwise it starts automatically when the league
  is full. Snake order, 20 seconds a pick (then it auto-picks), and the owner can pick for
  the team on the clock. Everyone can see every player's hidden values during the draft.
  Before the draft, anyone can run a **practice draft** against bots.
* **Roster**: 13 starters (1 Alpha, 3 Support, 5 Worker, 2 Prospect, 2 Tradition; a
  Prospect may start in the Alpha slot) plus 7 bench. Lineups can be set for upcoming
  weeks on the My Team page.
* **Season**: 8 matchups of 4 days, starting Dec 1. Matchups 1-6 are the regular season,
  7 is the semifinals (1 v 4, 2 v 3), 8 is the championship.
* **Scores** are released per holiday (Christmas 8 pm EST the day before a matchup ends;
  Hanukkah 11 am, New Years 5 pm, Kwanzaa 8 pm on its last day). Matchups finalize at
  11 pm EST on the last day. After a player's score is released they can't move in or out
  of the starting lineup or be picked up.
* **Trades**: propose, the other team accepts or declines. The owner may veto. Deadline:
  matchup 5, day 2, 11 pm EST. A team pushed over 20 players gets a temporary bench slot
  and its starters stay locked until it drops back down.
* **Practice season** (owner only, on the League page): simulates a whole fake season
  without touching the real league.

The default player pool lives in `players_data.py`. `python seed.py LEAGUECODE` refreshes
an existing league's pool.

## Tests

```bash
python test_smoke.py
```

## Put it on GitHub

1. Create an empty repository on github.com (no README, no .gitignore).
2. In this folder:
   ```bash
   git init
   git add .
   git commit -m "Fantasy league"
   git branch -M main
   git remote add origin https://github.com/YOUR-NAME/YOUR-REPO.git
   git push -u origin main
   ```
   `.gitignore` keeps your database and secret key out of the repo.
3. GitHub Actions (`.github/workflows/ci.yml`) now runs the tests on every push.

**GitHub Pages can't host this** (it only serves static files; this app needs a Python
server). To play it online:

* **GitHub Codespaces** (easiest): on the repo click *Code, Codespaces, Create*. The
  `.devcontainer` installs everything; run `python app.py` and open the forwarded port 5000.
  Make the port public to share it with friends while the Codespace is running.
* **A host such as Render or Railway**: connect the repo, build with
  `pip install -r requirements.txt`, start with the command in `Procfile`, set
  `SECRET_KEY`, and attach a persistent disk with `FANTASY_DATA` pointing at it so the
  database survives restarts.
