# Fantasy League

A holiday-themed fantasy league you run in the browser. Flask serves the app and Supabase
PostgreSQL stores league data. There are no user accounts: a 6-digit **league code** gets
people in, and each team has a 4-digit passcode.

The draft, schedule, scoring and season finalizing run automatically. The league owner can
schedule the draft, pick for the team on the clock, veto trades, view hidden player values,
and run practice drafts/seasons.

## Supabase setup

1. Create a project at [Supabase](https://supabase.com/).
2. In the Supabase dashboard, open **SQL Editor** and create a new query.
3. Open `supabase/schema.sql` from this repository, copy the whole file into the SQL
   Editor, and run it. This creates all required tables and indexes. It is intended for a
   fresh database; there is no SQLite data migration.
4. In **Project Settings → Database → Connection string**, select the **Session pooler**
   connection string for a long-running Flask server. Copy the URI and replace its password
   placeholder with your database password.
5. Set the app environment variables below. Keep `DATABASE_URL` private; never commit it,
   put it in browser JavaScript, or share it publicly. Row-level security is enabled on the
   tables with no public client policies: the Flask server is the only intended database client.

## Run locally

```bash
pip install -r requirements.txt
# Set these in your shell, using the Supabase connection string:
export DATABASE_URL='postgresql://...'
export SECRET_KEY='replace-with-a-long-random-secret'
python app.py
```

Then open http://127.0.0.1:5000.

You can copy `.env.example` as a reference for the required environment variables. The
application does not load `.env` automatically; use your host's environment-variable
settings or a local environment loader.

## Environment variables

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | Supabase PostgreSQL connection URI (required) |
| `SECRET_KEY` | Long random value used to sign browser sessions (required in production) |
| `FANTASY_TICKER` | Set to `1` under Gunicorn to run the draft/season clock |
| `HOST` / `PORT` | Local bind address and port; defaults to `127.0.0.1` and `5000` |

## Game rules

- **League:** create a 6-digit code, choose 4–12 teams, and share the code.
- **Draft:** snake order, 20 seconds per pick, auto-picks when the clock expires. The owner
  can schedule the draft and pick for the team on the clock.
- **Roster:** 13 starters (1 Alpha, 3 Support, 5 Worker, 2 Prospect, 2 Tradition; a Prospect
  may start in the Alpha slot) plus 7 bench.
- **Season:** eight 4-day matchups starting December 1. Matchups 1–6 are regular season,
  7 is semifinals, and 8 is the championship.
- **Scores:** released on each holiday's schedule and matchups finalize at 11 pm EST on the
  last day.
- **Trades:** managers can propose and accept/decline trades; the owner can veto. Trades
  close at matchup 5, day 2, 11 pm EST.
- **Practice:** mock drafts and practice seasons do not change the real league.

The default player pool is in `players_data.py` (57 players per holiday, 228 total).
`python seed.py LEAGUECODE` refreshes an existing league's pool.

## Deploy to Vercel (recommended)

This repository is a Flask app. Vercel detects the root-level `app.py` automatically;
no separate frontend or API rewrite is needed.

1. Create your Supabase project and run `supabase/schema.sql` in its SQL Editor.
2. Push the `supabase-migration` branch to GitHub, then import this repository at
   [Vercel New Project](https://vercel.com/new).
3. Keep the project root as the repository root. Vercel should detect Flask/Python
   automatically; do not set a custom build command or output directory.
4. In **Project Settings → Environment Variables**, add:
   - `DATABASE_URL`: the full Supabase **Shared Pooler** connection URI. Replace the
     password placeholder locally before pasting it into Vercel.
   - `SECRET_KEY`: a long, random secret used to sign sessions. Generate a fresh value;
     do not reuse the database password.
5. Deploy. Keep both values private and do not commit them to GitHub.

### Important Vercel runtime note

Vercel runs Flask as a request-driven Function, not as a permanently running server.
The app advances its draft/season engine when requests arrive, but its background
30-second ticker is deliberately disabled on Vercel. That means timed auto-picks and
matchup finalization can be delayed until another request reaches the app. For dependable
hands-off timing, this project needs a separate always-on worker or a scheduler that calls
a protected tick endpoint; Vercel Hobby's built-in Cron schedule is not frequent enough
for the draft's 20-second pick clock.

`render.yaml` is retained only as an optional Render deployment file. Do not configure
`FANTASY_TICKER=1` on Vercel.

## Tests

The smoke test uses a dedicated, empty PostgreSQL database. Do not run it against a live
league database.

```bash
psql "$DATABASE_URL" -f supabase/schema.sql
python -m py_compile app.py seed.py players_data.py
python test_smoke.py
```

GitHub Actions runs the same smoke test against a temporary PostgreSQL service on pushes
and pull requests.
