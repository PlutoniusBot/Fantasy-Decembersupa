# Fantasy December

A holiday-themed fantasy league web app built with Flask and Supabase PostgreSQL.

## Supabase setup

1. Create a project at https://supabase.com/.
2. Open **SQL Editor** in the Supabase dashboard.
3. Paste the contents of `supabase/schema.sql` and click **Run**.
4. Open **Project Settings -> Database -> Connection string** and copy the PostgreSQL URI.
5. Copy `.env.example` to `.env`, then fill in `DATABASE_URL` and `SECRET_KEY`.
6. Keep both values private. Never commit `.env` or database passwords.

The app also executes the idempotent schema statements when it first connects, but running the SQL file manually is recommended.

## Run locally

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000.

## Environment variables

- `DATABASE_URL`: Supabase PostgreSQL connection string (required).
- `SECRET_KEY`: Flask session signing key (set a long random value for hosted use).
- `HOST` and `PORT`: local bind address and port.
- `FANTASY_TICKER=1`: starts the in-process draft/season clock. Run it on exactly one always-on process; do not enable it on multiple instances or serverless functions.

Never commit `.env`, database passwords, or production secrets.

## Player pool

The source project imported `players_data.py` but did not include it. This repository now has a generated 228-player starter pool (57 entries per holiday) so new leagues can be created. Edit `players_data.py` to customize it.

## Tests

Run `python test_smoke.py` against a disposable PostgreSQL database, never a live league database. GitHub Actions uses a temporary PostgreSQL service.
