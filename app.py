"""Fantasy League: a small Flask app. Run it with:

    pip install -r requirements.txt
    python app.py          # then open http://localhost:5000

Everything runs by itself (the draft, the schedule, scoring, finalizing). The league
owner can only veto trades and look at player values. See README.md.
"""
import os, re, json, math, random, threading, time
import psycopg
from collections import defaultdict, Counter
from datetime import date, datetime, timedelta, timezone
from flask import (Flask, g, request, session, redirect, render_template_string,
                   abort, flash)
from jinja2 import DictLoader
from werkzeug.security import generate_password_hash, check_password_hash
from players_data import all_players

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("FANTASY_DATA", BASE)
KEY_PATH = os.path.join(DATA_DIR, ".secret_key")
os.makedirs(DATA_DIR, exist_ok=True)

def _secret():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"].encode()
    if not os.path.exists(KEY_PATH):
        with open(KEY_PATH, "wb") as f:
            f.write(os.urandom(32))
    return open(KEY_PATH, "rb").read()

app = Flask(__name__)
app.secret_key = _secret()

@app.route("/service-worker.js")
def service_worker():
    response = app.send_static_file("service-worker.js")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER") or os.environ.get("VERCEL")),
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))   # secure cookies on hosted HTTPS deployments

# ---------- rules ----------
POSITIONS = ["Alpha", "Support", "Worker", "Prospect", "Tradition"]
LINEUP = {"Alpha": 1, "Support": 3, "Worker": 5, "Prospect": 2, "Tradition": 2}
CAP = {k.lower(): v for k, v in LINEUP.items()}   # starting slots by slot name
BENCH_MAX = 7
ROSTER_MAX = sum(LINEUP.values()) + BENCH_MAX     # 13 starters + 7 bench = 20
HOLIDAYS = ["Christmas", "Hanukkah", "Kwanzaa", "New Years"]
DAYS_PER_MATCHUP = 4
PICK_SECONDS = 20          # time on the clock before the draft auto-picks
VETO_HOURS = 24            # the owner can undo an accepted trade for this long
DEFAULT_POWER = {"Alpha": 5, "Support": 3, "Worker": 1, "Prospect": 3, "Tradition": 4}
# Points a player may score in one matchup, by power. Never shown to players.
POWER_RANGE = {0: (-10, 5), 1: (-5, 15), 2: (-2.5, 22.5), 3: (0, 30),
               4: (5, 40), 5: (10, 50), 6: (10, 60), 7: (12.5, 72.5)}
# When each holiday's scores are released: (days after the matchup's first day, hour EST).
RELEASE = {"Christmas": (2, 20), "Hanukkah": (3, 11), "New Years": (3, 17), "Kwanzaa": (3, 20)}
EST = timezone(timedelta(hours=-5), "EST")
NOW_OVERRIDE = None   # tests can set a fixed datetime here
STARTER = "slot is not null and slot != 'bench'"

# What each kind of player does. Points are split across these, each count worth 0.1 point.
UNIT_SETS = [
    ("Santa Claus", ["miles flown", "presents delivered", "cookies eaten"]),
    ("(Reindeer)", ["miles flown", "rooftops landed on", "carrots eaten"]),
    ("Mrs. Claus", ["presents assembled", "cookies baked", "cocoa poured"]),
    ("(Elf)", ["presents assembled", "presents packed", "ribbons tied"]),
    ("Menorah", ["hours lit", "prayers whispered", "wax drops melted"]),
    ("Shamash", ["hours lit", "candles lit", "wax drops melted"]),
    ("Candle", ["hours lit", "principles recited", "wax drops melted"]),
    ("Dreidel", ["times spun", "gelt won", "letters landed"]),
    ("Gold Coin", ["Chocolate Value", "foil unwrapped", "bites taken"]),
    ("Mkeka", ["objects held", "people seated"]),
    ("Ear of Corn", ["kernels eaten", "husks shucked"]),
    ("Ancestor", ["people blessed", "stories told", "proverbs shared"]),
    ("Zawadi", ["people blessed", "wrapping paper torn"]),
    ("Glasses", ["people worn", "midnights watched"]),
    ("Unity Cup", ["people unified", "sips shared"]),
    ("New York Ball", ["inches dropped", "crystals sparkled", "crowds cheered"]),
    ("Firework", ["vibrance", "booms heard", "sparks scattered"]),
    ("Resolution", ["people influenced", "promises kept"]),
    ("Lion ", ["roars heard", "gazelles chased", "naps taken"]),
    ("Elephant", ["gallons sprayed", "peanuts eaten", "trumpet blasts"]),
    ("Rat (Zodiac)", ["cheese wedges stolen", "tunnels dug"]),
    ("Ox (Zodiac)", ["acres plowed", "carts pulled"]),
    ("Tiger (Zodiac)", ["pounces", "stripes flashed"]),
    ("Rabbit (Zodiac)", ["carrots eaten", "hops hopped"]),
    ("Dragon (Zodiac)", ["fireballs breathed", "treasures hoarded"]),
    ("Snake (Zodiac)", ["venom injected", "skins shed"]),
    ("Horse (Zodiac)", ["furlongs galloped", "fences jumped"]),
    ("Goat (Zodiac)", ["mountains climbed", "tin cans eaten"]),
    ("Monkey (Zodiac)", ["bananas peeled", "vines swung"]),
    ("Rooster (Zodiac)", ["wake-up crows", "sunrises announced"]),
    ("Dog (Zodiac)", ["sticks fetched", "tails wagged"]),
    ("Pig (Zodiac)", ["mud baths taken", "truffles found"]),
]
DEFAULT_UNITS = ["points scored", "highlights made"]

def units_for(name):
    for key, units in UNIT_SETS:
        if key.lower() in name.lower():
            return units
    return DEFAULT_UNITS

def units_of(p):
    u = p["unit"].split("|") if p["unit"] else []
    return list(dict.fromkeys("carrots eaten" if x.lower() == "carrots munched" else x for x in (u if len(u) > 1 else units_for(p["name"]))))

def split_units(pid, n, k):
    """Spread n tenths of a point across k activities (stable for the same player and total)."""
    if n < 0:
        return [n] + [0] * (k - 1)
    rng = random.Random(f"split:{pid}:{n}")
    w = [rng.uniform(0.4, 1.6) for _ in range(k)]
    counts = [int(n * x / sum(w)) for x in w[:-1]]
    return counts + [n - sum(counts)]

def did(p, v):
    """What a player did to earn v points."""
    n, units = round(v * 10), units_of(p)
    if n == 0:
        return "nothing yet"
    return ", ".join(f"{c:,} {u}" for c, u in zip(split_units(p["id"], n, len(units)), units))

def show(p, v):
    return f"{did(p, v)} ({v:g} points)" if round(v * 10) else "nothing yet"

app.add_template_global(show)
app.add_template_global(did)

def pos(s):
    return s if s in POSITIONS else "Tradition"

# ---------- database ----------
class HybridRow(dict):
    """PostgreSQL row with sqlite3.Row-style name and numeric indexing."""
    def __init__(self, names, values):
        super().__init__(zip(names, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def hybrid_row(cursor):
    # psycopg also asks for a row factory on UPDATE/DELETE statements with no result set.
    if cursor.description is None:
        return tuple
    names = [column.name for column in cursor.description]
    return lambda values: HybridRow(names, values)


def _postgres_placeholders(sql):
    """Translate SQLite qmark placeholders without touching quoted string literals."""
    out, quote, i = [], None, 0
    while i < len(sql):
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 1
                else:
                    quote = None
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class Database:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, args=()):
        sql = re.sub(r"\bifnull\s*\(", "COALESCE(", sql, flags=re.I)
        sql = re.sub(
            r"^\s*insert\s+or\s+replace\s+into\s+pscores",
            "INSERT INTO pscores", sql, flags=re.I)
        if re.match(r"^\s*insert\s+into\s+pscores", sql, re.I):
            sql = sql.rstrip().rstrip(";") + (
                " ON CONFLICT (player_id, round) DO UPDATE SET "
                "raw=EXCLUDED.raw, eff=EXCLUDED.eff, "
                "team_id=EXCLUDED.team_id, slot=EXCLUDED.slot")
        sql = re.sub(
            r"^\s*insert\s+or\s+replace\s+into\s+practice",
            "INSERT INTO practice", sql, flags=re.I)
        if re.match(r"^\s*insert\s+into\s+practice", sql, re.I):
            sql = sql.rstrip().rstrip(";") + (
                " ON CONFLICT (league_id, team_id) DO UPDATE SET state=EXCLUDED.state")
        return self.connection.execute(_postgres_placeholders(sql), args or None)

    def executemany(self, sql, seq):
        cursor = self.connection.cursor()
        cursor.executemany(_postgres_placeholders(sql), seq)
        return cursor

    def commit(self):
        self.connection.commit()

    def close(self):
        self.connection.close()


def db():
    if "db" not in g:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RuntimeError(
                "DATABASE_URL is missing. Add your Supabase PostgreSQL connection string "
                "to the environment before starting the app.")
        connection = psycopg.connect(
            database_url, connect_timeout=10, row_factory=hybrid_row)
        g.db = Database(connection)
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


def q(sql, args=(), one=False):
    rows = db().execute(sql, args).fetchall()
    return (rows[0] if rows else None) if one else rows


def ex(sql, args=()):
    match = re.match(r"\s*insert\s+into\s+([a-z_]+)", sql, re.I)
    if match and match.group(1).lower() in {
        "leagues", "teams", "players", "games", "moves", "trades"
    } and " returning " not in sql.lower():
        cur = db().execute(sql.rstrip().rstrip(";") + " RETURNING id", args)
        row = cur.fetchone()
        db().commit()
        return row["id"] if row else None
    db().execute(sql, args)
    db().commit()
    return None

# ---------- auth ----------
def valid_pin(p):
    return bool(re.fullmatch(r"\d{4}", p or ""))

def league_or_404(code):
    l = q("select * from leagues where code=?", (code,), one=True)
    if not l:
        abort(404)
    session["last"] = l["code"]
    return l

def who(l):
    return session.get("auth", {}).get(l["code"])

def set_auth(code, data):
    a = dict(session.get("auth", {}))
    a[code] = data
    session["auth"] = a
    session["last"] = code

def is_owner(l):
    a = who(l)
    return bool(a) and a["role"] == "owner"

def need_owner(code):
    l = league_or_404(code)
    if not is_owner(l):
        abort(403)
    return l

def my_team(l):
    a = who(l)
    return a.get("team_id") if a else None

def go_next(code, default):
    n = request.form.get("next", "")
    return redirect(n if n.startswith(f"/l/{code}/") else default)

def page(tpl, l, tab, **kw):
    return render_template_string(tpl, l=l, a=who(l), tab=tab, **kw)

# ---------- time ----------
def nowt():
    return NOW_OVERRIDE or datetime.now(EST)

def day(l, r, offset, hour=0):
    d = date.fromisoformat(l["start_date"]) + timedelta(days=DAYS_PER_MATCHUP * (r - 1) + offset)
    return datetime(d.year, d.month, d.day, hour, tzinfo=EST)

def end_at(l, r):
    return day(l, r, 3, 23)   # 11 pm EST on the last day: scores final

_PROGRESSION_TABLES_READY = False

def ensure_progression_tables():
    """Additive, league-scoped tables; existing league/player data is never rewritten."""
    global _PROGRESSION_TABLES_READY
    if _PROGRESSION_TABLES_READY:
        return
    database = db()
    database.execute("""
        create table if not exists public.league_release_schedules (
            league_id bigint not null references public.leagues(id) on delete cascade,
            holiday text not null,
            day_offset integer not null check (day_offset between 0 and 3),
            hour integer not null check (hour between 0 and 23),
            primary key (league_id, holiday)
        )
    """)
    database.execute("""
        create table if not exists public.matchup_progression_runs (
            league_id bigint not null references public.leagues(id) on delete cascade,
            round integer not null,
            applied_at text not null,
            primary key (league_id, round)
        )
    """)
    database.execute("""
        create table if not exists public.matchup_progression (
            league_id bigint not null references public.leagues(id) on delete cascade,
            round integer not null,
            position text not null,
            upgrades integer not null default 0,
            downgrades integer not null default 0,
            primary key (league_id, round, position)
        )
    """)
    database.execute("""
        create table if not exists public.player_power_history (
            league_id bigint not null references public.leagues(id) on delete cascade,
            round integer not null,
            player_id bigint not null,
            player_name text not null,
            position text not null,
            old_power integer not null,
            new_power integer not null,
            primary key (league_id, round, player_id)
        )
    """)
    database.execute("""
        create table if not exists public.player_power_manual (
            id bigserial primary key,
            league_id bigint not null references public.leagues(id) on delete cascade,
            player_id bigint not null,
            player_name text not null,
            old_power integer not null,
            new_power integer not null,
            changed_at text not null
        )
    """)
    database.execute("""
        create table if not exists public.dispatch_editions (
            league_id bigint not null references public.leagues(id) on delete cascade,
            round integer not null,
            articles text not null,
            primary key (league_id, round)
        )
    """)
    database.execute("""create table if not exists public.team_record_overrides (
  league_id bigint not null references public.leagues(id) on delete cascade,
  team_id bigint not null references public.teams(id) on delete cascade,
  through_round integer not null check (through_round between 0 and 6),
  wins integer not null check (wins between 0 and 6),
  losses integer not null check (losses between 0 and 6),
  ties integer not null check (ties between 0 and 6),
  check (wins + losses + ties <= 6),
  primary key (league_id, team_id)
)""")
    database.execute("alter table public.team_record_overrides enable row level security")
    for table in ("league_release_schedules", "matchup_progression_runs", "matchup_progression", "player_power_history", "player_power_manual", "dispatch_editions"):
        database.execute(f"alter table public.{table} enable row level security")
    database.commit()
    _PROGRESSION_TABLES_READY = True

def release_schedule(l):
    ensure_progression_tables()
    settings = {row["holiday"]: (row["day_offset"], row["hour"]) for row in q(
        "select holiday, day_offset, hour from public.league_release_schedules where league_id=?",
        (l["id"],))}
    return {holiday: {"day": settings.get(holiday, RELEASE.get(holiday, (3, 20)))[0],
                      "hour": settings.get(holiday, RELEASE.get(holiday, (3, 20)))[1]}
            for holiday in HOLIDAYS}

def release_at(l, r, p):
    if r is not None and r >= 2:
        return day(l, r, 3, 18)
    ensure_progression_tables()
    saved = q("select day_offset, hour from public.league_release_schedules where league_id=? and holiday=?",
              (l["id"], p["holiday"]), one=True)
    off, hr = (saved["day_offset"], saved["hour"]) if saved else RELEASE.get(p["holiday"], (3, 20))
    return day(l, r, off, hr)

def trade_deadline(l):
    """Matchup 5, day 2, 11 pm EST."""
    return day(l, 5, 1, 23) if l["start_date"] else None

def trades_open(l):
    dl = trade_deadline(l)
    return l["draft_state"] == "done" and (dl is None or nowt() < dl)

def fmt(d):
    return f"{d:%b} {d.day}, {d.hour % 12 or 12} {'pm' if d.hour >= 12 else 'am'} EST"

def when_text(iso):
    if not iso:
        return None
    d = datetime.fromisoformat(iso)
    return f"{d:%b} {d.day}, {d:%I:%M %p} EST"

def stamp(iso):
    d = datetime.fromisoformat(iso)
    return f"{d:%b} {d.day}, {d:%I:%M %p}"

def next_round(l):
    return q("select min(round) r from games where league_id=? and final=0", (l["id"],), one=True)["r"]

def released(l, p, r):
    """Has this player's score for matchup r been released yet?"""
    return bool(l["start_date"]) and r is not None and nowt() >= (day(l, r, 2, 10) if r >= 2 else release_at(l, r, p))

# ---------- scoring and projections ----------
def power_of(p):
    return DEFAULT_POWER[pos(p["position"])] if p["power"] is None else p["power"]

def gain(p):
    """A player's Score for the current matchup (rolled each week)."""
    return float(p["score"] or 0)

def visible_score(l, p, r):
    """Read-only deterministic reveal; never changes the stored weekly score."""
    if not released(l, p, r):
        return None
    final = gain(p)
    if r < 2 or nowt() >= release_at(l, r, p):
        return final
    steps = min(128, max(0, int((nowt() - day(l, r, 2, 10)).total_seconds() // 900)))
    if final <= 0:
        return 0.0
    rng = random.Random(f"reveal-v1:{l['id']}:{r}:{p['id']}")
    weights = [0.0 if rng.random() < 0.35 else rng.expovariate(1.0) for _ in range(128)]
    total = sum(weights)
    fraction = sum(weights[:steps]) / total if total else steps / 128
    return min(final, round(final * fraction, 1))

def prange(p):
    return POWER_RANGE[max(0, min(7, power_of(p)))]

def mid(p):
    lo, hi = prange(p)
    return (lo + hi) / 2

def range_sd(p):
    lo, hi = prange(p)
    return (hi - lo) / math.sqrt(12)

def lasts_map(lid):
    return {r["player_id"]: r["eff"] for r in q(
        "select s.player_id, s.eff from pscores s where s.round=(select max(round) from pscores s2 "
        "where s2.player_id=s.player_id) and s.player_id in (select id from players where league_id=?)", (lid,))}

def avgs_map(lid):
    return {r["player_id"]: r["a"] for r in q(
        "select player_id, avg(eff) a from pscores where player_id in "
        "(select id from players where league_id=?) group by player_id", (lid,))}

def pos_ranks(lid, avgs):
    """player id -> (rank by average within their position, how many are ranked)."""
    by = defaultdict(list)
    for p in q("select id, position from players where league_id=?", (lid,)):
        if p["id"] in avgs:
            by[pos(p["position"])].append(p["id"])
    out = {}
    for ids in by.values():
        for i in ids:
            out[i] = (1 + sum(1 for j in ids if avgs[j] > avgs[i]), len(ids))
    return out

def projection(p, lasts):
    """Average of the middle of the player's power range and last week's score."""
    last = lasts.get(p["id"])
    return round(mid(p) if last is None else (mid(p) + last) / 2, 1)

def win_prob(pa, va, pb, vb):
    sd = math.sqrt(va + vb)
    if sd == 0:
        return 1.0 if pa > pb else 0.0 if pa < pb else 0.5
    return 0.5 * (1 + math.erf((pa - pb) / sd / math.sqrt(2)))

def roll(p):
    """Weekly values. Performance: 1/5 chance to play one power lower, 1/5 one higher.
    Score: a random number, to the tenth, inside the range of the power they play at."""
    r = random.random()
    shift = -1 if r < 0.2 else 1 if r < 0.4 else 0
    pw = power_of(p)
    plays = max(0, min(7, pw + shift))
    lo, hi = POWER_RANGE[plays]
    return plays - pw, random.randint(round(lo * 10), round(hi * 10)) / 10

def roll_players(lid, only_missing):
    sql = "select * from players where league_id=?" + (" and score is null" if only_missing else "")
    for p in q(sql, (lid,)):
        perf, score = roll(p)
        ex("update players set perf=?, score=? where id=?", (perf, score, p["id"]))

def drift(kind, pw):
    """New power after a matchup: 10% up and 10% down (Prospects 65% each); Traditions never change."""
    if kind == "Tradition":
        return pw
    chance = 0.65 if kind == "Prospect" else 0.10
    return pw + (1 if pw < 7 and random.random() < chance else 0) \
              - (1 if pw > 0 and random.random() < chance else 0)

def apply_matchup_progression(lid, round_):
    """Apply performance-driven power changes once and save position totals and owner history."""
    ensure_progression_tables()
    database = db()
    try:
        claimed = database.execute(
            "insert into public.matchup_progression_runs(league_id,round,applied_at) "
            "values(?,?,?) on conflict (league_id,round) do nothing returning round",
            (lid, round_, nowt().isoformat())).fetchone()
        if not claimed:
            database.commit()
            return
        counts = {name: {"upgrades": 0, "downgrades": 0} for name in POSITIONS}
        players = q("select id, name, position, power, perf from players where league_id=?", (lid,))
        for player in players:
            current = DEFAULT_POWER[pos(player["position"])] if player["power"] is None else player["power"]
            performance = player["perf"] or 0
            updated = current
            if performance > 0 and current < 7:
                updated += 1
            elif performance < 0 and current > 0:
                updated -= 1
            if updated != current:
                database.execute("update players set power=? where id=?", (updated, player["id"]))
                group = pos(player["position"])
                database.execute(
                    "insert into public.player_power_history(league_id,round,player_id,player_name,position,old_power,new_power) "
                    "values(?,?,?,?,?,?,?)",
                    (lid, round_, player["id"], player["name"], group, current, updated))
                counts[group]["upgrades" if updated > current else "downgrades"] += 1
        for name in POSITIONS:
            database.execute(
                "insert into public.matchup_progression(league_id,round,position,upgrades,downgrades) "
                "values(?,?,?,?,?)",
                (lid, round_, name, counts[name]["upgrades"], counts[name]["downgrades"]))
        database.commit()
    except Exception:
        database.connection.rollback()
        raise

def drift_power(lid):
    # Kept for the isolated practice-season simulator only.
    for p in q("select * from players where league_id=?", (lid,)):
        new = drift(pos(p["position"]), power_of(p))
        if new != power_of(p):
            ex("update players set power=? where id=?", (new, p["id"]))

_TEAM_BONUS_TABLE_READY = False

def ensure_team_bonus_table():
    """Create the additive bonus table on first use; never rewrites existing league data."""
    global _TEAM_BONUS_TABLE_READY
    if _TEAM_BONUS_TABLE_READY:
        return
    database = db()
    database.execute("""
        create table if not exists public.team_week_bonuses (
            league_id bigint not null references public.leagues(id) on delete cascade,
            team_id bigint not null references public.teams(id) on delete cascade,
            round integer not null,
            points double precision not null default 0,
            primary key (league_id, team_id, round)
        )
    """)
    database.execute("alter table public.team_week_bonuses enable row level security")
    database.commit()
    _TEAM_BONUS_TABLE_READY = True

def team_bonus(lid, tid, r):
    ensure_team_bonus_table()
    row = q("select points from public.team_week_bonuses where league_id=? and team_id=? and round=?",
            (lid, tid, r), one=True)
    return float(row["points"] or 0) if row else 0.0

def team_score(tid, l=None, r=None):
    """Starters only; the bench never counts. With l and r: only scores already released."""
    total = 0.0
    for p in q(f"select * from players where team_id=? and {STARTER}", (tid,)):
        if l is None:
            total += gain(p)
        else:
            total += visible_score(l, p, r) or 0.0
    if l is not None and r is not None:
        total += team_bonus(l["id"], tid, r)
    return point_sum([total])

def season_totals(l, nr):
    t = defaultdict(float)
    for r in q("select player_id, sum(eff) s from pscores where player_id in "
               "(select id from players where league_id=?) group by player_id", (l["id"],)):
        t[r["player_id"]] = r["s"]
    for p in q("select * from players where league_id=?", (l["id"],)):
        if released(l, p, nr):
            t[p["id"]] += visible_score(l, p, nr) or 0.0
    return t

def point_sum(values):
    return sum(round(float(v or 0) * 10) for v in values) / 10


def standings_from(rec, games):
    for a, b, sa, sb in games:
        if b is None or a not in rec or b not in rec:
            continue
        sa, sb = point_sum([sa]), point_sum([sb])
        rec[a]["pf"] = point_sum([rec[a]["pf"], sa]); rec[a]["pa"] = point_sum([rec[a]["pa"], sb])
        rec[b]["pf"] = point_sum([rec[b]["pf"], sb]); rec[b]["pa"] = point_sum([rec[b]["pa"], sa])
        if sa > sb:
            rec[a]["w"] += 1; rec[b]["l"] += 1
        elif sa < sb:
            rec[b]["w"] += 1; rec[a]["l"] += 1
        else:
            rec[a]["t"] += 1; rec[b]["t"] += 1
    return sorted(rec.values(), key=lambda r: (-(r["w"] + r["t"] / 2), -r["pf"], r["name"].lower()))

def standings(l):
    """Regular season only (matchups 1-6): record, points for, points against."""
    rec = {t["id"]: {"id": t["id"], "name": t["name"], "w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0}
           for t in q("select id,name from teams where league_id=?", (l["id"],))}
    games = q("select * from games where league_id=? and final=1 and round<=6", (l["id"],))
    standings_from(rec, [(gm["a"], gm["b"], gm["score_a"], gm["score_b"]) for gm in games])
    ensure_progression_tables()
    for override in q("select * from public.team_record_overrides where league_id=?", (l["id"],)):
        tid = override["team_id"]
        if tid not in rec:
            continue
        record = rec[tid]
        record.update(w=override["wins"], l=override["losses"], t=override["ties"], manual_record=True)
        for gm in games:
            if gm["round"] <= override["through_round"] or gm["b"] is None or tid not in (gm["a"], gm["b"]):
                continue
            own, opp = (gm["score_a"], gm["score_b"]) if gm["a"] == tid else (gm["score_b"], gm["score_a"])
            own, opp = point_sum([own]), point_sum([opp])
            record["w" if own > opp else "l" if own < opp else "t"] += 1
    return sorted(rec.values(), key=lambda r: (-(r["w"] + r["t"] / 2), -r["pf"], r["name"].lower()))

def seeds(l):
    return [r["id"] for r in standings(l)][:4]

def winner(gm):  # "a" is the higher seed, so a tie advances the higher seed
    return gm["a"] if gm["score_a"] >= gm["score_b"] else gm["b"]

def regular_rounds(ids):
    """One full round robin in random order (circle method); odd counts get byes."""
    arr = ids[:]
    random.shuffle(arr)
    if len(arr) % 2:
        arr.append(None)
    n, rounds = len(arr), []
    for _ in range(n - 1):
        rounds.append([(arr[i], arr[n - 1 - i]) for i in range(n // 2)])
        arr = [arr[0], arr[-1]] + arr[1:-1]
    random.shuffle(rounds)
    return rounds

def six_rounds(ids):
    rounds = []
    while len(rounds) < 6:  # nobody repeats an opponent until they've faced everyone
        rounds += regular_rounds(ids)
    return rounds[:6]

# ---------- lineups ----------
def roster_size(tid):
    return q("select count(*) c from players where team_id=?", (tid,), one=True)["c"]

def bench_cap(tid):
    return BENCH_MAX + max(0, roster_size(tid) - ROSTER_MAX)  # a temporary bench slot per extra player

def lineup_for(tid, r, nr):
    """{player id: slot} for matchup r. Future matchups use a saved lineup, else the current one."""
    cur = {p["id"]: p["slot"] for p in q("select id, slot from players where team_id=?", (tid,))}
    if r is None or nr is None or r == nr:
        return cur
    saved = {x["player_id"]: x["slot"] for x in q(
        "select player_id, slot from lineups where round=? and player_id in "
        "(select id from players where team_id=?)", (r, tid))}
    return {pid: saved.get(pid) for pid in cur} if saved else cur

def apply_lineup(tid, r, nr, lineup):
    if r is None or nr is None or r == nr:
        for pid, s in lineup.items():
            ex("update players set slot=? where id=?", (s, pid))
    else:
        ex("delete from lineups where round=? and player_id in (select id from players where team_id=?)", (r, tid))
        for pid, s in lineup.items():
            ex("insert into lineups(player_id,round,slot) values(?,?,?)", (pid, r, s))

def check_slot(lineup, p, new, cap_bench):
    own = pos(p["position"]).lower()
    others = [s for pid, s in lineup.items() if pid != p["id"]]
    if new == "bench":
        return None if others.count("bench") < cap_bench else f"The bench is full ({cap_bench} players)."
    if new is None:
        return None
    if new not in CAP or (new != own and not (own == "prospect" and new == "alpha")):
        return "That player can't start in that slot."
    if others.count(new) >= CAP[new]:
        return f"Only {CAP[new]} can start in the {new.capitalize()} slot. Move someone to the bench first."
    return None

def fill_lineup(roster, lasts, fixed=None):
    """Best lineup by projection. `fixed` ({player id: slot}) stays exactly as it is."""
    out = dict(fixed or {})
    used = Counter(s for s in out.values() if s in CAP)
    bench = sum(1 for s in out.values() if s == "bench")
    rest = []
    for p in sorted((p for p in roster if p["id"] not in out), key=lambda p: (-projection(p, lasts), p["name"])):
        s = pos(p["position"]).lower()
        if used[s] < CAP[s]:
            used[s] += 1
            out[p["id"]] = s
        else:
            rest.append(p)
    if used["alpha"] < CAP["alpha"]:  # a spare Prospect may start in the Alpha slot
        for p in rest:
            if pos(p["position"]) == "Prospect":
                out[p["id"]] = "alpha"
                rest.remove(p)
                break
    for p in rest:
        out[p["id"]] = "bench" if bench < BENCH_MAX else None
        bench += out[p["id"]] == "bench"
    return out

def move_player(pid, tid):
    """Put a player on a team (or into the pool with tid=None), out of every lineup."""
    ex("update players set team_id=?, slot=null where id=?", (tid, pid))
    ex("delete from lineups where player_id=?", (pid,))

def promote_lineups(l, r):
    """When matchup r begins, apply any lineups teams saved for it in advance."""
    for t in q("select id from teams where league_id=?", (l["id"],)):
        rows = q("select player_id, slot from lineups where round=? and player_id in "
                 "(select id from players where team_id=?)", (r, t["id"]))
        if rows:
            ex("update players set slot=null where team_id=?", (t["id"],))
            for x in rows:
                ex("update players set slot=? where id=?", (x["slot"], x["player_id"]))
    ex("delete from lineups where round=? and player_id in (select id from players where league_id=?)", (r, l["id"]))

# ---------- season engine ----------
def finalize_round(l, r):
    lid = l["id"]
    if not q("select 1 from games where league_id=? and round=? and final=0", (lid, r), one=True):
        return
    ensure_team_bonus_table()
    for scheduled in q("select id from games where league_id=? and round=? and final=0 order by id", (lid, r)):
        database = db()
        gm = database.execute("select * from games where id=? and final=0 for update", (scheduled["id"],)).fetchone()
        if gm:
            database.execute("update games set score_a=?, score_b=?, final=1 where id=?",
                             (team_score(gm["a"], l, r), team_score(gm["b"], l, r) if gm["b"] else 0, gm["id"]))
        database.commit()
    apply_matchup_progression(lid, r)
    for p in q("select * from players where league_id=?", (lid,)):
        ex("insert or replace into pscores(player_id,round,raw,eff,team_id,slot) values(?,?,?,?,?,?)",
           (p["id"], r, p["perf"] or 0, gain(p), p["team_id"], p["slot"]))
    roll_players(lid, False)  # fresh Performance and Score for the next matchup
    if r == 6:
        s = seeds(l)
        for hi, lo in ((0, 3), (1, 2)):  # 1 vs 4, 2 vs 3
            ex("insert into games(league_id,round,a,b) values(?,7,?,?)", (lid, s[hi], s[lo]))
    elif r == 7:
        semis = q("select * from games where league_id=? and round=7 order by id", (lid,))
        # Preserve the original bracket's seeding even if regular-season records were corrected later.
        s = [semis[0]["a"], semis[1]["a"], semis[1]["b"], semis[0]["b"]]
        w = sorted((winner(gm) for gm in semis), key=s.index)
        ex("insert into games(league_id,round,a,b) values(?,8,?,?)", (lid, w[0], w[1]))
    if r < 8:
        promote_lineups(l, r + 1)

def make_schedule(l, start=None):
    """Draw the season: 6 random regular-season matchups, then playoffs as they come."""
    ids = [t["id"] for t in q("select id from teams where league_id=?", (l["id"],))]
    if len(ids) < 4:
        return False
    if start is None:
        today = nowt().date()
        start = max(date(today.year, 12, 1), today + timedelta(days=1))
    ex("delete from games where league_id=?", (l["id"],))
    ex("delete from pscores where player_id in (select id from players where league_id=?)", (l["id"],))
    ex("update leagues set start_date=? where id=?", (start.isoformat(), l["id"]))
    roll_players(l["id"], True)
    for r, pairs in enumerate(six_rounds(ids), 1):
        for a, b in pairs:
            if a is None:
                a, b = b, None
            ex("insert into games(league_id,round,a,b) values(?,?,?,?)", (l["id"], r, a, b))
    return True

# ---------- draft ----------
def on_clock(l):
    """(team id, pick index, round) of the next team to pick, or None. Snake order."""
    order = [int(x) for x in (l["draft_order"] or "").split(",") if x]
    if not order:
        return None
    sizes = {t: roster_size(t) for t in order}
    T = len(order)
    for n in range(l["draft_pick"], l["draft_pick"] + T * ROSTER_MAX + 1):
        rnd, i = divmod(n, T)
        t = order[i] if rnd % 2 == 0 else order[T - 1 - i]
        if sizes[t] < ROSTER_MAX:
            return t, n, rnd + 1
    return None

def auto_choice(roster, pool):
    """Best available by power, favoring positions the team still needs for its lineup."""
    have = Counter(pos(p["position"]) for p in roster)
    need = [p for p in pool if have[pos(p["position"])] < LINEUP[pos(p["position"])]]
    return max(need or pool, key=lambda p: (power_of(p), random.random()))

def start_draft(l):
    ids = [t["id"] for t in q("select id from teams where league_id=?", (l["id"],))]
    random.shuffle(ids)
    ex("update leagues set draft_state='live', draft_order=?, draft_pick=0, draft_deadline=? where id=?",
       (",".join(map(str, ids)), (nowt() + timedelta(seconds=PICK_SECONDS)).isoformat(), l["id"]))

def finish_draft(l):
    ex("update leagues set draft_state='done', draft_deadline=null where id=?", (l["id"],))
    l = q("select * from leagues where id=?", (l["id"],), one=True)
    make_schedule(l)
    lasts = lasts_map(l["id"])
    for t in q("select id from teams where league_id=?", (l["id"],)):
        roster = q("select * from players where team_id=?", (t["id"],))
        apply_lineup(t["id"], None, None, fill_lineup(roster, lasts))   # everyone starts with a lineup

def make_pick(l, tid, n, pid):
    move_player(pid, tid)
    ex("update leagues set draft_pick=?, draft_deadline=? where id=?",
       (n + 1, (nowt() + timedelta(seconds=PICK_SECONDS)).isoformat(), l["id"]))
    l = q("select * from leagues where id=?", (l["id"],), one=True)
    if not on_clock(l) or not q("select 1 from players where league_id=? and team_id is null", (l["id"],), one=True):
        finish_draft(l)

# ---------- trades ----------
def csv_ids(s):
    return [int(x) for x in (s or "").split(",") if x]

def owns(pids, tid):
    return all(q("select 1 from players where id=? and team_id=?", (i, tid), one=True) for i in pids)

def cleanup_trades(l):
    """Cancel pending trades that can't happen anymore (deadline passed, or a player moved)."""
    closed = not trades_open(l) and l["draft_state"] == "done"
    for t in q("select * from trades where league_id=? and status='pending'", (l["id"],)):
        if closed or not (owns(csv_ids(t["give"]), t["from_team"]) and owns(csv_ids(t["get"]), t["to_team"])):
            ex("update trades set status='cancelled', resolved=? where id=?", (nowt().isoformat(), t["id"]))

def tname(tid):
    t = q("select name from teams where id=?", (tid,), one=True)
    return t["name"] if t else "?"

def log_move(l, kind, team_id, other_id, detail):
    ex("insert into moves(league_id,ts,kind,team_id,other_id,detail) values(?,?,?,?,?,?)",
       (l["id"], nowt().isoformat(), kind, team_id, other_id, detail))

# ---------- the clock ----------
ADV_LOCK = threading.Lock()

def should_start_draft(l):
    n = q("select count(*) c from teams where league_id=?", (l["id"],), one=True)["c"]
    if l["draft_at"]:   # the owner scheduled it: start at that time (the season needs 4+ teams)
        return n >= 4 and nowt() >= datetime.fromisoformat(l["draft_at"])
    return n >= (l["size"] or 4)   # otherwise it starts when the league is full

def advance():
    """Everything that happens on its own: the draft starting and auto-picking, trade cleanup,
    and finalizing each matchup at 11 pm EST on its last day."""
    with ADV_LOCK:
        for l in q("select * from leagues"):
            roll_players(l["id"], True)  # anyone without values yet gets them
            l = q("select * from leagues where id=?", (l["id"],), one=True)
            if l["draft_state"] == "setup" and should_start_draft(l):
                start_draft(l)
            while True:  # auto-pick for whoever runs out of time
                l = q("select * from leagues where id=?", (l["id"],), one=True)
                if l["draft_state"] != "live" or not l["draft_deadline"] or nowt() < datetime.fromisoformat(l["draft_deadline"]):
                    break
                clock = on_clock(l)
                pool = q("select * from players where league_id=? and team_id is null", (l["id"],))
                if not clock or not pool:
                    finish_draft(l)
                    break
                pick = auto_choice(q("select * from players where team_id=?", (clock[0],)), pool)
                make_pick(l, clock[0], clock[1], pick["id"])
            l = q("select * from leagues where id=?", (l["id"],), one=True)
            cleanup_trades(l)
            while l["start_date"]:
                r = next_round(l)
                if r is None or nowt() < end_at(l, r):
                    break
                finalize_round(l, r)

@app.route("/healthz")
def healthz():
    return "ok"   # for hosts' health checks

@app.before_request
def tick():
    if request.path != "/healthz":
        ensure_progression_tables()
        advance()
        match = re.match(r"^/l/([^/]+)(?:/.*)?$", request.path)
        if request.method == "GET" and match and "/progression/" not in request.path:
            code = match.group(1)
            league_row = q("select id from leagues where code=?", (code,), one=True)
            if league_row:
                latest = q("select max(round) round from public.matchup_progression_runs where league_id=?",
                           (league_row["id"],), one=True)
                round_ = latest["round"] if latest else None
                key = f"progression_seen:{code}:{round_}" if round_ is not None else None
                if key and not session.get(key):
                    session[key] = True
                    return redirect(f"/l/{code}/progression/{round_}")

def ticker():
    while True:
        time.sleep(30)
        try:
            with app.app_context():
                advance()
        except Exception as e:  # keep the clock running
            print("ticker error:", e)

_ticker_started = False

def start_ticker():
    global _ticker_started
    if not _ticker_started:
        _ticker_started = True
        threading.Thread(target=ticker, daemon=True).start()

if os.environ.get("FANTASY_TICKER") == "1" and not os.environ.get("VERCEL"):
    # Vercel Functions are request-driven; do not start a background thread there.
    start_ticker()

# ---------- matchup views ----------
def matchup_view(l, gm):
    teams = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    r, nr, final = gm["round"], next_round(l), bool(gm["final"])
    lasts = lasts_map(l["id"])
    rank = {s: i for i, s in enumerate(CAP)}
    sides = []
    for tid, fs in ((gm["a"], gm["score_a"]), (gm["b"], gm["score_b"])):
        if tid is None:
            continue
        src, total, proj, var = [], 0.0, 0.0, 0.0
        if final:
            for p in q("select p.*, s.eff val, s.slot hist_slot from pscores s join players p on p.id=s.player_id "
                       "where s.round=? and s.team_id=? and s.slot is not null and s.slot!='bench'", (r, tid)):
                src.append((p, p["val"], None, p["hist_slot"], ""))
            total = proj = fs
        else:
            for p in q(f"select * from players where team_id=? and {STARTER}", (tid,)):
                rel = r == nr and released(l, p, r)
                pr = projection(p, lasts)
                src.append((p, visible_score(l, p, r) if rel else None, pr, p["slot"],
                            "" if rel else f"Released {fmt(release_at(l, r, p))}"))
                if rel:
                    total += visible_score(l, p, r) or 0.0
                    if r < 2 or nowt() >= release_at(l, r, p):
                        proj += gain(p)
                    else:
                        proj += max(pr, visible_score(l, p, r) or 0.0); var += range_sd(p) ** 2
                else:
                    proj += pr; var += range_sd(p) ** 2
        if not final:
            bonus = team_bonus(l["id"], tid, r)
            total += bonus
            proj += bonus
        else:
            bonus = point_sum([total, -point_sum(v for _, v, _, _, _ in src)])
        total = point_sum([total])
        proj = point_sum([proj])
        rows = [{"id": p["id"], "name": p["name"], "position": p["position"] or "Tradition",
                 "holiday": p["holiday"] or "", "proj": pr, "actual": v, "note": note,
                 "did": did(p, v) if v is not None else ""}
                for p, v, pr, slot, note in sorted(src, key=lambda x: (rank.get(x[3], 9), x[0]["name"]))]
        sides.append({"tid": tid, "team": teams.get(tid, "?"), "rows": rows, "total": total, "proj": proj, "var": var, "adjustment": point_sum([bonus])})
    if not final and len(sides) == 2:
        w = win_prob(sides[0]["proj"], sides[0]["var"], sides[1]["proj"], sides[1]["var"])
        sides[0]["win"], sides[1]["win"] = w, 1 - w
    st = day(l, r, 0)
    en = st + timedelta(days=DAYS_PER_MATCHUP - 1)
    return {"label": {7: "Matchup 7: semifinals", 8: "Matchup 8: championship"}.get(r, f"Matchup {r}"),
            "dates": f"{st:%b} {st.day} to {en:%b} {en.day}", "final": final, "sides": sides,
            "status": "final" if final else ("in progress" if r == nr else "")}

@app.route("/l/<code>/matchup")
def matchup_page(code):
    """Own matchup and released team scores around the league."""
    l = league_or_404(code)
    tid = my_team(l)
    if not tid:
        return page(MATCHUP, l, "matchup", title="Current matchup", v=None, others=[],
                    empty="Sign in to your team to see current matchups.")
    nr = next_round(l)
    games = q("select * from games where league_id=? and round=? order by id", (l["id"], nr)) if nr else []
    gm = next((g for g in games if tid in (g["a"], g["b"])), None)
    others = []
    for g in games:
        if tid in (g["a"], g["b"]):
            continue
        view = matchup_view(l, g)
        others.append({"final": view["final"], "status": view["status"], "sides": [
            {"team": side["team"], "total": side["total"]} for side in view["sides"]]})
    return page(MATCHUP, l, "matchup", title="Current matchup", v=matchup_view(l, gm) if gm else None,
                others=others, empty="No matchup is scheduled for your team right now." if nr else "No current matchup is scheduled.")

@app.route("/l/<code>/progression/<int:round_>")
def progression_page(code, round_):
    l = league_or_404(code)
    ensure_progression_tables()
    run = q("select round from public.matchup_progression_runs where league_id=? and round=?",
            (l["id"], round_), one=True)
    if not run:
        abort(404)
    rows = q("select position, upgrades, downgrades from public.matchup_progression "
             "where league_id=? and round=? order by position", (l["id"], round_))
    total_up = sum(row["upgrades"] for row in rows)
    total_down = sum(row["downgrades"] for row in rows)
    session[f"progression_seen:{code}:{round_}"] = True
    return page(PROGRESSION, l, "last", rows=rows, round_=round_,
                total_up=total_up, total_down=total_down)

@app.route("/l/<code>/last")
def last_page(code):
    """Every team's most recent finished matchup, so you can see who won and who lost."""
    l = league_or_404(code)
    r = q("select max(round) r from games where league_id=? and final=1", (l["id"],), one=True)["r"]
    names = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    games, mine, label = [], None, ""
    if r:
        label = {7: "Matchup 7: semifinals", 8: "Matchup 8: championship"}.get(r, f"Matchup {r}")
        for gm in q("select * from games where league_id=? and round=? order by id", (l["id"],  r)):
            res = "bye" if gm["b"] is None else "a" if gm["score_a"] > gm["score_b"] else "b" if gm["score_a"] < gm["score_b"] else "tie"
            games.append({"id": gm["id"], "a": names.get(gm["a"], "?"), "b": names.get(gm["b"]), "sa": gm["score_a"],
                          "sb": gm["score_b"], "res": res})
            if my_team(l) in (gm["a"], gm["b"]):
                mine = matchup_view(l, gm)
    return page(LAST, l, "last", games=games, mine=mine, label=label)

@app.route("/l/<code>/game/<int:gid>")
def game_page(code, gid):
    l = league_or_404(code)
    gm = q("select * from games where id=? and league_id=?", (gid, l["id"]), one=True) or abort(404)
    if not gm["final"] and not (my_team(l) in (gm["a"], gm["b"]) and gm["round"] == next_round(l)):
        flash("Details for a matchup are shown once it finishes. Your own current matchup is under Matchup.")
        return redirect(f"/l/{code}/matchup")
    return page(MATCHUP, l, "last" if gm["final"] else "matchup", title="Matchup", v=matchup_view(l, gm), empty="")

# ---------- my team, pool, player ----------
def trade_rows(l, mine):
    names = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    plrs = {p["id"]: p for p in q("select * from players where league_id=?", (l["id"],))}
    nm = lambda csv: ", ".join(plrs[i]["name"] for i in csv_ids(csv) if i in plrs)
    now = nowt()
    rows = []
    for t in q("select * from trades where league_id=? order by id desc", (l["id"],)):
        pending = t["status"] == "pending"
        recent = t["status"] == "accepted" and t["resolved"] and now - datetime.fromisoformat(t["resolved"]) < timedelta(hours=VETO_HOURS)
        rows.append({"id": t["id"], "frm": names.get(t["from_team"], "?"), "to": names.get(t["to_team"], "?"),
                     "give": nm(t["give"]) or "Unavailable player", "get": nm(t["get"]) or "Unavailable player", "status": t["status"], "when": stamp(t["created"]),
                     "answer": pending and mine == t["to_team"], "cancel": pending and mine == t["from_team"],
                     "veto": pending or recent, "out": pending and mine == t["from_team"],
                     "inc": pending and mine == t["to_team"]})
    return names, plrs, rows

@app.route("/l/<code>/roster")
def roster_page(code):
    l = league_or_404(code)
    teams = q("select * from teams where league_id=? order by name", (l["id"],))
    if not teams:
        return page(ROSTER, l, "roster", team=None, teams=teams)
    mine_id = my_team(l)
    tid = request.args.get("team", type=int) or mine_id or teams[0]["id"]
    team = next((t for t in teams if t["id"] == tid), teams[0])
    mine = mine_id == team["id"]
    nr, lasts = next_round(l), lasts_map(l["id"])
    avail = list(range(nr, 9)) if nr and mine else []
    r = request.args.get("round", type=int)
    r = r if r in avail else nr
    totals = season_totals(l, nr)
    lineup = lineup_for(team["id"], r, nr)
    slot_rank = {s: i for i, s in enumerate(CAP)}
    rows = []
    for p in q("select * from players where team_id=?", (team["id"],)):
        rel = r == nr and released(l, p, nr)
        rows.append({"p": p, "slot": lineup.get(p["id"]), "proj": projection(p, lasts), "rel": rel,
                     "now": visible_score(l, p, nr) if rel else None, "total": totals[p["id"]]})
    rows.sort(key=lambda x: (0 if x["slot"] in CAP else 1 if x["slot"] == "bench" else 2,
                             slot_rank.get(x["slot"], 0), x["p"]["name"]))
    counts = {n: sum(1 for x in rows if x["slot"] == n) for n in CAP}
    roster_groups = []
    for position in POSITIONS:
        members = [x for x in rows if (x["p"]["position"] or "Tradition") == position]
        if members:
            roster_groups.append({"name": position, "key": position.lower(),
                                  "rows": members,
                                  "starting": sum(1 for x in members if x["slot"] in CAP),
                                  "count": len(members)})
    proj = sum((x["now"] if x["rel"] and (nr < 2 or nowt() >= day(l, nr, 3, 18)) else max(x["proj"], x["now"] or 0) if x["rel"] else x["proj"]) for x in rows if x["slot"] in CAP)
    size = len(rows)
    pending = []
    if mine:
        _, _, trows = trade_rows(l, mine_id)
        pending = [t for t in trows if t["out"] or t["inc"]]
    return page(ROSTER, l, "roster", team=team, teams=teams, rows=rows, counts=counts, proj=proj, nr=nr, r=r,
                avail=avail, mine=mine, size=size, over=size > ROSTER_MAX, pending=pending,
                bench=sum(1 for x in rows if x["slot"] == "bench"), bench_cap=bench_cap(team["id"]),
                caps=[(k.capitalize(), k, v) for k, v in CAP.items()], roster_groups=roster_groups,
                roster_max=ROSTER_MAX)

@app.post("/l/<code>/slot/<int:pid>")
def set_slot(code, pid):
    l = league_or_404(code)
    p = q("select * from players where id=? and league_id=?", (pid, l["id"]), one=True)
    tid = my_team(l)
    if not p or not tid or p["team_id"] != tid:
        abort(403)
    nr = next_round(l)
    r = request.form.get("round", type=int) or nr
    future = nr is not None and r > nr
    default = f"/l/{code}/roster" + (f"?round={r}" if r else "")
    new = request.form.get("slot") or None
    lineup = lineup_for(tid, r if future else nr, nr)
    old = lineup.get(pid)
    size = roster_size(tid)
    if size > ROSTER_MAX and (old in CAP or new in CAP):
        flash(f"Your roster is over {ROSTER_MAX} players, so your starters are locked. Drop players to unlock them.")
        return go_next(code, default)
    if not future and released(l, p, nr) and (old in CAP or new in CAP):
        flash("Locked: this player's score for the matchup has been released.")
        return go_next(code, default)
    err = check_slot(lineup, p, new, bench_cap(tid))
    if err:
        flash(err)
        return go_next(code, default)
    lineup[pid] = new
    if future:
        apply_lineup(tid, r, nr, lineup)
    else:
        ex("update players set slot=? where id=?", (new, pid))
    return go_next(code, default)

@app.post("/l/<code>/autofill")
def autofill(code):
    l = league_or_404(code)
    tid = my_team(l)
    if not tid:
        abort(403)
    nr = next_round(l)
    r = request.form.get("round", type=int) or nr
    future = nr is not None and r > nr
    default = f"/l/{code}/roster" + (f"?round={r}" if r else "")
    if roster_size(tid) > ROSTER_MAX:
        flash(f"Your roster is over {ROSTER_MAX} players, so your starters are locked. Drop players to unlock them.")
        return go_next(code, default)
    roster = q("select * from players where team_id=?", (tid,))
    fixed = {} if future else {p["id"]: p["slot"] for p in roster if released(l, p, nr)}
    apply_lineup(tid, r if future else nr, nr, fill_lineup(roster, lasts_map(l["id"]), fixed))
    flash("Lineup filled with the highest projected players at each position.")
    return go_next(code, default)

@app.route("/l/<code>/pool")
def pool_page(code):
    l = league_or_404(code)
    nr, lasts = next_round(l), lasts_map(l["id"])
    avgs = avgs_map(l["id"])
    ranks = pos_ranks(l["id"], avgs)
    totals = season_totals(l, nr)
    names = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    text, sort = request.args.get("q", "").strip(), request.args.get("sort", "name")
    which = "all" if request.args.get("show") == "all" else "free"   # default: players without a team
    sql, args = "select * from players where league_id=?" + (" and team_id is null" if which == "free" else ""), [l["id"]]
    if text:
        sql += " and name like ?"; args.append(f"%{text}%")
    rows = []
    for p in q(sql, args):
        rel = released(l, p, nr)
        rows.append({"p": p, "proj": projection(p, lasts), "rel": rel, "now": visible_score(l, p, nr) if rel else None,
                     "total": totals[p["id"]], "avg": avgs.get(p["id"]), "rank": ranks.get(p["id"]),
                     "team": names.get(p["team_id"], "")})
    keys = {"name": lambda r: r["p"]["name"],
            "holiday": lambda r: (r["p"]["holiday"] or "~", r["p"]["name"]),
            "position": lambda r: (POSITIONS.index(pos(r["p"]["position"])), r["p"]["name"]),
            "projected": lambda r: (-r["proj"], r["p"]["name"]),
            "score": lambda r: (r["now"] is None, -(r["now"] or 0), r["p"]["name"]),
            "average": lambda r: (r["avg"] is None, -(r["avg"] or 0), r["p"]["name"]),
            "rank": lambda r: (r["rank"] is None, r["rank"][0] if r["rank"] else 0, r["p"]["name"])}
    rows.sort(key=keys.get(sort, keys["name"]))
    mine = my_team(l)
    return page(POOL, l, "pool", rows=rows, sort=sort, text=text, which=which,
                can_add=bool(mine) and l["draft_state"] == "done" and roster_size(mine) < ROSTER_MAX)

@app.route("/l/<code>/player/<int:pid>")
def player_page(code, pid):
    l = league_or_404(code)
    p = q("select * from players where id=? and league_id=?", (pid, l["id"]), one=True) or abort(404)
    nr, lasts, avgs = next_round(l), lasts_map(l["id"]), avgs_map(l["id"])
    hist = [{"round": h["round"], "score": h["eff"], "did": did(p, h["eff"])}
            for h in q("select round, eff from pscores where player_id=? order by round", (pid,))]
    rel = released(l, p, nr)
    mine = my_team(l)
    rank = pos_ranks(l["id"], avgs).get(pid)
    team = q("select * from teams where id=?", (p["team_id"],), one=True) if p["team_id"] else None
    done = l["draft_state"] == "done"
    frozen = rel and p["slot"] in CAP
    tr = trades_open(l)
    return page(PLAYER, l, "roster", p=p, hist=hist, team=team, proj=projection(p, lasts), avg=avgs.get(pid), rank=rank,
                now=visible_score(l, p, nr) if rel else None, now_did=did(p, visible_score(l, p, nr)) if rel else "",
                release=fmt(release_at(l, nr, p)) if nr else "",
                can_add=bool(mine) and done and not p["team_id"] and not rel and roster_size(mine) < ROSTER_MAX,
                can_drop=bool(mine) and done and p["team_id"] == mine and not frozen,
                drop_locked=bool(mine) and p["team_id"] == mine and frozen,
                can_away=bool(mine) and tr and p["team_id"] == mine,
                can_for=bool(mine) and tr and p["team_id"] is not None and p["team_id"] != mine)

@app.post("/l/<code>/claim/<int:pid>")
def claim(code, pid):
    l = league_or_404(code)
    tid = my_team(l)
    if not tid:
        abort(403)
    p = q("select * from players where id=? and league_id=? and team_id is null", (pid, l["id"]), one=True)
    if l["draft_state"] != "done":
        flash("Players can be added from the pool once the draft is over.")
    elif not p:
        flash("That player is already on a team.")
    elif released(l, p, next_round(l)):
        flash("Locked: this player's score for the matchup has been released.")
    elif roster_size(tid) >= ROSTER_MAX:
        flash(f"Your roster is full ({ROSTER_MAX} players). Drop someone first.")
    else:
        move_player(pid, tid)
        log_move(l, "add", tid, None, f"{tname(tid)} picked up {p['name']} from the pool")
        flash(f"{p['name']} was added to your team.")
    return go_next(code, f"/l/{code}/pool")

@app.post("/l/<code>/drop/<int:pid>")
def drop(code, pid):
    l = league_or_404(code)
    tid = my_team(l)
    p = q("select * from players where id=? and team_id=? and league_id=?", (pid, tid, l["id"]), one=True) if tid else None
    if not p:
        abort(403)
    if l["draft_state"] != "done":
        flash("You can't drop players until the draft is over.")
    elif released(l, p, next_round(l)) and p["slot"] in CAP:
        flash("Locked: this starter's score for the matchup has been released.")
    else:
        move_player(pid, None)
        log_move(l, "drop", tid, None, f"{tname(tid)} dropped {p['name']}")
        flash(f"{p['name']} was dropped.")
    return go_next(code, f"/l/{code}/roster")

@app.route("/l/<code>/playoffs")
def playoffs_page(code):
    l = league_or_404(code)
    names = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    seed = seeds(l)
    num_ = {t: i + 1 for i, t in enumerate(seed)}
    def side(gm):
        return {"id": gm["id"] if gm["final"] else None, "final": gm["final"], "a": names.get(gm["a"], "?"),
                "b": names.get(gm["b"], "?"), "sa": f"{gm['score_a']:g}" if gm["final"] else "",
                "sb": f"{gm['score_b']:g}" if gm["final"] else "", "na": num_.get(gm["a"], ""),
                "nb": num_.get(gm["b"], ""), "win": (names.get(winner(gm)) if gm["final"] else None)}
    semis = [side(g_) for g_ in q("select * from games where league_id=? and round=7 order by id", (l["id"],))]
    projected = not semis
    if projected and len(seed) >= 4:
        semis = [{"id": None, "final": 0, "a": names[seed[hi]], "b": names[seed[lo]], "sa": "", "sb": "",
                  "na": hi + 1, "nb": lo + 1, "win": None} for hi, lo in ((0, 3), (1, 2))]
    fin = q("select * from games where league_id=? and round=8", (l["id"],), one=True)
    return page(PLAYOFFS, l, "playoffs", semis=semis, final=side(fin) if fin else None, projected=projected,
                champion=side(fin)["win"] if fin and fin["final"] else None, enough=len(seed) >= 4)

# ---------- trades ----------
@app.route("/l/<code>/trades")
def trades_page(code):
    l = league_or_404(code)
    mine = my_team(l)
    names, plrs, rows = trade_rows(l, mine)
    want = request.args.getlist("get", type=int)
    with_id = request.args.get("with", type=int) or (plrs[want[0]]["team_id"] if want and want[0] in plrs else None)
    my_roster = their_roster = []
    if mine:
        my_roster = q("select * from players where team_id=? order by name", (mine,))
        if with_id in names and with_id != mine:
            their_roster = q("select * from players where team_id=? order by name", (with_id,))
    dl = trade_deadline(l)
    return page(TRADES, l, "trades", rows=rows, names=names, mine=mine, with_id=with_id, my_roster=my_roster,
                their_roster=their_roster, open=trades_open(l), pre_give=request.args.getlist("give", type=int),
                pre_get=want, warn=bool(request.args.get("warn")), deadline=fmt(dl) if dl else None,
                owner=is_owner(l), veto_hours=VETO_HOURS)

@app.post("/l/<code>/trade/propose")
def trade_propose(code):
    l = league_or_404(code)
    mine = my_team(l)
    if not mine:
        abort(403)
    to = request.form.get("to_team", type=int)
    give = list(dict.fromkeys(int(x) for x in request.form.getlist("give") if x.isdigit()))
    want = list(dict.fromkeys(int(x) for x in request.form.getlist("get") if x.isdigit()))
    if not trades_open(l):
        flash("Trades are closed (they open after the draft and end at the trade deadline).")
    elif not (give and want and to and to != mine):
        flash("Pick at least one player from each side.")
    elif not q("select id from teams where id=? and league_id=?", (to, l["id"]), one=True):
        flash("Choose a team in your league.")
    elif not owns(give, mine):
        flash("You can only trade away players who are on your team.")
    elif not owns(want, to):
        flash("You can only ask for players who are on the other team.")
    elif not request.form.get("alpha_ok") and any(
            pos(q("select position from players where id=?", (i,), one=True)["position"]) == "Alpha" for i in give):
        flash("Warning: you're trading away an Alpha. Alphas are the rarest starters, and you only get one Alpha slot. Press Send anyway to confirm.")
        qs = "&".join([f"with={to}", "warn=1"] + [f"give={i}" for i in give] + [f"get={i}" for i in want])
        return redirect(f"/l/{code}/trades?{qs}")
    else:
        ex("insert into trades(league_id,from_team,to_team,give,get,created) values(?,?,?,?,?,?)",
           (l["id"], mine, to, ",".join(map(str, give)), ",".join(map(str, want)), nowt().isoformat()))
        flash(f"Trade request sent to {tname(to)}.")
    return redirect(f"/l/{code}/trades")

@app.post("/l/<code>/trade/<int:tid>/<act>")
def trade_answer(code, tid, act):
    l = league_or_404(code)
    mine = my_team(l)
    t = q("select * from trades where id=? and league_id=? and status='pending'", (tid, l["id"]), one=True) or abort(404)
    if not mine or act not in ("accept", "decline", "cancel"):
        abort(403)
    now_s = nowt().isoformat()
    if act == "cancel" and mine == t["from_team"]:
        ex("update trades set status='cancelled', resolved=? where id=?", (now_s, tid))
        flash("Trade request cancelled.")
    elif act == "decline" and mine == t["to_team"]:
        ex("update trades set status='declined', resolved=? where id=?", (now_s, tid))
    elif act == "accept" and mine == t["to_team"]:
        give, want = csv_ids(t["give"]), csv_ids(t["get"])
        nr = next_round(l)
        frozen = [i for i in give + want if (p := q("select * from players where id=?", (i,), one=True))
                  and released(l, p, nr) and p["slot"] in CAP]
        if not trades_open(l):
            flash("The trade deadline has passed.")
        elif not (owns(give, t["from_team"]) and owns(want, t["to_team"])):
            ex("update trades set status='cancelled', resolved=? where id=?", (now_s, tid))
            flash("That trade is no longer possible because a player has moved.")
        elif frozen:
            flash("Locked: a starter in this trade has already had their score released this matchup.")
        else:
            gn = ", ".join(q("select name from players where id=?", (i,), one=True)["name"] for i in give)
            wn = ", ".join(q("select name from players where id=?", (i,), one=True)["name"] for i in want)
            for i in give:
                move_player(i, t["to_team"])
            for i in want:
                move_player(i, t["from_team"])
            ex("update trades set status='accepted', resolved=? where id=?", (now_s, tid))
            log_move(l, "trade", t["from_team"], t["to_team"],
                     f"{tname(t['from_team'])} traded {gn} to {tname(t['to_team'])} for {wn}")
            for o in q("select * from trades where league_id=? and status='pending'", (l["id"],)):
                if set(give + want) & set(csv_ids(o["give"]) + csv_ids(o["get"])):
                    ex("update trades set status='cancelled', resolved=? where id=?", (now_s, o["id"]))
            over = [tname(x) for x in (t["from_team"], t["to_team"]) if roster_size(x) > ROSTER_MAX]
            flash("Trade accepted. Traded players left their lineups, so reset them under My Team."
                  + (f" {', '.join(over)} now has extra players on a temporary bench slot, and its starters stay locked until it drops down to {ROSTER_MAX}." if over else ""))
    else:
        abort(403)
    return redirect(f"/l/{code}/trades")

@app.post("/l/<code>/trade/<int:tid>/veto")
def trade_veto(code, tid):
    """The owner's one power: veto a pending trade, or undo an accepted one within a day."""
    l = need_owner(code)
    t = q("select * from trades where id=? and league_id=?", (tid, l["id"]), one=True) or abort(404)
    now = nowt()
    if t["status"] == "pending":
        ex("update trades set status='vetoed', resolved=? where id=?", (now.isoformat(), tid))
        flash("Trade vetoed.")
    elif t["status"] == "accepted" and t["resolved"] and now - datetime.fromisoformat(t["resolved"]) < timedelta(hours=VETO_HOURS):
        give, want = csv_ids(t["give"]), csv_ids(t["get"])
        if owns(give, t["to_team"]) and owns(want, t["from_team"]):
            for i in give:
                move_player(i, t["from_team"])
            for i in want:
                move_player(i, t["to_team"])
            ex("update trades set status='vetoed', resolved=? where id=?", (now.isoformat(), tid))
            log_move(l, "veto", t["from_team"], t["to_team"],
                     f"The owner vetoed the trade between {tname(t['from_team'])} and {tname(t['to_team'])}. The players went back.")
            flash("Trade vetoed and reversed.")
        else:
            flash("That trade can't be reversed because players have moved since.")
    else:
        flash("This trade can no longer be vetoed.")
    return redirect(f"/l/{code}/trades")

# ---------- standings ----------
@app.route("/l/<code>/standings")
def standings_page(code):
    l = league_or_404(code)
    teams = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    totals = season_totals(l, next_round(l))
    mv, moves = defaultdict(int), []
    label = {"drop": "Drop", "add": "Pickup", "trade": "Trade", "veto": "Veto"}
    for m in q("select * from moves where league_id=? order by id desc", (l["id"],)):
        if m["kind"] != "veto":
            mv[m["team_id"]] += 1
            if m["other_id"]:
                mv[m["other_id"]] += 1
        detail = m["detail"] or ""
        if m["kind"] == "trade":
            # Older trade-history rows could contain a Python dict method repr
            # instead of the incoming player's name. Rebuild the description
            # from the accepted trade record, without changing stored league data.
            trade = q("select * from trades where league_id=? and status='accepted' "
                      "and resolved=? and from_team=? and to_team=? order by id desc limit 1",
                      (l["id"], m["ts"], m["team_id"], m["other_id"]), one=True)
            if trade:
                give_names = [q("select name from players where id=? and league_id=?",
                                (pid, l["id"]), one=True) for pid in csv_ids(trade["give"])]
                get_names = [q("select name from players where id=? and league_id=?",
                               (pid, l["id"]), one=True) for pid in csv_ids(trade["get"])]
                outgoing = ", ".join(p["name"] for p in give_names if p)
                incoming = ", ".join(p["name"] for p in get_names if p)
                detail = (f"{teams.get(m['team_id'], '?')} traded {outgoing} to "
                          f"{teams.get(m['other_id'], '?')} for {incoming}")
            elif "<built-in method get of dict object" in detail:
                detail = detail.split(" for <built-in method get of dict object", 1)[0] + " for the players in the trade"
        moves.append({"kind": label.get(m["kind"], m["kind"]), "detail": detail, "when": stamp(m["ts"])})
    stand = standings(l)
    for s in stand:
        s["moves"] = mv[s["id"]]
    boards = defaultdict(list)
    for p in q("select * from players where league_id=?", (l["id"],)):
        units, n = units_of(p), max(0, round(totals[p["id"]] * 10))
        for u, c in zip(units, split_units(p["id"], n, len(units))):
            boards[u].append((c, p))
    cards, seen = [], set()
    for unit in [u for _, us in UNIT_SETS for u in us] + DEFAULT_UNITS:
        if unit in seen or unit not in boards:
            continue
        seen.add(unit)
        top = sorted(boards[unit], key=lambda x: (-x[0], x[1]["name"]))[:3]
        cards.append({"unit": unit, "rows": [{"name": p["name"], "id": p["id"], "value": f"{c:,}",
                                              "team": teams.get(p["team_id"], "Pool")} for c, p in top if c > 0]})
    return page(STANDINGS, l, "standings", stand=stand, cards=cards, moves=moves, ready=bool(l["start_date"]))

# ---------- draft pages ----------
def lineup_power(players):
    """Power of a team's best possible lineup (an Alpha or a third Prospect can fill the Alpha slot)."""
    by = defaultdict(list)
    for p in players:
        by[pos(p["position"])].append(power_of(p))
    for k in by:
        by[k].sort(reverse=True)
    total = sum(sum(by[k][:LINEUP[k]]) for k in ("Support", "Worker", "Tradition", "Prospect"))
    spare = ([by["Alpha"][0]] if by["Alpha"] else []) + ([by["Prospect"][2]] if len(by["Prospect"]) > 2 else [])
    return total + max(spare, default=0), sum(sum(v) for v in by.values())

def projected_rankings(l):
    out = []
    for t in q("select * from teams where league_id=?", (l["id"],)):
        ps = q("select * from players where team_id=?", (t["id"],))
        lp, rp = lineup_power(ps)
        out.append({"name": t["name"], "lineup": lp, "roster": rp, "count": len(ps)})
    out.sort(key=lambda r: (-r["lineup"], -r["roster"], r["name"].lower()))
    return out

@app.route("/l/<code>/draft")
def draft(code):
    l = league_or_404(code)
    teams = {t["id"]: t["name"] for t in q("select * from teams where league_id=?", (l["id"],))}
    live = l["draft_state"] == "live"
    clock = on_clock(l) if live else None
    fpos, fhol, fname = request.args.get("pos", ""), request.args.get("hol", ""), request.args.get("name", "").strip()
    sql, args = "select * from players where league_id=? and team_id is null", [l["id"]]
    if fpos in POSITIONS:
        sql += " and ifnull(position,'Tradition')=?"; args.append(fpos)
    if fhol in HOLIDAYS:
        sql += " and holiday=?"; args.append(fhol)
    if fname:
        sql += " and name like ?"; args.append(f"%{fname}%")
    pool = q(sql + (" order by power desc, name" if request.args.get("sort") == "power" else " order by name"), args)
    left = max(0, int((datetime.fromisoformat(l["draft_deadline"]) - nowt()).total_seconds())) if live and l["draft_deadline"] else 0
    return page(DRAFT, l, "draft", view=request.args.get("view", "board"),
                proj=projected_rankings(l) if live else [], sort=request.args.get("sort", ""), live=live,
                pool=pool, teams=teams, sizes={t: roster_size(t) for t in teams}, positions=POSITIONS,
                holidays=HOLIDAYS, fpos=fpos, fhol=fhol, fname=fname, roster_max=ROSTER_MAX, clock=clock,
                clock_name=teams.get(clock[0]) if clock else None, left=left, pick_seconds=PICK_SECONDS,
                can_pick=bool(clock) and (my_team(l) == clock[0] or is_owner(l)),
                for_other=bool(clock) and is_owner(l) and my_team(l) != clock[0],
                draft_at=when_text(l["draft_at"]), size=l["size"] or 4, joined=len(teams),
                order=[teams.get(int(x)) for x in (l["draft_order"] or "").split(",") if x])

@app.post("/l/<code>/draft/pick/<int:pid>")
def draft_pick_route(code, pid):
    l = league_or_404(code)
    clock = on_clock(l) if l["draft_state"] == "live" else None
    if not clock:
        abort(400)
    tid, n, _ = clock
    if my_team(l) != tid and not is_owner(l):   # the owner can pick for the team on the clock
        abort(403)
    if not q("select 1 from players where id=? and league_id=? and team_id is null", (pid, l["id"]), one=True):
        flash("That player was already taken.")
    else:
        make_pick(l, tid, n, pid)
        if q("select draft_state from leagues where id=?", (l["id"],), one=True)["draft_state"] == "done":
            flash("The draft is complete. Lineups were filled in and the season is scheduled.")
    return redirect(f"/l/{code}/draft")

@app.post("/l/<code>/owner/release-schedule")
def owner_release_schedule(code):
    l = need_owner(code)
    ensure_progression_tables()
    values = []
    for holiday in HOLIDAYS:
        try:
            day_offset = int(request.form.get(f"day_{holiday}", ""))
            hour = int(request.form.get(f"hour_{holiday}", ""))
        except (TypeError, ValueError):
            flash("Choose a valid day and release hour for every holiday.")
            return redirect(f"/l/{code}")
        if not 0 <= day_offset <= 3 or not 0 <= hour <= 23:
            flash("Release days must be 1–4 and hours must be between 0 and 23.")
            return redirect(f"/l/{code}")
        values.append((l["id"], holiday, day_offset, hour))
    database = db()
    try:
        for value in values:
            database.execute(
                "insert into public.league_release_schedules(league_id,holiday,day_offset,hour) "
                "values(?,?,?,?) on conflict (league_id,holiday) do update "
                "set day_offset=excluded.day_offset, hour=excluded.hour", value)
        database.commit()
    except Exception:
        database.connection.rollback()
        raise
    flash("Score release schedule saved for this league.")
    return redirect(f"/l/{code}")

@app.post("/l/<code>/draft/schedule")
def draft_schedule(code):
    """The owner picks when the draft starts (EST). Without a time it starts when the league is full."""
    l = need_owner(code)
    if l["draft_state"] != "setup":
        flash("The draft has already started.")
    elif request.form.get("clear"):
        ex("update leagues set draft_at=null where id=?", (l["id"],))
        flash("Draft schedule cleared. It will start when the league is full.")
    else:
        try:
            when = datetime.fromisoformat(request.form.get("when", "")).replace(tzinfo=EST)
        except ValueError:
            flash("Pick a valid date and time.")
            return redirect(f"/l/{code}")
        ex("update leagues set draft_at=? where id=?", (when.isoformat(), l["id"]))
        flash(f"Draft scheduled for {when_text(when.isoformat())}. It needs at least 4 teams to start.")
    return redirect(f"/l/{code}")

@app.route("/l/<code>/owner/matchups")
def owner_matchups(code):
    l = need_owner(code)
    import secrets
    token = session.get("matchup_edit_token") or secrets.token_urlsafe(32)
    session["matchup_edit_token"] = token
    nr = next_round(l)
    names = {t["id"]: t["name"] for t in q("select id,name from teams where league_id=?", (l["id"],))}
    games = []
    for gm in q("select * from games where league_id=? and a is not null and b is not null order by round desc,id", (l["id"],)):
        if not gm["final"] and gm["round"] != nr:
            continue
        games.append(dict(gm, name_a=names[gm["a"]], name_b=names[gm["b"]],
                          current_a=gm["score_a"] if gm["final"] else team_score(gm["a"], l, nr),
                          current_b=gm["score_b"] if gm["final"] else team_score(gm["b"], l, nr)))
    return page(OWNER_MATCHUPS, l, "league", games=games, records=standings(l), token=token)


def check_matchup_edit_token():
    import hmac
    token = session.get("matchup_edit_token", "")
    if not token or not hmac.compare_digest(token, request.form.get("token", "")):
        abort(403)


@app.post("/l/<code>/owner/matchups/<int:gid>")
def owner_change_score(code, gid):
    l = need_owner(code)
    check_matchup_edit_token()
    side = request.form.get("side")
    value = request.form.get("score", type=float)
    if side not in ("a", "b") or value is None or not math.isfinite(value) or abs(value) > 10000:
        flash("Enter a valid team score between -10,000 and 10,000.")
        return redirect(f"/l/{code}/owner/matchups")
    value = point_sum([value])
    ensure_team_bonus_table()
    with ADV_LOCK:
        database = db()
        try:
            gm = database.execute("select * from games where id=? and league_id=? for update", (gid, l["id"])).fetchone()
            if not gm or gm["a"] is None or gm["b"] is None:
                abort(404)
            if not gm["final"] and gm["round"] != next_round(l):
                abort(400)
            # Once the next playoff round exists, changing its feeder would invalidate the bracket.
            if gm["final"] and gm["round"] == 7 and q("select 1 from games where league_id=? and round=8", (l["id"],), one=True):
                flash("The championship is already scheduled; semifinal scores are locked.")
            else:
                tid = gm[side]
                field = "score_a" if side == "a" else "score_b"
                old = gm[field] if gm["final"] else team_score(tid, l, gm["round"])
                delta = point_sum([value, -old])
                database.execute(
                    "insert into public.team_week_bonuses(league_id,team_id,round,points) values(?,?,?,?) "
                    "on conflict (league_id,team_id,round) do update "
                    "set points=team_week_bonuses.points + excluded.points",
                    (l["id"], tid, gm["round"], delta))
                if gm["final"]:
                    database.execute(f"update games set {field}=? where id=? and league_id=?", (value, gid, l["id"]))
                flash(f"Team score corrected to {value:g}." + (" Existing playoff pairings are unchanged." if gm["final"] else " Later player releases will still count."))
            database.commit()
        except Exception:
            database.connection.rollback()
            raise
    return redirect(f"/l/{code}/owner/matchups")


@app.post("/l/<code>/owner/records/<int:tid>")
def owner_change_record(code, tid):
    l = need_owner(code)
    check_matchup_edit_token()
    if not q("select 1 from teams where id=? and league_id=?", (tid, l["id"]), one=True):
        abort(404)
    ensure_progression_tables()
    if request.form.get("reset"):
        ex("delete from public.team_record_overrides where league_id=? and team_id=?", (l["id"], tid))
        flash("Automatic matchup record restored.")
    else:
        wins, losses, ties = (request.form.get(key, type=int) for key in ("wins", "losses", "ties"))
        complete = q("select count(*) n, coalesce(max(round),0) last_round from games where league_id=? "
                     "and final=1 and round<=6 and b is not null and (a=? or b=?)", (l["id"], tid, tid), one=True)
        if any(v is None or v < 0 or v > 6 for v in (wins, losses, ties)) or wins + losses + ties > complete["n"]:
            flash("Record totals cannot exceed the team's completed regular-season matchups.")
        else:
            ex("insert into public.team_record_overrides(league_id,team_id,through_round,wins,losses,ties) "
               "values(?,?,?,?,?,?) on conflict (league_id,team_id) do update set "
               "through_round=excluded.through_round,wins=excluded.wins,losses=excluded.losses,ties=excluded.ties",
               (l["id"], tid, complete["last_round"], wins, losses, ties))
            flash("Matchup record saved. Future finalized games still count; existing playoff pairings are unchanged.")
    return redirect(f"/l/{code}/owner/matchups")


@app.route("/l/<code>/owner/progression")
def owner_progression(code):
    l = need_owner(code)
    ensure_progression_tables()
    history = q("select * from public.player_power_history where league_id=? order by round desc, player_name", (l["id"],))
    players = q("select p.*, t.name tname from players p left join teams t on t.id=p.team_id "
                "where p.league_id=? order by p.name", (l["id"],))
    changes = defaultdict(list)
    for h in history:
        changes[h["player_id"]].append(h)
    rows = [dict(p, pw=power_of(p), changes=changes[p["id"]],
                 net=sum(h["new_power"] - h["old_power"] for h in changes[p["id"]])) for p in players]
    rows.sort(key=lambda p: (-p["net"], p["name"]))
    manual = q("select * from public.player_power_manual where league_id=? order by id desc", (l["id"],))
    import secrets
    token = session.get("power_edit_token") or secrets.token_urlsafe(32)
    session["power_edit_token"] = token
    return page(OWNER_PROGRESSION, l, "league", rows=rows, history=history, manual=manual, token=token,
                ups=sum(h["new_power"] > h["old_power"] for h in history),
                downs=sum(h["new_power"] < h["old_power"] for h in history))

@app.post("/l/<code>/owner/progression/<int:pid>")
def owner_adjust_power(code, pid):
    l = need_owner(code)
    import hmac
    token = session.get("power_edit_token", "")
    if not token or not hmac.compare_digest(token, request.form.get("token", "")):
        abort(403)
    delta = request.form.get("delta", type=int)
    expected = request.form.get("expected", type=int)
    if delta not in (-1, 1):
        abort(400)
    ensure_progression_tables()
    database = db()
    try:
        p = database.execute("select * from players where id=? and league_id=? for update", (pid, l["id"])).fetchone()
        if not p:
            abort(404)
        old = power_of(p)
        new = old + delta
        if expected != old or not 0 <= new <= 7:
            flash("Power changed or is at its limit. Review the current value.")
        else:
            database.execute("update players set power=? where id=? and league_id=?", (new, pid, l["id"]))
            database.execute("insert into public.player_power_manual(league_id,player_id,player_name,old_power,new_power,changed_at) values(?,?,?,?,?,?)",
                             (l["id"], pid, p["name"], old, new, nowt().isoformat()))
            flash(f"{p['name']}: power {old} to {new}. Current score unchanged.")
        database.commit()
    except Exception:
        database.connection.rollback()
        raise
    return redirect(f"/l/{code}/owner/progression")

@app.route("/l/<code>/values")
def values(code):
    l = need_owner(code)  # the owner can look at the hidden values
    rows = q("select p.*, t.name tname from players p left join teams t on t.id=p.team_id "
             "where p.league_id=? order by p.name", (l["id"],))
    rows = [dict(p, pw=power_of(p), plays=max(0, min(7, power_of(p) + (p["perf"] or 0)))) for p in rows]
    return page(VALUES, l, "league", rows=rows)

@app.route("/l/<code>/secret-points", methods=["GET", "POST"])
def secret_points(code):
    l = league_or_404(code)
    ensure_team_bonus_table()
    nr = next_round(l)
    if request.method == "POST":
        tid = request.form.get("team_id", type=int)
        points = request.form.get("points", type=float)
        team = q("select * from teams where id=? and league_id=?", (tid, l["id"]), one=True) if tid else None
        if not team or points is None or not math.isfinite(points) or not 0 < points <= 1000:
            flash("Choose a team and enter a positive amount up to 1,000 points.")
        elif nr is None:
            flash("There is no current matchup to add points to.")
        else:
            game = q("select id, a, b from games where league_id=? and round=? and final=0 and (a=? or b=?)",
                     (l["id"], nr, tid, tid), one=True)
            if not game or game["b"] is None:
                flash("That team has a bye this matchup.")
            else:
                points = round(points, 1)
                if points <= 0:
                    flash("Enter at least 0.1 points.")
                else:
                    db().execute(
                        "insert into public.team_week_bonuses(league_id,team_id,round,points) values(?,?,?,?) "
                        "on conflict (league_id,team_id,round) do update "
                        "set points=team_week_bonuses.points + excluded.points",
                        (l["id"], tid, nr, points))
                    db().commit()
                    flash(f"Added {points:g} points to {team['name']} for matchup {nr}.")
        return redirect(f"/l/{code}/secret-points")
    if nr is None:
        rows = []
    else:
        rows = q("select t.id,t.name,coalesce(b.points,0) points from teams t "
                 "left join public.team_week_bonuses b on b.league_id=t.league_id and b.team_id=t.id and b.round=? "
                 "where t.league_id=? order by t.name", (nr, l["id"]))
    return page(SECRET_POINTS, l, "league", rows=rows, nr=nr)

# ---------- practice draft (everyone, before the real draft) ----------
def pd_load(l, tid):
    row = q("select state from practice where league_id=? and team_id=?", (l["id"], tid), one=True)
    return json.loads(row["state"]) if row else None

def pd_save(l, tid, st):
    ex("insert or replace into practice(league_id,team_id,state) values(?,?,?)", (l["id"], tid, json.dumps(st)))

def pd_clock(st):
    T, sizes = st["T"], Counter(i for i, _ in st["picks"])
    for n in range(st["n"], st["n"] + T * ROSTER_MAX + 1):
        rnd, i = divmod(n, T)
        idx = st["order"][i] if rnd % 2 == 0 else st["order"][T - 1 - i]
        if sizes[idx] < ROSTER_MAX:
            return idx, n, rnd + 1
    return None

def pd_run(l, st, user_too=False):
    """Let the bots pick until it's your turn (or everyone's full)."""
    players = {p["id"]: p for p in q("select * from players where league_id=?", (l["id"],))}
    while True:
        c = pd_clock(st)
        taken = {pid for _, pid in st["picks"]}
        if not c or len(taken) >= len(players):
            st["done"] = True
            return
        idx, n, _ = c
        if idx == 0 and not user_too:
            return
        pool = [p for pid, p in players.items() if pid not in taken]
        pick = auto_choice([players[pid] for i, pid in st["picks"] if i == idx], pool)
        st["picks"].append([idx, pick["id"]])
        st["n"] = n + 1

@app.route("/l/<code>/practice")
def practice_page(code):
    l = league_or_404(code)
    tid = my_team(l)
    st = pd_load(l, tid) if tid else None
    players = {p["id"]: p for p in q("select * from players where league_id=?", (l["id"],))}
    text, fpos = request.args.get("name", "").strip(), request.args.get("pos", "")
    taken = {pid for _, pid in (st or {"picks": []})["picks"]}
    pool = sorted((p for pid, p in players.items() if pid not in taken
                   and (not text or text.lower() in p["name"].lower()) and (fpos not in POSITIONS or pos(p["position"]) == fpos)),
                  key=lambda p: (-power_of(p), p["name"]))[:120]
    mine = [players[pid] for i, pid in (st["picks"] if st else []) if i == 0]
    ranking = []
    if st and st.get("done"):
        for idx in range(st["T"]):
            ps = [players[pid] for i, pid in st["picks"] if i == idx]
            lp, rp = lineup_power(ps)
            ranking.append({"name": "You" if idx == 0 else f"Bot {idx}", "lineup": lp, "roster": rp})
        ranking.sort(key=lambda r: (-r["lineup"], -r["roster"]))
    clock = pd_clock(st) if st and not st.get("done") else None
    return page(PRACTICE, l, "draft", st=st, pool=pool, mine=mine, ranking=ranking, text=text, fpos=fpos,
                positions=POSITIONS, ok=l["draft_state"] == "setup" and bool(tid), your_turn=bool(clock) and clock[0] == 0,
                round_=clock[2] if clock else None, roster_max=ROSTER_MAX)

@app.post("/l/<code>/practice/<act>")
def practice_act(code, act, pid=None):
    l = league_or_404(code)
    tid = my_team(l)
    if not tid or l["draft_state"] != "setup":
        abort(403)
    if act == "start":
        T = max(4, l["size"] or 4)
        order = list(range(T)); random.shuffle(order)
        st = {"T": T, "order": order, "picks": [], "n": 0, "done": False}
        pd_run(l, st)
    elif act == "reset":
        ex("delete from practice where league_id=? and team_id=?", (l["id"], tid))
        return redirect(f"/l/{code}/practice")
    else:
        st = pd_load(l, tid) or abort(404)
        if act == "auto":
            pd_run(l, st, user_too=True)
    pd_save(l, tid, st)
    return redirect(f"/l/{code}/practice")

@app.post("/l/<code>/practice/pick/<int:pid>")
def practice_pick(code, pid):
    l = league_or_404(code)
    tid = my_team(l)
    if not tid or l["draft_state"] != "setup":
        abort(403)
    st = pd_load(l, tid) or abort(404)
    c = pd_clock(st)
    if c and c[0] == 0 and pid not in {p for _, p in st["picks"]} and q("select 1 from players where id=? and league_id=?", (pid, l["id"]), one=True):
        st["picks"].append([0, pid]); st["n"] = c[1] + 1
        pd_run(l, st)
        pd_save(l, tid, st)
    return redirect(f"/l/{code}/practice")

# ---------- practice season (owner only, never touches the real league) ----------
def simulate_season(l):
    teams = [{"id": t["id"], "name": t["name"]} for t in q("select * from teams where league_id=?", (l["id"],))]
    while len(teams) < 4:
        teams.append({"id": -(len(teams) + 1), "name": f"Practice team {len(teams) + 1}"})
    players = [dict(p) for p in q("select * from players where league_id=?", (l["id"],))]
    real = l["draft_state"] == "done"
    if not real:  # no draft yet: auto-draft every team in memory
        for p in players:
            p["team_id"] = None
        order = [t["id"] for t in teams]; random.shuffle(order)
        for n in range(len(order) * ROSTER_MAX):
            rnd, i = divmod(n, len(order))
            tid = order[i] if rnd % 2 == 0 else order[len(order) - 1 - i]
            pool = [p for p in players if p["team_id"] is None]
            if not pool:
                break
            auto_choice([p for p in players if p["team_id"] == tid], pool)["team_id"] = tid
    names = {t["id"]: t["name"] for t in teams}
    ids = [t["id"] for t in teams]
    reg = six_rounds(ids)
    rec = {t["id"]: {"id": t["id"], "name": t["name"], "w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0} for t in teams}
    lasts, rounds, champion, played = {}, [], None, []
    for r in range(1, 9):
        for p in players:
            p["score"] = roll(p)[1]
        sc = {}
        for t in teams:
            roster = [p for p in players if p["team_id"] == t["id"]]
            lineup = fill_lineup(roster, lasts)
            sc[t["id"]] = round(sum(p["score"] for p in roster if lineup[p["id"]] in CAP), 1)
        if r <= 6:
            pairs = [(a, b) if a is not None else (b, None) for a, b in reg[r - 1]]
        else:
            seed = [x["id"] for x in sorted(rec.values(), key=lambda x: (-(x["w"] + x["t"] / 2), -x["pf"], x["name"].lower()))][:4]
            pairs = [(seed[0], seed[3]), (seed[1], seed[2])] if r == 7 else [tuple(sorted(winners, key=seed.index))]
        games = []
        for a, b in pairs:
            games.append({"a": names[a], "b": names[b] if b is not None else None,
                          "sa": sc[a], "sb": sc[b] if b is not None else None})
            if r <= 6:
                played.append((a, b, sc[a], sc.get(b, 0)))
        if r <= 6:
            standings_from(rec, played[-len(pairs):])
        if r == 7:
            winners = [a if sc[a] >= sc[b] else b for a, b in pairs]
        if r == 8:
            a, b = pairs[0]
            champion = names[a if sc[a] >= sc[b] else b]
        rounds.append({"n": r, "label": {7: "Semifinals", 8: "Championship"}.get(r, f"Matchup {r}"), "games": games})
        lasts = {p["id"]: p["score"] for p in players}
        for p in players:
            p["power"] = drift(pos(p["position"]), power_of(p))
    stand = sorted(rec.values(), key=lambda x: (-(x["w"] + x["t"] / 2), -x["pf"], x["name"].lower()))
    return {"rounds": rounds, "stand": stand, "champion": champion, "real": real}

@app.post("/l/<code>/practice-season")
def practice_season(code):
    l = need_owner(code)
    if len(q("select id from teams where league_id=?", (l["id"],))) < 1:
        abort(400)
    return page(SIM, l, "league", sim=simulate_season(l))

# ---------- home, join, sign-in ----------
def top_scorers(l):
    """Top 5 players: this week's released scores, or last week's if too few are out yet."""
    nr = next_round(l) if l["start_date"] else None
    rows, label = [], ""
    if nr:
        cur = [(visible_score(l, p, nr), p) for p in q("select * from players where league_id=?", (l["id"],)) if released(l, p, nr)]
        if len(cur) >= 5:
            rows, label = cur, "This week so far"
    if not rows:
        last = q("select max(s.round) r from pscores s join players p on p.id=s.player_id where p.league_id=?",
                 (l["id"],), one=True)["r"]
        if last:
            rows = [(r["eff"], r) for r in q("select p.*, s.eff from pscores s join players p on p.id=s.player_id "
                                             "where p.league_id=? and s.round=?", (l["id"], last))]
            label = "Last week"
    rows = sorted(rows, key=lambda x: (-x[0], x[1]["name"]))[:5]
    top = max((v for v, _ in rows), default=0)
    return [{"name": p["name"], "holiday": p["holiday"] or "", "position": p["position"] or "Tradition",
             "score": v, "did": did(p, v), "pct": max(4, round(100 * v / top)) if top > 0 else 4}
            for v, p in rows], label

def dispatch_edition(l, r):
    """Persist one shared fictional scouting edition per matchup."""
    import json
    saved = q("select articles from public.dispatch_editions where league_id=? and round=?", (l["id"], r), one=True)
    if saved:
        return json.loads(saved["articles"])
    if nowt() < day(l, r, 0) or nowt() >= end_at(l, r):
        return []
    players = q("select id,name,position,holiday,team_id,perf from players where league_id=? order by id", (l["id"],))
    seen = defaultdict(int)
    for row in q("select articles from public.dispatch_editions where league_id=? and round<?", (l["id"], r)):
        for article in json.loads(row["articles"]):
            seen[article["id"]] += 1
    rng = random.Random(f"dispatch-v1:{l['id']}:{r}")
    selected = []
    for position in POSITIONS:
        group = [p for p in players if pos(p["position"]) == position]
        rng.shuffle(group)
        group.sort(key=lambda p: seen[p["id"]])
        selected.extend(group[:4])
    free = [p for p in players if p["team_id"] is None and p["id"] not in {x["id"] for x in selected}]
    rng.shuffle(free)
    free.sort(key=lambda p: seen[p["id"]])
    selected.extend(free[:4])
    rng.shuffle(selected)
    headlines = {
        1: ["A breakout brewing?", "Momentum building", "One to watch", "Promising signs", "A festive surprise?"],
        -1: ["A difficult week ahead?", "Questions over form", "Caution advised", "Pressure mounting", "A chilly outlook"],
        0: ["Mixed signals", "Steady preparations", "An uncertain outlook", "Quiet on the scouting front", "Wait and see"]
    }
    reports = {
        1: ["Scouts are optimistic about {name}'s preparations. A stronger-than-usual showing could be on the cards.",
            "Word around the winter village suggests {name} may have extra momentum this matchup.",
            "Analysts have flagged {name} as a possible breakout candidate. A power increase is not out of the question.",
            "Festive preparations seem to be going smoothly for {name}. Managers may want to keep an eye on this one."],
        -1: ["Insiders have raised questions about {name}'s recent form. Expectations may need tempering.",
             "The scouting desk is cautious about {name}. A quieter performance could be ahead.",
             "Rumors suggest {name} may struggle to find momentum this week. Nothing is certain yet.",
             "The outlook for {name} is somewhat frosty, with analysts warning of possible inconsistency."],
        0: ["Reports on {name} are mixed. The scouting desk is waiting for more evidence.",
            "{name} has kept a low profile during preparations. There is little consensus about this week's outlook.",
            "Analysts are divided on {name}'s prospects. A surprise in either direction remains possible.",
            "No clear trend has emerged for {name}. Managers should weigh the usual projections."]
    }
    articles = []
    for p in selected:
        actual = max(-1, min(1, p["perf"] or 0))
        roll_ = rng.random()
        hint = actual if roll_ < .5 else 0 if roll_ < .8 else rng.choice([v for v in (-1,0,1) if v != actual])
        articles.append(dict(id=p["id"], name=p["name"], position=pos(p["position"]), holiday=p["holiday"],
                             headline=rng.choice(headlines[hint]), body=rng.choice(reports[hint]).format(name=p["name"])))
    database = db()
    database.execute("insert into public.dispatch_editions(league_id,round,articles) values(?,?,?) on conflict (league_id,round) do nothing",
                     (l["id"], r, json.dumps(articles)))
    database.commit()
    saved = q("select articles from public.dispatch_editions where league_id=? and round=?", (l["id"], r), one=True)
    return json.loads(saved["articles"])

@app.route("/l/<code>/news")
def dispatch_page(code):
    import json
    l = league_or_404(code)
    if not who(l):
        abort(403)
    ensure_progression_tables()
    nr = next_round(l)
    if nr and l["start_date"]:
        dispatch_edition(l, nr)
    editions = q("select round,articles from public.dispatch_editions where league_id=? order by round desc", (l["id"],))
    available = [e["round"] for e in editions]
    chosen = request.args.get("week", type=int)
    chosen = chosen if chosen in available else (available[0] if available else None)
    articles = next((json.loads(e["articles"]) for e in editions if e["round"] == chosen), [])
    return page(DISPATCH, l, "news", articles=articles, editions=available, chosen=chosen)

@app.route("/")
def home():
    l = q("select * from leagues where code=?", (session.get("last", ""),), one=True)
    top, label = top_scorers(l) if l else ([], "")
    tid = my_team(l) if l else None
    board = standings(l) if tid else []
    rank, team = next(((i, row) for i, row in enumerate(board, 1) if row["id"] == tid), (None, None))
    nr = next_round(l) if team else None
    gm = q("select * from games where league_id=? and round=? and (a=? or b=?)", (l["id"], nr, tid, tid), one=True) if nr else None
    return render_template_string(HOME, top=top, label=label, secret_code=l["code"] if l else "",
                                  dashboard_team=team, dashboard_rank=rank, dashboard_count=len(board),
                                  dashboard_match=matchup_view(l, gm) if gm else None,
                                  dashboard_league=l["name"] if l else "")

@app.post("/create")
def create():
    code, name = request.form.get("code", "").strip(), request.form.get("name", "").strip()
    pin, team, tpin = request.form.get("pin", ""), request.form.get("team", "").strip(), request.form.get("team_pin", "")
    size = request.form.get("size", 4, type=int)
    if not (re.fullmatch(r"\d{6}", code) and name and team and valid_pin(pin) and valid_pin(tpin) and 4 <= size <= 12):
        flash("Enter a 6-digit league code, a league name, your team name, and 4-digit passcodes.")
        return redirect("/")
    if q("select 1 from leagues where code=?", (code,), one=True):
        flash("That league code is taken. Pick another.")
        return redirect("/")
    lid = ex("insert into leagues(code,name,owner_pin,size) values(?,?,?,?)", (code, name, generate_password_hash(pin), size))
    db().executemany("insert into players(league_id,name,holiday,position,power,unit) values(?,?,?,?,?,?)",
                     [(lid, n, h, p, pw, "|".join(units_for(n))) for h, n, p, pw in all_players()])
    db().commit()
    try:  # optional: when the draft should start (EST)
        when = datetime.fromisoformat(request.form.get("draft_at", "")).replace(tzinfo=EST)
        ex("update leagues set draft_at=? where id=?", (when.isoformat(), lid))
    except ValueError:
        pass
    tid = ex("insert into teams(league_id,name,pin) values(?,?,?)", (lid, team, generate_password_hash(tpin)))
    ex("update leagues set owner_team=? where id=?", (tid, lid))
    set_auth(code, {"role": "owner", "team_id": tid})
    flash(f"League created. Share the league code {code}. The draft starts by itself once {size} teams have joined.")
    return redirect("/")

@app.post("/go")
def go():
    code = request.form.get("code", "").strip()
    if not q("select 1 from leagues where code=?", (code,), one=True):
        flash(f"No league with code {code or '(blank)'}.")
        return redirect("/")
    return redirect(f"/l/{code}/join")

@app.route("/l/<code>/join")
def join(code):
    l = league_or_404(code)
    teams = q("select * from teams where league_id=? order by name", (l["id"],))
    return page(JOIN, l, "roster", teams=teams, size=l["size"] or 4,
                full=len(teams) >= (l["size"] or 4) or l["draft_state"] != "setup")

@app.post("/l/<code>/team/join")
def team_join(code):
    l = league_or_404(code)
    name, pin = request.form.get("name", "").strip(), request.form.get("pin", "")
    n = q("select count(*) c from teams where league_id=?", (l["id"],), one=True)["c"]
    if l["draft_state"] != "setup" or n >= (l["size"] or 4):
        flash("Teams can't be added once the league is full or the draft has started.")
        return redirect(f"/l/{code}/join")
    if not name or not valid_pin(pin):
        flash("A team needs a name and a 4-digit passcode.")
        return redirect(f"/l/{code}/join")
    tid = ex("insert into teams(league_id,name,pin) values(?,?,?)", (l["id"], name, generate_password_hash(pin)))
    set_auth(code, {"role": "team", "team_id": tid})
    flash(f"Welcome, {name}!")
    return redirect("/")

@app.route("/l/<code>/login", methods=["GET", "POST"])
def login(code):
    l = league_or_404(code)
    teams = q("select * from teams where league_id=? order by name", (l["id"],))
    pick = request.values.get("team") or request.values.get("who") or "owner"
    if request.method == "POST":
        pin = request.form.get("pin", "")
        remember = request.form.get("remember") == "1"
        if pick == "owner":
            if check_password_hash(l["owner_pin"], pin):
                set_auth(code, {"role": "owner", "team_id": l["owner_team"]})
                session.permanent = remember
                return redirect("/")
        else:
            t = q("select * from teams where id=? and league_id=?", (pick, l["id"]), one=True)
            if t and check_password_hash(t["pin"], pin):
                set_auth(code, {"role": "team", "team_id": t["id"]})
                session.permanent = remember
                return redirect("/")
        flash("Wrong passcode.")
    return page(LOGIN, l, "roster", teams=teams, pick=pick)

@app.post("/l/<code>/logout")
def logout(code):
    a = dict(session.get("auth", {}))
    a.pop(code, None)
    session["auth"] = a
    session.permanent = False
    return redirect(f"/l/{code}/join")

@app.route("/l/<code>")
def league(code):
    l = league_or_404(code)
    teams = q("select * from teams where league_id=?", (l["id"],))
    names = {t["id"]: t["name"] for t in teams}
    nr, mine = next_round(l), my_team(l)
    games = q("select * from games where league_id=? order by round, id", (l["id"],))
    labels = {7: "Matchup 7: semifinals", 8: "Matchup 8: championship"}
    tbd = {7: "Set after matchup 6: seed 1 plays seed 4, seed 2 plays seed 3.",
           8: "Set after matchup 7: the two winners play for the title."}
    rounds = []
    for r in range(1, 9):
        rows = [{"id": gm["id"], "a": names.get(gm["a"], "?"), "b": names.get(gm["b"]), "final": gm["final"],
                 "sa": gm["score_a"], "sb": gm["score_b"], "mine": mine in (gm["a"], gm["b"])}
                for gm in games if gm["round"] == r]
        dates = note = ""
        if l["start_date"]:
            st = day(l, r, 0)
            dates, note = f"{st:%b} {st.day} to {st + timedelta(days=DAYS_PER_MATCHUP - 1):%b} {(st + timedelta(days=DAYS_PER_MATCHUP - 1)).day}", f"Final {fmt(end_at(l, r))}."
        status = "final" if rows and all(x["final"] for x in rows) else ("in progress" if rows and r == nr else "")
        rounds.append({"label": labels.get(r, f"Matchup {r}"), "dates": dates, "status": status, "note": note,
                       "games": rows, "tbd": tbd.get(r, "The schedule is made automatically when the draft ends.")})
    champ = None
    done = [gm for gm in games if gm["round"] == 8 and gm["final"]]
    if done:
        champ = names.get(winner(done[0]))
    dl = trade_deadline(l)
    return page(LEAGUE, l, "league", teams=teams, rounds=rounds, champion=champ, size=l["size"] or 4,
                deadline=fmt(dl) if dl else None, draft_at=when_text(l["draft_at"]),
                draft_at_val=datetime.fromisoformat(l["draft_at"]).strftime("%Y-%m-%dT%H:%M") if l["draft_at"] else "",
                release_options=release_schedule(l), holidays=HOLIDAYS)

@app.route("/l/<code>/owner/players", methods=["GET", "POST"])
def owner_players(code):
    l = need_owner(code)
    if request.method == "POST":
        pid = request.form.get("player_id", type=int)
        position = request.form.get("position", "")
        power = request.form.get("power", type=int)
        p = q("select * from players where id=? and league_id=?", (pid, l["id"]), one=True)
        if not p:
            abort(404)
        if position not in POSITIONS or power is None or not 0 <= power <= 7:
            flash("Choose a valid position and a power level from 0 to 7.")
            return redirect(f"/l/{code}/owner/players")
        if position != pos(p["position"]):
            # Only rostered players need to be benched when their position changes.
            if p["team_id"] is not None:
                ex("update players set position=?, power=?, slot='bench' where id=?", (position, power, pid))
                ex("update lineups set slot='bench' where player_id=?", (pid,))
            else:
                # Free agents must remain unassigned; old versions incorrectly marked
                # them as bench players, which is not a team assignment.
                ex("update players set position=?, power=?, slot=null where id=?", (position, power, pid))
                ex("delete from lineups where player_id=?", (pid,))
        else:
            ex("update players set power=? where id=?", (power, pid))
        flash("Player updated: " + p["name"] + " (" + position + ", power " + str(power) + ").")
        return redirect(f"/l/{code}/owner/players")
    rows = q("select p.*, t.name tname from players p left join teams t on t.id=p.team_id where p.league_id=? order by p.name", (l["id"],))
    return page(OWNER_PLAYERS, l, "league", rows=rows, positions=POSITIONS)

@app.route("/l/<code>/owner/players/replace", methods=["POST"])
def replace_owner_player_pool(code):
    l = need_owner(code)
    if l["draft_state"] != "setup":
        flash("The player pool can only be replaced before the draft starts.")
        return redirect(f"/l/{code}/owner/players")
    # team_id is the authoritative roster assignment. A non-null slot can
    # simply be a stale/legacy bench marker on an unassigned free agent.
    assigned = q(
        "select count(*) as n from players where league_id=? and team_id is not null",
        (l["id"],), one=True)
    if assigned and assigned["n"]:
        flash(f"Player pool not changed: {assigned['n']} players are still assigned to teams.")
        return redirect(f"/l/{code}/owner/players")
    players = list(all_players())
    if len(players) != 227:
        flash(f"Player pool not changed: expected 227 players, found {len(players)}.")
        return redirect(f"/l/{code}/owner/players")
    # Delete and rebuild in one transaction so a failed insert cannot leave
    # the league with an empty or partially rebuilt player pool.
    database = db()
    try:
        database.execute("delete from players where league_id=?", (l["id"],))
        database.executemany(
            "insert into players(league_id,name,holiday,position,power,unit) values(?,?,?,?,?,?)",
            [(l["id"], name, holiday, position, power, "|".join(units_for(name)))
             for holiday, name, position, power in players])
        database.commit()
    except Exception:
        database.connection.rollback()
        raise
    flash("Player pool replaced with all 227 players from the new list.")
    return redirect(f"/l/{code}/owner/players")


# ---------- templates ----------
LAYOUT = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=theme-color content="#0C241F">
<link rel=manifest href="/static/manifest.webmanifest">
<link rel=apple-touch-icon href="/static/icon.svg">
<title>{% block title %}December Draft{% endblock %}</title>{% block head %}{% endblock %}
<style>
:root{color-scheme:light;--ink:#17251e;--field:#173f30;--chalk:#f3f3ed;--line:#dce3d9;--gold:#c9a75e;--bad:#a63a36;--cream:#fffefa;--holiday-red:#a63a36;--muted:#718077}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 10% 0%,#e7eee5,transparent 36%),linear-gradient(180deg,#f4f5ef,#f0f2ec);color:var(--ink);font:15px/1.55 Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
body:before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.18;background-image:radial-gradient(#9eae9d .7px,transparent .7px);background-size:19px 19px;mask-image:linear-gradient(to bottom,black,transparent 65%)}
header{position:sticky;top:0;z-index:20;min-height:70px;padding:13px max(20px,calc((100vw - 1120px)/2));display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;background:linear-gradient(110deg,#123c2c,#194b37 58%,#24523d);color:#fff;border-bottom:1px solid #c9a75e66;box-shadow:0 8px 28px #102e211c}
header>a{display:flex;align-items:center;gap:10px;color:#fff;text-decoration:none;font-size:1.2rem;font-weight:850;letter-spacing:-.04em}header>a:before{content:"✦";display:grid;place-items:center;width:31px;height:31px;border-radius:10px;background:#ffffff16;color:#e5ca83}header a{color:#fff}header:after{content:"";position:absolute;left:0;right:0;bottom:0;height:2px;background:linear-gradient(90deg,transparent,#e2c477,transparent)}header .muted{color:#d1e0d5!important}header button.ghost{background:#ffffff12;color:#f8f6ed;border-color:#ffffff35}
main{position:relative;z-index:1;max-width:1120px;margin:0 auto;padding:30px 24px 64px}
h1,h2,h3{line-height:1.16;letter-spacing:-.04em;color:#192b21}h1{font-size:clamp(2rem,4vw,2.8rem);font-weight:850;margin:0 0 9px}h2{font-size:1.35rem;font-weight:780;margin:0 0 12px}h3{font-size:1.03rem;font-weight:760;margin:0 0 10px}section{margin:30px 0}
a{color:#236044;text-decoration-thickness:1px;text-underline-offset:3px}a:hover{color:#a13e37}.page-intro{margin-bottom:22px}.eyebrow{display:inline-flex;align-items:center;gap:7px;color:#8b713d;font-size:.7rem;font-weight:850;letter-spacing:.16em;text-transform:uppercase;margin-bottom:9px}.eyebrow:before{content:"";width:17px;height:2px;background:var(--gold)}
.flash{background:#fff7e7;border:1px solid #ead8ae;border-left:4px solid var(--gold);border-radius:10px;padding:12px 15px;margin:0 0 18px}
.card{position:relative;background:linear-gradient(145deg,#fffefa,#fff 75%);border:1px solid var(--line);border-radius:17px;padding:20px;margin-bottom:16px;box-shadow:0 12px 32px #142d2010;transition:transform .18s,border-color .18s,box-shadow .18s}.card:hover{border-color:#c8d3c7;box-shadow:0 16px 34px #142d2015}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,290px),1fr));gap:17px;align-items:stretch}.warn{border:1px solid #e4c77e;background:linear-gradient(135deg,#fff9e9,#fffefa)}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:.92rem}th{position:sticky;top:0;background:#f1f4ee;color:#68766d;font-size:.7rem;font-weight:850;letter-spacing:.09em;text-transform:uppercase;white-space:nowrap}td,th{padding:11px 12px;border-bottom:1px solid #e8ece5;text-align:left;vertical-align:middle}table tr:last-child td{border-bottom:0}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}table tr:hover td{background:#f8faf6}
.total{font-size:clamp(1.8rem,4vw,2.5rem);font-weight:900;letter-spacing:-.06em;font-variant-numeric:tabular-nums;color:#173f30}
input,select,button{font:inherit;padding:10px 12px;border:1px solid #d8e0d6;border-radius:10px;background:#fff;color:var(--ink);min-height:42px}input,select{max-width:100%}input::placeholder{color:#9aa59c}input[name=pin],input.pin{width:5.5em;letter-spacing:.3em;text-align:center}
button,.btn{background:linear-gradient(135deg,#205b40,#153f2e);color:#fff;border:1px solid #1b5038;border-radius:10px;padding:10px 16px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;gap:7px;font:inherit;font-weight:750;min-height:42px;box-shadow:0 5px 12px #17432e1c;transition:filter .16s,transform .16s,box-shadow .16s}button:hover,.btn:hover{filter:brightness(1.08);box-shadow:0 8px 18px #17432e2b;transform:translateY(-1px);color:#fff}button.ghost,.btn.ghost{background:#fff;color:#294b38;border-color:#d6dfd4;box-shadow:none}button.danger{background:#fff7f5;color:#a63a36;border-color:#e9c5c1;box-shadow:none}
button:focus-visible,input:focus-visible,select:focus-visible,a:focus-visible{outline:3px solid #d8b96e;outline-offset:3px}form.row{display:flex;gap:9px;flex-wrap:wrap;align-items:center}.muted{color:var(--muted);font-size:.88rem}.code{font-weight:850;letter-spacing:.15em;background:#eaf0e8;padding:5px 10px;border-radius:8px;color:#244b35}.rank{font-weight:900;color:#956f2d}
.tab{display:inline-flex;align-items:center;justify-content:center;padding:8px 14px;border:1px solid #dce4d9;border-radius:999px;background:#fff;color:#405348;text-decoration:none;white-space:nowrap;font-size:.86rem;font-weight:700;transition:all .16s}.tab.on{background:#173f30;color:#fff;border-color:#173f30;box-shadow:0 4px 12px #173f3020}
nav{display:flex;gap:7px;flex-wrap:wrap;margin:0 0 22px!important;padding:7px;background:#e8eee7;border:1px solid #dce5da;border-radius:15px;width:fit-content;max-width:100%}
.scroll{overflow-x:auto;border-radius:12px}.tall{max-height:420px;overflow:auto}.pos{display:inline-flex;align-items:center;font-size:.72rem;font-weight:800;background:#edf3ec;color:#46634d;border:1px solid #e0e9df;border-radius:999px;padding:3px 9px;white-space:nowrap}.bar{height:10px;background:linear-gradient(90deg,#1c5b3e,#c8a75e);border-radius:99px}.win{color:#1d754b;font-weight:800}
.season-label{display:inline-flex;align-items:center;gap:7px;padding:6px 11px;border:1px solid #e5d2a455;border-radius:999px;background:#fffdf71a;color:#f5e9c9;font-size:.67rem;font-weight:850;letter-spacing:.13em;text-transform:uppercase;white-space:nowrap}.season-label:before{content:"✦";color:#e4c77e}
.seasonal-note{display:flex;align-items:center;gap:9px;margin:0 0 17px;padding:11px 14px;border:1px solid #e8e3d2;border-left:3px solid var(--holiday-red);border-radius:0 11px 11px 0;background:linear-gradient(100deg,#f8eee7,#f8f7f0 72%);color:#58645a;font-size:.9rem}.seasonal-note:before{content:"✧";color:var(--gold)}
.matchup-card{overflow:hidden;border:1px solid #dce4d9;border-top:3px solid #c6a45a;background:linear-gradient(145deg,#fffefa,#f1f6ef);padding:22px}.matchup-card:after{content:"DECEMBER DRAFT";position:absolute;right:14px;bottom:8px;color:#173f3008;font-size:1.25rem;font-weight:950;letter-spacing:.1em;pointer-events:none}.matchup-card h2{font-size:1.1rem;max-width:70%;margin:0}.matchup-card h2 a{text-decoration:none;color:#1a4934}.matchup-card .total{font-size:2.2rem}.scoreboard-grid{gap:12px;position:relative}.scoreboard-grid .matchup-card{min-height:150px}
.leader-row td{background:#29483c!important;color:#F7F2E8!important}.leader-row td a{color:#D8BD85!important}.top-seed{display:inline-block;margin-left:5px;padding:3px 8px;border-radius:999px;background:#f4ead1;color:#80652f;font-size:.68rem;font-weight:850}.champion-card{border:1px solid #c6a45a!important;background:linear-gradient(120deg,#fff8e5,#fffefa 65%,#edf3e9);box-shadow:0 12px 32px #b99a4a20}.champion-card h2:before{content:"✦ ";color:#b08a37}
dialog{background:#fffefa!important;border:1px solid #dce4d9!important;border-radius:18px!important}dialog::backdrop{background:#10281e99;backdrop-filter:blur(4px)}.card>.scroll{margin-top:10px}
@media(max-width:760px){header{position:relative;padding:12px 15px;min-height:62px}header>a{font-size:1.08rem}main{padding:22px 14px 48px}nav{width:100%;overflow-x:auto;flex-wrap:nowrap;padding:6px}.tab{padding:8px 12px;font-size:.82rem}.card{padding:16px;border-radius:14px}td,th{padding:9px 10px}.season-label{font-size:.6rem;padding:5px 8px}}
@media(max-width:430px){header{gap:8px}header>span{gap:6px!important}header button{padding:7px 9px;font-size:.8rem;min-height:36px}main{padding-left:11px;padding-right:11px}h1{font-size:1.9rem}.grid{grid-template-columns:minmax(0,1fr)}.matchup-card .total{font-size:1.9rem}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}*,*:before,*:after{transition:none!important;animation:none!important}}
.roster-groups{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,470px),1fr));gap:12px;margin-top:14px}.roster-group{margin:0;border:1px solid #dfe6dc;border-radius:13px;background:#fffefa;overflow:hidden}.roster-group-head{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:11px 14px;background:linear-gradient(100deg,#edf3eb,#f8f8f2);border-bottom:1px solid #e1e8de}.roster-group-head>div{display:flex;align-items:center;gap:9px}.roster-group-head h3{margin:0;font-size:.92rem}.roster-group-mark{width:9px;height:24px;border-radius:5px;background:#b89a5a}.mark-alpha{background:#b89a5a}.mark-worker{background:#47785c}.mark-support{background:#6386a0}.mark-prospect{background:#8a78a8}.mark-tradition{background:#a97865}.roster-group-count{font-size:.73rem;color:#738076;white-space:nowrap}.roster-table{font-size:.82rem}.roster-table th{font-size:.63rem;padding:7px 9px}.roster-table td{padding:7px 9px}.roster-table .roster-player{font-weight:720;min-width:105px}.roster-table .pos{font-size:.65rem;padding:2px 7px}.roster-table select{min-height:32px;padding:5px 8px;font-size:.76rem;border-radius:8px}.roster-table form{margin:0}.roster-table .muted{font-size:.68rem}@media(max-width:540px){.roster-groups{grid-template-columns:minmax(0,1fr);gap:10px}.roster-group-head{padding:9px 11px}.roster-group-count{font-size:.68rem}.roster-table{font-size:.76rem}.roster-table th,.roster-table td{padding:7px 6px}.roster-table .roster-player{min-width:90px}.roster-table select{max-width:88px;padding:4px 5px}}
/* Winter mobile presentation */
:root{--ink:#F7F2E8;--field:#18352D;--chalk:#F1E6D2;--line:#456057;--gold:#D8BD85;--cream:#F1E6D2;--muted:#b9c9bf;--holiday-red:#A83B35}
body{background:#0C241F;color:var(--ink);font-family:system-ui,-apple-system,sans-serif}body:before{background-image:radial-gradient(#d8e4e4 1px,transparent 1px);background-size:83px 97px;opacity:.15}
header{background:#0C241F;box-shadow:none;border:0;position:relative}header:after,header>a:before{display:none}header>a,h1,h2{font-family:Georgia,serif}h1,h2,h3{color:inherit}h1{font-size:2rem}main{padding-bottom:calc(110px + env(safe-area-inset-bottom));max-width:1100px}a{color:#D8BD85}.card{background:#18352D;border:1px solid #496259;color:#F7F2E8;box-shadow:none;border-radius:17px}.card:hover{box-shadow:none;border-color:#82958a}.card:before{content:"";position:absolute;top:-1px;left:-1px;right:-1px;width:auto;height:13px;border-radius:17px 17px 0 0;background: url("data:image/svg+xml,%3Csvg%20xmlns%3D'http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg'%20viewBox%3D'0%200%20360%2018'%20preserveAspectRatio%3D'none'%3E%3Cpath%20fill%3D'%23e8eef0'%20d%3D'M0%2017%20Q0%200%2017%200%20H343%20Q360%200%20360%2017%20C342%2010%20330%209%20310%2012%20S275%2017%20254%2010%20S218%205%20194%2010%20S155%2016%20132%209%20S94%205%2073%2011%20S34%2016%2017%2010%20Q7%208%200%2017Z'%2F%3E%3C%2Fsvg%3E") center top / 100% 100% no-repeat;pointer-events:none;z-index:1}.card .muted{color:#c3d0c6}.card:has(table):not(.matchup-card){background:#F1E6D2;color:#172c24;border-color:#d8cbb5}.card:has(table):not(.matchup-card) a{color:#244d3a}.card:has(table):not(.matchup-card) .muted{color:#52635a}th{background:#e5dac4;color:#52635a}td,th{border-color:#d8cdb9}table tr:hover td{background:#e9ddc7}.total{color:#F7F2E8}.card:has(table) .total{color:#173b2d}.pos{background:#dcdcc6;color:#304b3a;border:0}nav{background:#18352D;border-color:#496259}.tab{background:transparent;color:#F7F2E8;border-color:#52695e}.tab.on,.tab:hover{background:#F1E6D2;color:#142b22;border-color:#F1E6D2}button,.btn{background:#F1E6D2;color:#142b22;border-color:#D8BD85;box-shadow:none}button:hover,.btn:hover{color:#142b22;box-shadow:none}button.ghost,.btn.ghost{background:transparent;color:inherit;border-color:#819087}input,select{background:#fffaf0;color:#172c24;border-color:#b9b6a4;font-size:16px}input[type=checkbox]{min-height:0}.matchup-card{background:#18352D;border:1px solid #52695e}.matchup-card h2 a{color:#F7F2E8}.matchup-card:after{display:none}.scoreboard-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.scoreboard-grid .matchup-card{padding:15px 10px;min-height:0}.scoreboard-grid .matchup-card>div:first-child{display:block!important;text-align:center}.scoreboard-grid .matchup-card h2{max-width:none;overflow-wrap:anywhere;margin-bottom:8px}.scoreboard-grid .total{font-size:2rem}.seasonal-note{display:none}.roster-group{background:#F1E6D2;border-color:#d5c8b2}.roster-group-head{background:#e7dbc5;border-color:#d5c8b2}.roster-group-count{color:#52635a}.roster-table{width:100%}.roster-table select{font-size:16px}.flash,.warn,dialog{color:#172c24;background:#F1E6D2!important}.flash .muted,.warn .muted,dialog .muted{color:#52635a}.winter-banner{display:block;width:100%;height:auto;border-radius:16px;margin:0 0 14px}.app-bottom{position:fixed;z-index:25;bottom:0;left:0;right:0;background:#0C241F;border-top:1px solid #48645a;display:flex;justify-content:space-around;padding:10px 8px calc(10px + env(safe-area-inset-bottom));gap:4px}.app-bottom:before{content:"";position:absolute;left:0;right:0;top:-8px;height:9px;background:#dbe5e8;border-radius:70% 45% 0 0;pointer-events:none}.app-bottom a{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;min-height:48px;flex:1;color:#b8c9bf;text-decoration:none;font-size:11px}.app-bottom svg{width:23px;height:23px;stroke:currentColor;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}.app-bottom a.active{color:#D8BD85}.app-bottom a.active:after{content:"";width:22px;height:3px;border-radius:4px;background:#D8BD85}.home-shortcuts{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin:14px 0}.home-shortcuts a{border:1px solid #52695e;border-radius:14px;padding:12px;text-align:center;text-decoration:none;color:#F7F2E8;background:#18352D}.home-shortcuts a:active{transform:scale(.98)}@media(max-width:540px){main{padding:16px 12px calc(110px + env(safe-area-inset-bottom))}header{padding:10px 12px}header .season-label{display:none}.card{padding:13px}.roster-table tr{display:grid;grid-template-columns:minmax(0,1fr) repeat(3,minmax(0,42px));gap:2px;align-items:center;padding:7px 5px}.roster-table tr:first-child{display:none}.roster-table td{padding:2px 3px;border:0;min-width:0;overflow-wrap:anywhere}.roster-table td:nth-child(1){grid-column:1/3;min-width:0}.roster-table td:nth-child(2){grid-column:3/5;text-align:right}.roster-table td:nth-child(3):before{content:"Proj ";font-size:9px}.roster-table td:nth-child(4):before{content:"Week ";font-size:9px}.roster-table td:nth-child(5):before{content:"Season ";font-size:9px}.roster-table td:nth-child(6){grid-column:4;grid-row:2}.roster-table select{width:100%;max-width:none;font-size:12px;padding:3px}.roster-table tr+tr{border-top:1px solid #d8cdb9}.roster-table td.n{text-align:left}.scoreboard-grid .matchup-card .muted{font-size:11px}.card .scroll{max-width:100%}}

.winter-banner{object-fit:contain;max-height:320px;background:#0C241F}.app-bottom a{transition:color .15s,transform .15s}.app-bottom a:active{transform:scale(.94)}@media(max-width:540px){.roster-table tr{grid-template-columns:minmax(0,1fr) minmax(0,1fr) minmax(0,1fr) minmax(0,90px)}.roster-table select{min-height:36px}.scoreboard-grid .total{font-size:1.7rem}}@media(prefers-reduced-motion:reduce){.app-bottom a{transition:none}}/* Consistent forest panels and home dashboard */
.card:has(table):not(.matchup-card),.roster-group{background:#18352D;color:#F7F2E8;border-color:#496259}.card:has(table):not(.matchup-card) a{color:#D8BD85}.card:has(table):not(.matchup-card) .muted,.roster-group-count{color:#b9c9bf}.card:has(table) .total{color:#F7F2E8}.roster-group-head,th{background:#23463A;color:#DCE8DF;border-color:#496259}td,th,.roster-table tr+tr{border-color:#496259}table tr:hover td{background:#23463A}.pos{background:#294D40;color:#F1E6D2}.dashboard-heading{margin:18px 0}.dashboard-heading h1{margin:3px 0}.dashboard-card{margin:12px 0;padding:20px 16px 14px}.dashboard-title{display:flex;align-items:center;justify-content:space-between;gap:10px}.dashboard-title h2{margin:0;font-size:1.25rem}.dashboard-title a{font-size:.78rem;white-space:nowrap}.dashboard-scores{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;text-align:center;margin:14px 0}.dashboard-scores>div{display:flex;flex-direction:column;gap:5px;min-width:0}.dashboard-team{overflow-wrap:anywhere;font-weight:650}.dashboard-scores strong,.dashboard-rank strong{font-size:2.25rem;font-variant-numeric:tabular-nums;color:#F1E6D2;line-height:1.1}.dashboard-rank{display:flex;gap:16px;align-items:center;margin:18px 0 6px}.home-shortcuts a{display:flex;flex-direction:column;align-items:flex-start;gap:6px;text-align:left;min-height:96px;padding:15px}.home-shortcuts svg{width:24px;height:24px;stroke:#D8BD85;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}.home-shortcuts small{color:#b9c9bf}.dashboard-league-tools{margin:18px 0}.dashboard-league-tools summary{cursor:pointer;color:#D8BD85;padding:10px 0}#schedule{scroll-margin-top:20px}
.trade-picker{max-height:340px;overflow:auto;border:1px solid #496259;border-radius:12px;margin:8px 0}.trade-picker label{display:flex;align-items:center;gap:10px;padding:10px;border-bottom:1px solid #496259;cursor:pointer;min-height:48px}.trade-picker label:has(input:checked){background:#294D40}.trade-picker input{width:20px;height:20px;flex:none;accent-color:#D8BD85}.trade-picker small,.trade-sides small{display:block;color:#b9c9bf;font-size:.75rem}.trade-section{display:flex;justify-content:space-between;margin:18px 0 8px}.trade-offer{background:#102D25;border:1px solid #496259;border-radius:12px;padding:12px;margin:8px 0}.trade-meta,.trade-actions{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}.trade-actions{justify-content:flex-start}.trade-actions:empty{display:none}.trade-sides{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);gap:10px;align-items:center;margin:14px 0;overflow-wrap:anywhere}.trade-sides>span{color:#D8BD85}.trade-status{font-size:.75rem;border:1px solid #647c70;border-radius:20px;padding:3px 9px}.status-pending{color:#D8BD85}.status-accepted{color:#a9d7b8}.status-declined,.status-cancelled,.status-vetoed{color:#c6bdb7}.trade-actions button{min-height:42px}.trade-sides{display:flex;flex-direction:column;align-items:stretch;gap:0;overflow-wrap:normal}.trade-side{min-width:0;width:100%;padding:10px 12px;background:#18352D;border-radius:9px;box-sizing:border-box}.trade-side small{color:#D8BD85;font-weight:650;margin-bottom:5px}.trade-side b{display:block;white-space:normal;word-break:normal;overflow-wrap:break-word;line-height:1.5;font-size:.92rem}.trade-separator{display:flex;align-items:center;gap:9px;color:#D8BD85;padding:4px 8px}.trade-separator:before,.trade-separator:after{content:"";height:1px;background:#496259;flex:1}.trade-separator span{font-size:17px;line-height:1.2}.matchup-lineups{padding-top:19px}.matchup-lineups h3{margin:0 0 12px}.matchup-lineup-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0}.matchup-lineup-grid.single-side{grid-template-columns:minmax(0,1fr)}.matchup-lineup-side{min-width:0;padding:0 12px}.matchup-lineup-side:first-child{padding-left:0}.matchup-lineup-side:last-child{padding-right:0}.matchup-lineup-side+.matchup-lineup-side{border-left:1px solid #496259}.matchup-lineup-side h4{margin:0 0 8px;color:#D8BD85;overflow-wrap:break-word;min-height:2.5em}.matchup-player{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:6px;min-height:42px;padding:7px 0;border-bottom:1px solid #496259;font-size:.85rem}.matchup-player span{min-width:0;overflow-wrap:break-word}.matchup-player a{color:#F7F2E8;text-decoration:none}.matchup-player strong{font-variant-numeric:tabular-nums;white-space:nowrap;color:#D8BD85}.matchup-player strong.muted{color:#b9c9bf}.matchup-lineups>p{font-size:.75rem;margin-bottom:0}@media(max-width:540px){.matchup-lineup-side{padding:0 8px}.matchup-player{font-size:.78rem;gap:4px;min-height:48px}}/* Refined matchup presentation */
.scoreboard-grid{gap:10px;margin-bottom:16px}.scoreboard-grid .matchup-card{background:linear-gradient(155deg,#23463A,#18352D 75%);padding:20px 12px 14px;border-color:#52695e}.scoreboard-grid .matchup-card h2{font-family:system-ui,-apple-system,sans-serif;font-size:1rem;font-weight:700;min-height:2.5em;display:flex;align-items:center;justify-content:center}.scoreboard-grid .total{font-size:2.3rem;letter-spacing:-.06em;color:#F1E6D2;font-variant-numeric:tabular-nums}.scoreboard-grid .matchup-card p{margin:8px 0;font-size:.72rem;line-height:1.4}.scoreboard-grid .bar{background:#D8BD85}.matchup-lineups{padding:20px 14px 14px}.matchup-lineups h3{font-family:Georgia,serif;font-size:1.25rem;margin-bottom:15px}.matchup-lineup-side h4{font-size:.83rem;min-height:2.5em;display:flex;align-items:center;line-height:1.3;padding:0 5px}.matchup-lineup-side+.matchup-lineup-side{border-left:1px solid #496259}.matchup-player{background:#23463A;border:1px solid #36584b;border-radius:8px;margin:0 0 5px;padding:7px 6px;min-height:42px;line-height:1.25}.matchup-player a{font-weight:550}.matchup-player strong{background:#D8BD85;color:#18352D;border-radius:6px;padding:4px 5px;font-size:.76rem;min-width:25px;text-align:center}.matchup-player strong.muted{background:#18352D;color:#b9c9bf}.matchup-lineups>p{line-height:1.5;color:#b9c9bf}@media(max-width:540px){.matchup-lineups{padding:19px 9px 12px}.matchup-lineup-side{padding:0 6px}.matchup-player{padding:6px 4px;gap:4px;font-size:.78rem;min-height:48px}.matchup-player strong{padding:4px 3px;min-width:21px}.scoreboard-grid .total{font-size:2rem}}
.holiday-lights{width:100%;height:44px;margin:10px 0 12px;pointer-events:none;overflow:hidden}.holiday-lights svg{display:block;width:100%;height:100%;overflow:hidden}.winter-banner+.holiday-lights{margin-top:10px;margin-bottom:10px}@media(min-width:700px){.holiday-lights{height:48px}} .app-bottom .more-nav{appearance:none;background:none;border:0;box-shadow:none;padding:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;min-height:48px;flex:1;color:#b8c9bf;font-size:11px;font-weight:400;line-height:inherit;border-radius:0}.app-bottom .more-nav.active{color:#D8BD85}.app-bottom .more-nav.active:after{content:"";width:22px;height:3px;border-radius:4px;background:#D8BD85}body:has(.app-bottom) .legacy-tabs{display:none!important}.app-bottom>a,.app-bottom>.more-nav{min-width:0;white-space:nowrap}#more-sheet{position:fixed;inset:auto 0 0;margin:0 auto;width:min(100%,520px);max-width:100%;max-height:85dvh;overflow:auto;box-sizing:border-box;border:1px solid #496259;border-radius:24px 24px 0 0;background:#18352D;color:#F7F2E8;padding:12px 18px calc(24px + env(safe-area-inset-bottom));box-shadow:0 -12px 50px #0005}#more-sheet[open]{animation:more-rise .22s ease-out}#more-sheet::backdrop{background:#071913b3;backdrop-filter:blur(3px)}.more-handle{width:36px;height:4px;border-radius:8px;background:#789184;margin:0 auto 12px}.more-heading{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px}.more-heading h2{margin:0;font-size:1.3rem;color:#F1E6D2}.more-close{background:#294D40;color:#F1E6D2;border:0;border-radius:50%;width:36px;height:36px;padding:0;font-size:24px}.more-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.more-grid a{display:flex;align-items:center;gap:10px;min-height:58px;padding:10px;border:1px solid #496259;border-radius:12px;background:#23463A;color:#F7F2E8;text-decoration:none;font-size:.86rem;font-weight:600}.more-grid a.selected{border-color:#D8BD85;color:#D8BD85}.more-grid svg{width:23px;height:23px;flex:none;stroke:#D8BD85;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}@keyframes more-rise{from{transform:translateY(100%)}to{transform:translateY(0)}}@media(prefers-reduced-motion:reduce){ #more-sheet[open]{animation:none}}.around-league{margin:24px 0}.around-league h2{margin-bottom:4px}.around-league>p{font-size:.8rem;margin-top:0}.around-game{padding:18px 12px 13px;margin:10px 0;background:#18352D}.around-status{text-align:center;color:#b9c9bf;font-size:.72rem;margin-bottom:9px}.around-scores{display:flex;align-items:center;gap:8px;text-align:center}.around-scores>div{flex:1;min-width:0;display:flex;flex-direction:column;gap:6px}.around-scores>div>span{font-size:.85rem;overflow-wrap:anywhere;font-weight:600}.around-scores strong{font-size:1.65rem;color:#D8BD85;font-variant-numeric:tabular-nums}.around-vs{font-size:.7rem;color:#b9c9bf;font-weight:700}</style></head><body>
<header><a href="/">December Draft</a><span style="display:flex;align-items:center;gap:10px;flex-wrap:wrap"><span class=season-label>December Edition</span><button class=ghost id=install-app type=button>＋ Add to Home Screen</button>{% block nav %}{% endblock %}</span></header>
<main>{% for m in get_flashed_messages() %}<div class=flash>{{ m }}</div>{% endfor %}
{% if request.path != '/' %}<div class="holiday-lights" aria-hidden="true"><svg viewBox="0 0 360 44" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg"><path d="M0 8 Q45 30 90 8 Q135 30 180 8 Q225 30 270 8 Q315 30 360 8" fill="none" stroke="#789184" stroke-width="1.7"/>{% for x,y,c in [(15,14.11,'#E56B65'),(45,19,'#F3C76C'),(75,14.11,'#79C8A0'),(105,14.11,'#8FC9EE'),(135,19,'#E56B65'),(165,14.11,'#F3C76C'),(195,14.11,'#79C8A0'),(225,19,'#8FC9EE'),(255,14.11,'#E56B65'),(285,14.11,'#F3C76C'),(315,19,'#79C8A0'),(345,14.11,'#8FC9EE')] %}<g transform="translate({{ x }} {{ y }})"><path d="M0 0 V5" stroke="#789184" stroke-width="1.7"/><rect x="-2.5" y="4" width="5" height="5" rx="1" fill="#789184"/><ellipse cy="14" rx="4" ry="6" fill="{{ c }}" style="filter:drop-shadow(0 0 3px {{ c }})"/><ellipse cx="-1.2" cy="12" rx="1" ry="2" fill="#fff" opacity=".55"/></g>{% endfor %}</svg></div>{% endif %}
{% block body %}{% endblock %}</main>
{% set navcode = l.code if l is defined else secret_code|default('') %}{% if navcode %}<div class="app-bottom" role="navigation" aria-label="Main navigation"><a href="/" class="{{ 'active' if request.path == '/' else '' }}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10 12 3l9 7v11h-6v-7H9v7H3z"/></svg>Home</a><a href="/l/{{ navcode }}/matchup" class="{{ 'active' if tab|default('') == 'matchup' else '' }}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m4 4 16 16M20 4 4 20M4 4v5m0-5h5m11 0v5m0-5h-5"/></svg>Matchups</a><a href="/l/{{ navcode }}/roster" class="{{ 'active' if tab|default('') == 'roster' else '' }}"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="7" r="3"/><path d="M5 21v-3a7 7 0 0 1 14 0v3"/></svg>My Team</a><a href="/l/{{ navcode }}" class="{{ 'active' if tab|default('') == 'league' else '' }}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 3h8v7a4 4 0 0 1-8 0zM8 5H4v3a4 4 0 0 0 4 4m8-7h4v3a4 4 0 0 1-4 4m-4 2v6m-4 1h8"/></svg>League</a><button type="button" class="more-nav {{ 'active' if tab|default('') in ['last','pool','trades','standings','playoffs','draft','news'] else '' }}" id="more-nav" aria-haspopup="dialog" aria-controls="more-sheet" aria-expanded="false"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/></svg>More</button></div>
<dialog id="more-sheet" aria-labelledby="more-title"><div class="more-handle"></div><div class="more-heading"><h2 id="more-title">Explore the league</h2><form method="dialog"><button class="more-close" aria-label="Close menu">×</button></form></div><div class="more-grid">{% for key,label,path,shape in [('news','News','/news','M4 4h16v16H4zM7 8h10M7 12h10M7 16h6'),('last','Last matchup','/last','M3 12a9 9 0 1 0 3-7M3 4v8h8M12 7v5l3 2'),('pool','Free agents','/pool','M12 3v18M3 12h18'),('trades','Trades','/trades','M3 7h18l-4-4m4 4-4 4M21 17H3l4-4m-4 4 4 4'),('standings','Standings','/standings','M3 20V11h5v9m2 0V4h5v16m2 0v-6h4v6'),('playoffs','Playoffs','/playoffs','M8 3h8v7a4 4 0 0 1-8 0zM8 5H4v3a4 4 0 0 0 4 4m8-7h4v3a4 4 0 0 1-4 4m-4 2v6m-4 1h8'),('draft','Draft','/draft','M5 4h14v16H5zM8 8h8m-8 4h8m-8 4h5'),('schedule','Schedule','#schedule','M4 6h16v15H4zM8 3v6m8-6v6M4 11h16')] %}<a href="/l/{{ navcode }}{{ path }}" class="{{ 'selected' if tab|default('') == key else '' }}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="{{ shape }}"/></svg><span>{{ label }}</span></a>{% endfor %}</div></dialog>
<script>(()=>{const b=document.getElementById("more-nav"),d=document.getElementById("more-sheet");if(!b||!d)return;b.addEventListener("click",()=>{d.showModal();b.setAttribute("aria-expanded","true")});d.addEventListener("close",()=>{b.setAttribute("aria-expanded","false");b.focus()});d.addEventListener("click",e=>{if(e.target===d){const r=d.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)d.close()}});d.querySelectorAll("a").forEach(a=>a.addEventListener("click",()=>d.close()));})();</script>{% endif %}

<dialog id=install-help style="position:relative;max-width:390px;width:calc(100% - 32px);border:0;border-radius:12px;padding:22px;box-shadow:0 12px 45px #0005;color:var(--ink)" data-secret-code="{{ l.code if l is defined else (secret_code|default('')) }}">
  <h2 style="margin-top:0">Add December Draft</h2>
  <p>To put December Draft on your home screen:</p>
  <ol style="padding-left:22px">
    <li>Tap your browser's <b>Share</b> button (the square with an arrow).</li>
    <li>Tap <b>More</b> if it appears.</li>
    <li>Choose <b>Add to Home Screen</b>.</li>
    <li>Tap <b>Add</b> to confirm.</li>
  </ol>
  <p class=muted>If you don't see Share, open your browser's menu (⋯) and look for <b>Add to Home Screen</b> or <b>Install app</b>.</p>
  <form method=dialog style="text-align:right"><button>Got it</button></form>
  <div id=secret-tap-zone aria-hidden=true style="position:absolute;left:0;bottom:0;width:48px;height:48px;z-index:5"></div>
</dialog>
<script>
(() => {
  const button = document.getElementById("install-app");
  const dialog = document.getElementById("install-help");
  if (button && dialog) button.addEventListener("click", () => {
    if (typeof dialog.showModal === "function") dialog.showModal();
    else alert("To add December Draft: tap Share, tap More if shown, choose Add to Home Screen, then tap Add. If Share is unavailable, open your browser menu and look for Add to Home Screen or Install app.");
  });
  const secretZone = document.getElementById("secret-tap-zone");
  if (secretZone && dialog) {
    let taps = 0;
    secretZone.addEventListener("click", () => {
      taps += 1;
      if (taps >= 6) {
        const code = dialog.dataset.secretCode;
        if (code) window.location.assign("/l/" + encodeURIComponent(code) + "/secret-points");
      }
    });
  }
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => navigator.serviceWorker.register("/service-worker.js").catch(() => {}));
  }
})();
</script>
<style>
dialog[id="release-notes"]{background:#18352D!important;color:#F7F2E8!important;border:1px solid #496259!important;border-radius:17px!important;color-scheme:dark}
dialog[id="release-notes"] li,dialog[id="release-notes"] h2{color:#F7F2E8!important}
dialog[id="release-notes"] button[value="close"],dialog[id="release-notes"] button[aria-label="Close update notes"]{background:#D8BD85!important;color:#18352D!important;border:1px solid #D8BD85!important}
dialog[id="release-notes"] button[value="dismiss"]{background:#18352D!important;color:#F7F2E8!important;border:1px solid #D8BD85!important}
</style>
<dialog id="release-notes" aria-labelledby="release-title" style="width:min(92vw,420px);max-height:85vh;overflow:auto;border:1px solid #d8bd85;border-radius:18px;padding:22px;background:#18352d;color:#f7f2e8;box-shadow:0 18px 70px #0008">
<div style="display:flex;align-items:center;justify-content:space-between;gap:12px"><span style="color:#d8bd85;font-size:.75rem;letter-spacing:.12em">DECEMBER DRAFT · v1.16</span><form method="dialog" style="margin:0"><button type="submit" aria-label="Close update notes" style="padding:4px 12px">×</button></form></div>
<h2 id="release-title" style="font-family:Georgia,serif;color:#f7f2e8;margin:12px 0 6px">What's new</h2>
<ul style="padding-left:20px;margin:8px 0 20px;line-height:1.6">
<li>Weekly December Dispatch: player rumors, scouting reports and past editions.</li>
<li>New custom newspaper banner.</li>
<li>League-wide matchup scores and owner power progression controls.</li>
<li>From Week 2, scores build every 15 minutes during the live scoring window.</li>
<li>Home is now the default after signing in.</li>
</ul>
<form method="dialog" style="display:grid;gap:10px;margin:0"><button type="submit" value="close">Close</button><button type="submit" value="dismiss" style="background:transparent;color:#d8bd85;border:1px solid #d8bd85">Don't show again until next update</button></form>
</dialog>
<script>
(function(){
  const version = "1.16";
  const dialog = document.getElementById("release-notes");
  const key = "december-draft:dismissed-release";
  const visitKey = "december-draft:shown-release";
  if (!dialog || typeof dialog.showModal !== "function") return;
  let dismissed = false, shown = false;
  try { dismissed = localStorage.getItem(key) === version; } catch(e) {}
  try { shown = sessionStorage.getItem(visitKey) === version; } catch(e) {}
  if (dismissed || shown) return;
  function showNotes(){
    if (document.querySelector("dialog[open]")) return;
    dialog.showModal();
    try { sessionStorage.setItem(visitKey, version); } catch(e) {}
  }
  dialog.addEventListener("close", function(){
    if (dialog.returnValue === "dismiss") {
      try { localStorage.setItem(key, version); } catch(e) {}
    }
  });
  if (document.readyState === "complete") showNotes();
  else window.addEventListener("load", showNotes, {once:true});
})();
</script></body></html>"""

MACROS = """{% macro pl(code, id, name) %}<a href="/l/{{ code }}/player/{{ id }}">{{ name }}</a>{% endmacro %}
{% macro mview(code, v) %}{% from 'm' import pl %}
<p class=muted>{{ v.label }}, {{ v.dates }}{% if v.status %}, {{ v.status }}{% endif %}</p>
<div class="grid scoreboard-grid">{% for s in v.sides %}<div class="card matchup-card">
  <div style="display:flex;justify-content:space-between;align-items:baseline"><h2><a href="/l/{{ code }}/roster?team={{ s.tid }}">{{ s.team }}</a></h2>
    <span class=total>{{ '%.1f'|format(s.total if v.final else s.proj) }}</span></div>
  {% if s.adjustment %}<p class=muted>Team adjustment: {{ '%+.1f'|format(s.adjustment) }} points</p>{% endif %}
  {% if not v.final %}<p class=muted>Projected team score. {{ '%g'|format(s.total) }} released so far.</p>
  {% if s.win is defined %}<div style="background:var(--line);border-radius:4px;overflow:hidden"><div class=bar style="width:{{ (s.win*100)|round|int }}%;border-radius:0"></div></div>
  <p class=muted>{{ (s.win*100)|round|int }}% chance to win</p>{% endif %}{% endif %}</div>{% endfor %}</div>
<section class="card matchup-lineups"><h3>Starting lineups</h3><div class="matchup-lineup-grid{% if v.sides|length == 1 %} single-side{% endif %}">{% for s in v.sides %}<div class=matchup-lineup-side><h4>{{ s.team }}</h4>{% for r in s.rows %}<div class=matchup-player><span>{{ pl(code, r.id, r.name) }}</span><strong{% if r.actual is none %} class=muted title="Points not released yet" aria-label="Points not released yet"{% endif %}>{{ '%g'|format(r.actual) if r.actual is not none else '—' }}</strong></div>{% else %}<p class=muted>No starters set.</p>{% endfor %}</div>{% endfor %}</div><p class=muted>Released points only. A dash means points have not been released yet. Only starters count.</p></section>{% endmacro %}"""

AUTH_NAV = """{% block nav %}
{% if a %}<form method=post action="/l/{{ l.code }}/logout" style="display:inline">
 <span class=muted style="color:#cfe3d6">{{ 'Owner' if a.role=='owner' else 'Team manager' }}</span>
 <button class=ghost>Sign out</button></form>
{% else %}<a href="/l/{{ l.code }}/join" style="font-size:1rem">Sign in</a>{% endif %}{% endblock %}
"""

TABS = """<nav class="legacy-tabs" style="display:flex;gap:6px;flex-wrap:wrap;margin:0 0 16px">
{% for key, label, path in [('roster','My Team','/roster'),('matchup','Matchup','/matchup'),('last','Last matchup','/last'),('pool','Pool','/pool'),('trades','Trades','/trades'),('standings','Standings','/standings'),('playoffs','Playoffs','/playoffs'),('draft','Draft','/draft'),('league','League','')] %}<a class="tab{{ ' on' if tab==key }}" href="/l/{{ l.code }}{{ path }}">{{ label }}</a>{% endfor %}</nav>"""

DISPATCH = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<section style="background:#f1e6d2;color:#18352d;border-radius:12px;overflow:hidden;padding:0;text-align:center;border:1px solid #d8bd85">
<img src="/static/dispatch-banner.png" alt="The December Dispatch" style="display:block;width:100%;height:auto;margin:0;border-radius:0">
<div style="border-top:1px solid #c9bda5;border-bottom:1px solid #c9bda5;padding:8px 12px;letter-spacing:.06em;font-family:Georgia,serif"> {% if chosen %}Week {{ chosen }} · Scouting edition{% else %}Awaiting first edition{% endif %}</div>
<p style="font-size:.8rem;margin:0;padding:10px 16px 14px;color:#43574c">Fictional rumors and predictions. Some reports are deliberately unreliable; no outcome is guaranteed.</p>
</section>
{% if editions %}<form method=get style="margin:14px 0"><label>Edition <select name=week>{% for r in editions %}<option value="{{ r }}" {% if r==chosen %}selected{% endif %}>Week {{ r }}</option>{% endfor %}</select></label><button>Read</button></form>{% endif %}
{% for article in articles %}<article class=card style="margin:12px 0;padding:16px"><div class=muted style="font-size:.72rem;text-transform:uppercase;letter-spacing:1px">{{ article.position }} · {{ article.holiday or 'December' }}</div><h2 style="font-family:Georgia,serif;margin:8px 0">{{ article.headline }}</h2><strong>{{ article.name }}</strong><p>{{ article.body }}</p></article>
{% else %}<div class=card><p class=muted>The first edition arrives when your matchup begins.</p></div>{% endfor %}
{% endblock %}"""

HOME = """{% extends 'layout' %}{% block body %}
<img class="winter-banner" src="/static/december-banner.png" alt="December Draft winter village"><div class="holiday-lights" aria-hidden="true"><svg viewBox="0 0 360 44" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg"><path d="M0 8 Q45 30 90 8 Q135 30 180 8 Q225 30 270 8 Q315 30 360 8" fill="none" stroke="#789184" stroke-width="1.7"/>{% for x,y,c in [(15,14.11,'#E56B65'),(45,19,'#F3C76C'),(75,14.11,'#79C8A0'),(105,14.11,'#8FC9EE'),(135,19,'#E56B65'),(165,14.11,'#F3C76C'),(195,14.11,'#79C8A0'),(225,19,'#8FC9EE'),(255,14.11,'#E56B65'),(285,14.11,'#F3C76C'),(315,19,'#79C8A0'),(345,14.11,'#8FC9EE')] %}<g transform="translate({{ x }} {{ y }})"><path d="M0 0 V5" stroke="#789184" stroke-width="1.7"/><rect x="-2.5" y="4" width="5" height="5" rx="1" fill="#789184"/><ellipse cy="14" rx="4" ry="6" fill="{{ c }}" style="filter:drop-shadow(0 0 3px {{ c }})"/><ellipse cx="-1.2" cy="12" rx="1" ry="2" fill="#fff" opacity=".55"/></g>{% endfor %}</svg></div>{% if dashboard_team %}
<div class="dashboard-heading"><span class=muted>{{ dashboard_league }}</span><h1>{{ dashboard_team.name }}</h1></div>
<section class="card dashboard-card"><div class=dashboard-title><h2>Current matchup</h2><a href="/l/{{ secret_code }}/matchup">Details →</a></div>
{% if dashboard_match %}<p class=muted>{{ dashboard_match.label }} · {{ dashboard_match.dates }}</p><div class=dashboard-scores>{% for side in dashboard_match.sides %}<div><span class=dashboard-team>{{ side.team }}</span><strong>{{ '%.1f'|format(side.total) }}</strong><small class=muted>Projected {{ '%.1f'|format(side.proj) }}</small></div>{% endfor %}</div><p class=muted>Released points this matchup</p>{% else %}<p class=muted>No current matchup scheduled.</p>{% endif %}</section>
<section class="card dashboard-card"><div class=dashboard-title><h2>League standing</h2><a href="/l/{{ secret_code }}/standings">Full standings →</a></div><div class=dashboard-rank><strong>#{{ dashboard_rank }}</strong><div><b>of {{ dashboard_count }} teams</b><div class=muted>{{ dashboard_team.w }}–{{ dashboard_team.l }}{% if dashboard_team.t %}–{{ dashboard_team.t }}{% endif %} record · {{ '%.1f'|format(dashboard_team.pf) }} points for</div></div></div></section>
<a href="/l/{{ secret_code }}/news" class="card" style="display:block;text-decoration:none;margin:12px 0;padding:16px"><span class=muted style="font-size:.72rem;letter-spacing:1px">WEEKLY SCOUTING EDITION</span><h2 style="font-family:Georgia,serif;margin:6px 0">The December Dispatch</h2><p class=muted style="margin:0">Player rumors, breakout candidates and scouting reports →</p></a>
<div class=home-shortcuts>{% for title,subtitle,path,shape in [('Leaderboard','League rankings','/standings','M4 20V10h4v10m2 0V4h4v16m2 0v-7h4v7'),('Trades','Manage offers','/trades','M3 7h17l-4-4m4 4-4 4M21 17H4l4-4m-4 4 4 4'),('Free Agents','Explore player pool','/pool','M12 5v14M5 12h14'),('Schedule','Upcoming matchups','#schedule','M4 6h16v15H4zM8 3v6m8-6v6M4 11h16')] %}<a href="/l/{{ secret_code }}{{ path }}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="{{ shape }}"/></svg><b>{{ title }}</b><small>{{ subtitle }}</small></a>{% endfor %}</div>
<details class=dashboard-league-tools><summary>Join or create another league</summary>
{% endif %}
<div class=grid>
<form class=card method=post action=/create>
  <h2>Create a league</h2>
  <p class=muted>Pick a 6-digit league code. Everyone you invite types it to join. Everything else runs by itself.</p>
  <p><input name=code placeholder="League code (6 digits)" inputmode=numeric pattern="\\d{6}" maxlength=6 required aria-label="League code"></p>
  <p><input name=name placeholder="League name" required maxlength=60></p>
  <p class=row><label>Teams in the league <select name=size>{% for n in range(4, 13) %}<option>{{ n }}</option>{% endfor %}</select></label></p>
  <p class=muted style="margin-bottom:4px">Draft start (EST), optional. Leave it blank and the draft starts as soon as the league is full.</p>
  <p><input type=datetime-local name=draft_at aria-label="Draft start time"></p>
  <p class=muted style="margin-bottom:4px">Owner passcode (4 digits)</p>
  <p><input name=pin placeholder="0000" inputmode=numeric pattern="\\d{4}" maxlength=4 required aria-label="Owner passcode"></p>
  <p class=muted style="margin-bottom:4px">Your team gets created for you</p>
  <p class=row><input name=team placeholder="Team name" required maxlength=40>
  <input class=pin name=team_pin placeholder="0000" inputmode=numeric pattern="\\d{4}" maxlength=4 required aria-label="Team passcode"></p>
  <button>Create league</button>
</form>
<form class=card method=post action=/go>
  <h2>Join a league</h2>
  <p class=muted>Type the league code. Then pick your team and enter its 4-digit passcode, or add a new team.</p>
  <p class=row><input name=code placeholder="League code" inputmode=numeric pattern="\\d{6}" maxlength=6 required aria-label="League code">
  <button>Join league</button></p>
</form></div>{% if dashboard_team %}</details>{% endif %}
<section style="margin-top:24px"><h2>Top scorers</h2>
{% if top %}<div class=card><p class=muted>{{ label }}</p>
{% for r in top %}<div style="margin:0 0 10px"><div style="display:flex;justify-content:space-between;gap:8px"><b>{{ r.name }}</b><b>{{ '%g'|format(r.score) }}</b></div>
<div class=bar style="width:{{ r.pct }}%"></div><div class=muted>{{ r.position }}, {{ r.holiday }}: {{ r.did }}</div></div>{% endfor %}</div>
{% else %}<p class=muted>Open or create a league to see its top 5 scorers here.</p>{% endif %}</section>
{% endblock %}"""

JOIN = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>{{ l.name }}</h1><p class=muted>League code <span class=code>{{ l.code }}</span>. {{ teams|length }} of {{ size }} teams have joined.</p>
{% include 'tabs' %}
<div class=grid>
<div class=card><h2>Sign in to your team</h2><p class=muted>Pick your team, then enter its passcode.</p>
 {% for t in teams %}<p><a class=tab href="/l/{{ l.code }}/login?team={{ t.id }}">{{ t.name }}</a></p>{% else %}<p class=muted>No teams yet.</p>{% endfor %}
 <p class=muted><a href="/l/{{ l.code }}/login?team=owner">League owner sign-in</a></p></div>
<div class=card><h2>Add a team</h2>
{% if not full %}<form method=post action="/l/{{ l.code }}/team/join">
  <p><input name=name placeholder="Team name" required maxlength=40></p>
  <p class=row><input class=pin name=pin placeholder="0000" inputmode=numeric pattern="\\d{4}" maxlength=4 required aria-label="Team passcode"><button>Add team</button></p>
  <p class=muted>Your 4-digit passcode signs you back in later. The draft starts by itself when the league is full.</p></form>
{% else %}<p class=muted>The league is full or the draft has started, so no more teams can be added.</p>{% endif %}</div>
</div>{% endblock %}"""

LOGIN = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<form class=card method=post style="max-width:420px">
  <h1>Sign in</h1>
  <p><select name=team aria-label="Who are you?">
    <option value=owner {{ 'selected' if pick=='owner' }}>League owner</option>
    {% for t in teams %}<option value="{{ t.id }}" {{ 'selected' if pick==t.id|string }}>{{ t.name }}</option>{% endfor %}
  </select></p>
  <p class=row><input name=pin placeholder="0000" inputmode=numeric pattern="\\d{4}" maxlength=4 required autofocus aria-label="4-digit passcode">
  <button>Sign in</button></p>
  <label style="display:flex;align-items:center;gap:8px;font-size:14px"><input type=checkbox name=remember value=1> Stay logged in on this device for 30 days</label>
</form>{% endblock %}"""

ROSTER = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}{% from 'm' import pl %}
<h1>My Team</h1>{% include 'tabs' %}
{% if not team %}<p class=muted>No teams yet. <a href="/l/{{ l.code }}/join">Add one</a>.</p>{% else %}
<form class=row method=get style="margin-bottom:12px"><select name=team onchange="this.form.submit()" aria-label="Team">
  {% for t in teams %}<option value="{{ t.id }}" {{ 'selected' if t.id==team.id }}>{{ t.name }}</option>{% endfor %}</select><noscript><button>Show</button></noscript></form>
{% if mine and pending %}<div class="card warn"><h3>Pending moves</h3>
{% for t in pending %}<div style="padding:6px 0;border-bottom:1px solid var(--line)">
  {% if t.out %}<b>Outgoing:</b> you give {{ t.give }} to <b>{{ t.to }}</b> for {{ t['get'] }}
    <form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/cancel" style="display:inline"><button class=ghost>Cancel</button></form>
  {% else %}<b>Incoming:</b> <b>{{ t.frm }}</b> gives {{ t.give }} for your {{ t['get'] }}
    <form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/accept" style="display:inline"><button>Accept</button></form>
    <form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/decline" style="display:inline"><button class=danger>Decline</button></form>{% endif %}</div>{% endfor %}</div>{% endif %}
{% if over and mine %}<div class="card warn"><b>Your roster has {{ size }} players, over the {{ roster_max }} limit.</b> The extra players sit on a temporary bench slot, and your starters are locked until you drop down to {{ roster_max }}.</div>{% endif %}
{% if avail %}<p style="display:flex;gap:6px;flex-wrap:wrap">{% for n in avail %}<a class="tab{{ ' on' if n==r }}" href="/l/{{ l.code }}/roster?team={{ team.id }}&round={{ n }}">Matchup {{ n }}{{ ' (now)' if n==nr }}</a>{% endfor %}</p>{% endif %}
<div class=card>
  <div style="display:flex;justify-content:space-between;align-items:baseline"><h2>{{ team.name }}</h2>
    <span><span class=total>{{ '%.1f'|format(proj) }}</span> <span class=muted>projected{{ ' for matchup %d'|format(r) if r }}</span></span></div>
  <p class=muted>Starting: {% for n, k, cap in caps %}{{ n }} {{ counts[k] }}/{{ cap }}{{ ', ' if not loop.last }}{% endfor %}. Bench {{ bench }}/{{ bench_cap }}. Roster {{ size }}/{{ roster_max }}.
  {% if mine %}<form method=post action="/l/{{ l.code }}/autofill" style="display:inline"><input type=hidden name=round value="{{ r or '' }}"><button class=ghost>Auto-fill lineup</button></form>{% endif %}</p>
  <div class="roster-groups">
  {% for group in roster_groups %}<section class="roster-group">
    <div class="roster-group-head"><div><span class="roster-group-mark mark-{{ group.key }}"></span><h3>{{ group.name }}s</h3></div>
      <span class="roster-group-count">{{ group.starting }} starting · {{ group.count }} total</span></div>
    <div class=scroll><table class=roster-table>
      <tr><th>Player</th><th>Holiday</th><th class=n>Proj.</th><th class=n>Week</th><th class=n>Season</th><th>Lineup</th></tr>
      {% for x in group.rows %}{% set p = x.p %}{% set own = (p.position or 'Tradition')|lower %}<tr>
        <td class=roster-player>{{ pl(l.code, p.id, p.name) }}</td>
        <td><span class=pos>{{ p.holiday or '' }}</span></td>
        <td class=n>{{ '%.1f'|format(x.proj) }}</td><td class=n>{{ '%g'|format(x.now) if x.now is not none else '—' }}</td>
        <td class=n>{{ '%g'|format(x.total) }}</td>
        <td>{% if mine %}<form method=post action="/l/{{ l.code }}/slot/{{ p.id }}"><input type=hidden name=round value="{{ r or '' }}">
          <select name=slot onchange="this.form.submit()" aria-label="Lineup slot">
          <option value="">Out</option><option value=bench {{ 'selected' if x.slot=='bench' }}>Bench</option>
          <option value="{{ own }}" {{ 'selected' if x.slot==own }}>Starter</option>
          {% if own=='prospect' %}<option value=alpha {{ 'selected' if x.slot=='alpha' }}>Alpha slot</option>{% endif %}</select></form>
          {% if x.rel %}<span class=muted>Released</span>{% endif %}
        {% else %}{{ 'Bench' if x.slot=='bench' else ('Starter' if x.slot else 'Out') }}{% endif %}</td>
      </tr>{% endfor %}
    </table></div>
  </section>{% endfor %}
  </div>
  <p class=muted>Click a player to drop or trade them. {% if mine %}Use the Matchup tabs to set lineups for upcoming weeks. {% endif %}Once a player's score is released for the current matchup, they can't move in or out of its starting lineup.</p></div>
{% endif %}{% endblock %}"""

MATCHUP = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}{% from 'm' import mview %}
<h1>{{ title }}</h1><div class=seasonal-note>The race to the playoffs is heating up.</div>{% include 'tabs' %}
{% if not v %}<p class=muted>{{ empty }}</p>{% else %}{{ mview(l.code, v) }}{% endif %}
{% if others %}<section class="around-league"><h2>Around the League</h2><p class=muted>Released points · Current matchup</p>{% for g in others %}<article class="card around-game"><div class="around-status">{{ 'Final' if g.final else 'In progress' if g.status else 'Scheduled' }}</div><div class="around-scores">{% for side in g.sides %}{% if not loop.first %}<span class="around-vs">VS</span>{% endif %}<div><span>{{ side.team }}</span><strong>{{ '%.1f'|format(side.total) }}</strong></div>{% endfor %}{% if g.sides|length == 1 %}<span class="around-vs">BYE</span>{% endif %}</div></article>{% endfor %}</section>{% endif %}{% endblock %}"""

LAST = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}{% from 'm' import mview %}
<h1>Last matchup</h1>{% include 'tabs' %}
{% if not games %}<p class=muted>No matchup has finished yet.</p>{% else %}
<p class=muted>{{ label }}: every team's result.</p>
<div class=grid>{% for g in games %}<div class=card>
  {% for side, sc, mark in [(g.a, g.sa, 'a'), (g.b, g.sb, 'b')] if side %}<div style="display:flex;justify-content:space-between;gap:8px;padding:2px 0" {% if g.res==mark %}class=win{% endif %}>
    <span>{{ side }} {% if g.res==mark %}<span class=pos>Won</span>{% elif g.res in ('a','b') %}<span class=pos>Lost</span>{% elif g.res=='tie' %}<span class=pos>Tied</span>{% endif %}</span><b>{{ '%g'|format(sc) }}</b></div>{% endfor %}
  {% if g.res=='bye' %}<p class=muted>Bye week</p>{% else %}<p class=muted><a href="/l/{{ l.code }}/game/{{ g.id }}">Matchup details</a></p>{% endif %}</div>{% endfor %}</div>
{% if mine %}<h2 style="margin-top:20px">Your matchup</h2>{{ mview(l.code, mine) }}{% endif %}{% endif %}{% endblock %}"""

POOL = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}{% from 'm' import pl %}
<h1>Player pool</h1>{% include 'tabs' %}
<form class=row method=get style="margin-bottom:12px">
  <select name=show aria-label="Which players"><option value=free {{ 'selected' if which=='free' }}>Players without a team</option><option value=all {{ 'selected' if which=='all' }}>All players</option></select>
  <input name=q value="{{ text }}" placeholder="Search name" aria-label="Search name">
  <select name=sort aria-label="Sort by">{% for k, label in [('name','Name'),('holiday','Holiday'),('position','Position'),('projected','Projected score'),('score','Actual score'),('average','Average score'),('rank','Position rank')] %}<option value="{{ k }}" {{ 'selected' if sort==k }}>Sort by {{ label|lower }}</option>{% endfor %}</select>
  <button class=ghost>Apply</button></form>
<div class="card scroll"><table>
<tr><th>Player</th><th>Holiday</th><th>Position</th>{% if which=='all' %}<th>Team</th>{% endif %}<th class=n>Projected</th><th class=n>Actual</th><th class=n>Average</th><th class=n>Pos rank</th><th></th></tr>
{% for r in rows %}<tr><td>{{ pl(l.code, r.p.id, r.p.name) }}</td><td><span class=pos>{{ r.p.holiday or '' }}</span></td><td><span class=pos>{{ r.p.position or 'Tradition' }}</span></td>
  {% if which=='all' %}<td>{{ r.team or 'Pool' }}</td>{% endif %}
  <td class=n>{{ '%.1f'|format(r.proj) }}</td><td class=n>{{ '%g'|format(r.now) if r.now is not none else '' }}</td>
  <td class=n>{{ '%.1f'|format(r.avg) if r.avg is not none else '' }}</td><td class=n>{{ r.rank[0] ~ ' of ' ~ r.rank[1] if r.rank else '' }}</td>
  <td class=n>{% if not r.p.team_id %}{% if can_add and not r.rel %}<form method=post action="/l/{{ l.code }}/claim/{{ r.p.id }}"><input type=hidden name=next value="/l/{{ l.code }}/pool"><button>Add</button></form>{% elif r.rel %}<span class=muted>Locked</span>{% endif %}{% endif %}</td></tr>
{% else %}<tr><td class=muted>No players match.</td></tr>{% endfor %}
</table><p class=muted>Actual shows once a player's score has been released for the current matchup. A released player can't be added until the next matchup. Average and position rank use finished matchups.</p></div>{% endblock %}"""

PLAYER = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>{{ p.name }}</h1>{% include 'tabs' %}
<div class=card>
  <p><span class=pos>{{ p.position or 'Tradition' }}</span> <span class=pos>{{ p.holiday or 'No holiday' }}</span>
  {% if team %}<a href="/l/{{ l.code }}/roster?team={{ team.id }}">{{ team.name }}</a>{% else %}<span class=muted>In the pool</span>{% endif %}</p>
  <p><b>Projected next score:</b> {{ '%.1f'|format(proj) }} &nbsp; <b>Average score:</b> {{ '%.1f'|format(avg) if avg is not none else 'none yet' }}
  &nbsp; <b>Rank:</b> {% if rank %}{{ rank[0] }} of {{ rank[1] }} {{ p.position or 'Tradition' }} players, by average{% else %}not ranked yet{% endif %}</p>
  {% if now is not none %}<p><b>This matchup:</b> {{ '%g'|format(now) }} ({{ now_did }})</p>{% elif release %}<p class=muted>This matchup's score is released {{ release }}.</p>{% endif %}
  <p class=row>
  {% if can_add %}<form method=post action="/l/{{ l.code }}/claim/{{ p.id }}"><input type=hidden name=next value="/l/{{ l.code }}/player/{{ p.id }}"><button>Add</button></form>{% endif %}
  {% if can_for %}<a class=btn href="/l/{{ l.code }}/trades?get={{ p.id }}">Trade for</a>{% endif %}
  {% if can_away %}<a class=btn href="/l/{{ l.code }}/trades?give={{ p.id }}">Trade away</a>{% endif %}
  {% if can_drop %}<form method=post action="/l/{{ l.code }}/drop/{{ p.id }}" onsubmit="return confirm('Drop {{ p.name|e }}?')"><button class=danger>Drop</button></form>{% endif %}
  </p>
  {% if drop_locked %}<p class=muted>This starter's score has been released, so they can't be dropped until the matchup ends.</p>{% endif %}</div>
<div class="card scroll"><h3>Scores by matchup</h3><table>
<tr><th>Matchup</th><th>What they did</th><th class=n>Points</th></tr>
{% for h in hist %}<tr><td>{{ h.round }}</td><td>{{ h.did }}</td><td class=n>{{ '%g'|format(h.score) }}</td></tr>
{% else %}<tr><td class=muted colspan=3>No finished matchups yet.</td></tr>{% endfor %}</table></div>{% endblock %}"""

PLAYOFFS = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Playoffs</h1><div class=seasonal-note>One bracket. One champion. Make this December count.</div>{% include 'tabs' %}
{% if not enough %}<p class=muted>The playoffs need at least 4 teams.</p>{% else %}
{% if champion %}<div class="card champion-card"><h2>Champion: {{ champion }}</h2><p class=muted>All I want for December is a championship.</p></div>{% endif %}
<p class=muted>{% if projected %}Projected from the standings so far (record, then points for). The real bracket is set after matchup 6.{% else %}The real playoff bracket.{% endif %}</p>
<div class=grid>
<div><h3>Semifinals (matchup 7)</h3>
{% for g in semis %}<div class=card>{% for side, n, sc in [(g.a, g.na, g.sa), (g.b, g.nb, g.sb)] %}
  <div style="display:flex;justify-content:space-between"><span><span class=pos>#{{ n }}</span> {{ side }}</span><b>{{ sc }}</b></div>{% endfor %}
  {% if g.id %}<p class=muted><a href="/l/{{ l.code }}/game/{{ g.id }}">Matchup details</a></p>{% endif %}</div>{% endfor %}</div>
<div><h3>Championship (matchup 8)</h3>
{% if final %}<div class=card>{% for side, sc in [(final.a, final.sa), (final.b, final.sb)] %}<div style="display:flex;justify-content:space-between"><span>{{ side }}</span><b>{{ sc }}</b></div>{% endfor %}
  {% if final.id %}<p class=muted><a href="/l/{{ l.code }}/game/{{ final.id }}">Matchup details</a></p>{% endif %}</div>
{% else %}<div class=card><p class=muted>The winners of the two semifinals play for the title.</p></div>{% endif %}</div>
</div>{% endif %}{% endblock %}"""

PROGRESSION = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Player progression</h1>{% include 'tabs' %}
<p class=muted>Matchup {{ round_ }} is complete. These are the total power-level changes across the league. Individual player changes are not shown.</p>
<div class=grid>
  <div class=card><p class=muted>Total upgrades</p><div class=total>{{ total_up }}</div></div>
  <div class=card><p class=muted>Total downgrades</p><div class=total>{{ total_down }}</div></div>
</div>
<div class="card scroll"><table>
<tr><th>Position</th><th class=n>Upgraded</th><th class=n>Downgraded</th></tr>
{% for row in rows %}<tr><td>{{ row.position }}</td><td class=n>{{ row.upgrades }}</td><td class=n>{{ row.downgrades }}</td></tr>
{% else %}<tr><td class=muted colspan=3>No progression was recorded.</td></tr>{% endfor %}
<tr><th>Total</th><th class=n>{{ total_up }}</th><th class=n>{{ total_down }}</th></tr>
</table></div>
<p><a class=btn href="/l/{{ l.code }}/last">View matchup results</a></p>
{% endblock %}"""

STANDINGS = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}{% from 'm' import pl %}
<h1>Standings</h1><div class=seasonal-note>Every point matters. The road to the December crown runs through here.</div>{% include 'tabs' %}
<div class="card scroll"><table>
<tr><th>#</th><th>Team</th><th class=n>Record</th><th class=n>Points for</th><th class=n>Points against</th><th class=n>Moves</th></tr>
{% for s in stand %}<tr{% if loop.index==1 %} class=leader-row{% endif %}><td class=rank>{{ loop.index }}</td>
  <td><a href="/l/{{ l.code }}/roster?team={{ s.id }}">{{ s.name }}</a>{% if loop.index==1 %} <span class=top-seed>Top seed</span>{% endif %}{% if ready and loop.index<=4 %} <span class=pos>Playoff spot</span>{% endif %}</td>
  <td class=n>{{ s.w }}-{{ s.l }}{% if s.t %}-{{ s.t }}{% endif %}{% if s.manual_record %} <small class=muted title="Owner-adjusted record">Adjusted</small>{% endif %}</td><td class=n>{{ '%g'|format(s.pf) }}</td><td class=n>{{ '%g'|format(s.pa) }}</td><td class=n>{{ s.moves }}</td></tr>
{% else %}<tr><td class=muted>No teams yet.</td></tr>{% endfor %}
</table><p class=muted>Regular season only (matchups 1 to 6). Equal records are split by points for. Moves are drops, pool pickups, and trades; draft picks don't count.</p></div>
<section><h2>Stat leaders</h2><div class=grid>
{% for c in cards %}<div class=card><h3>Most {{ c.unit }}</h3>
  {% for r in c.rows %}<div style="display:flex;justify-content:space-between;gap:8px"><span>{{ loop.index }}. {{ pl(l.code, r.id, r.name) }} <span class=muted>({{ r.team }})</span></span><b>{{ r.value }}</b></div>
  {% else %}<p class=muted>No scores yet.</p>{% endfor %}</div>{% endfor %}
</div></section>
<section><h2>Moves</h2><div class=card>
{% for m in moves %}<p style="margin:0 0 6px"><span class=pos>{{ m.kind }}</span> {{ m.detail }} <span class=muted>{{ m.when }}</span></p>
{% else %}<p class=muted>No moves yet.</p>{% endfor %}</div></section>
{% endblock %}"""

TRADES = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Trades</h1>{% include 'tabs' %}
<p class=muted>{% if deadline %}Trade deadline: {{ deadline }} (matchup 5, day 2).{% else %}The trade deadline is set once the season is scheduled: matchup 5, day 2, 11 pm EST.{% endif %}</p>
{% if mine %}<div class=card><h3>Propose a trade</h3>
  {% if not open %}<p class=muted>Trades are closed. They open after the draft and end at the deadline.</p>{% else %}
  <form class=row method=get><select name=with aria-label="Trade with"><option value="">Choose a team</option>
    {% for id, n in names.items() if id != mine %}<option value="{{ id }}" {{ 'selected' if id==with_id }}>{{ n }}</option>{% endfor %}</select>
    <button class=ghost>Show rosters</button></form>
  {% if their_roster %}{% if warn %}<div class="card warn" style="margin-top:12px"><b>Warning:</b> you're trading away an Alpha. Alphas are your rarest starters and there's only one Alpha slot. Press Send anyway to confirm.</div>{% endif %}
  <form method=post action="/l/{{ l.code }}/trade/propose" style="margin-top:12px">
    <input type=hidden name=to_team value="{{ with_id }}">{% if warn %}<input type=hidden name=alpha_ok value=1>{% endif %}
    <div class=grid>
      <div><b>You give</b><div class=trade-picker>{% for p in my_roster %}<label><input type=checkbox name=give value="{{ p.id }}" {{ 'checked' if p.id in pre_give }}><span><b>{{ p.name }}</b><small>{{ p.position }} · {{ p.holiday }}</small></span></label>{% endfor %}</div></div>
      <div><b>You receive from {{ names[with_id] }}</b><div class=trade-picker>{% for p in their_roster %}<label><input type=checkbox name=get value="{{ p.id }}" {{ 'checked' if p.id in pre_get }}><span><b>{{ p.name }}</b><small>{{ p.position }} · {{ p.holiday }}</small></span></label>{% endfor %}</div></div></div>
    <p><button>{{ 'Send anyway' if warn else 'Send request' }}</button> <span class=muted>Tap the players you want on each side. If a trade leaves a team with more than 20 players, the extras sit on a temporary bench slot and its starters stay locked until it drops back down.</span></p></form>
  {% elif pre_give %}<p class=muted>Choose a team above to see who you can trade for.</p>{% endif %}{% endif %}</div>
{% elif a %}<p class=muted>Create or join a team to trade.</p>
{% else %}<p class=muted>Sign in as a team manager to trade.</p>{% endif %}
<div class=card><h3>Trade requests</h3>
{% for heading, group in [('Incoming', rows|selectattr('inc')|list), ('Outgoing', rows|selectattr('out')|list), ('League activity', rows|rejectattr('inc')|rejectattr('out')|list)] %}
<h4 class=trade-section>{{ heading }} <span class=pos>{{ group|length }}</span></h4>
{% for t in group %}<article class=trade-offer><div class=trade-meta><span class="trade-status status-{{ t.status }}">{{ t.status|capitalize }}</span><small class=muted>{{ t.when }}</small></div>
<div class=trade-sides><div class=trade-side><small>{{ t.frm }} sends</small><b>{{ t.give }}</b></div><div class=trade-separator aria-hidden=true><span>⇄</span></div><div class=trade-side><small>{{ t.to }} sends</small><b>{{ t['get'] }}</b></div></div>
<div class=trade-actions>{% if t.answer %}<form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/accept" onsubmit="return confirm('Accept this trade and exchange the listed players?')"><button>Accept</button></form>
<form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/decline"><button class=danger>Decline</button></form>{% endif %}
{% if t.cancel %}<form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/cancel"><button class=ghost>Cancel request</button></form>{% endif %}
{% if owner and t.veto %}<form method=post action="/l/{{ l.code }}/trade/{{ t.id }}/veto" onsubmit="return confirm('Veto this trade?')"><button class=danger>Veto</button></form>{% endif %}</div></article>
{% else %}<p class=muted>No {{ heading|lower }} trades.</p>{% endfor %}{% endfor %}
{% if owner %}<p class=muted>As owner you can veto a pending trade, or undo an accepted one for {{ veto_hours }} hours.</p>{% endif %}</div>
{% endblock %}"""

DRAFT = """{% extends 'layout' %}""" + AUTH_NAV + """{% block head %}{% if live %}<meta http-equiv=refresh content=5>{% endif %}{% endblock %}
{% block body %}{% from 'm' import pl %}
<h1>Draft</h1>{% include 'tabs' %}
{% if l.draft_state=='setup' %}<div class=card><p>{% if draft_at %}The draft is scheduled for {{ draft_at }}.{% else %}The draft starts by itself once all {{ size }} teams have joined ({{ joined }} so far).{% endif %} Everyone then picks in snake order with {{ pick_seconds }} seconds per pick, and the draft auto-picks when time runs out. The owner can also pick for a team.</p>
  {% if a and a.team_id %}<p><a class=btn href="/l/{{ l.code }}/practice">Practice draft</a> <span class=muted>Try a mock draft against bots. It doesn't affect the real league.</span></p>{% endif %}</div>
{% elif not live %}<p class=muted>The draft is over. Remaining players are in the pool.</p>
{% else %}
<div class=card><h2>On the clock: {{ clock_name }}</h2>
  <p class=muted>Round {{ clock[2] }}, snake order: {{ order|join(', ') }}. About {{ left }} seconds left before an auto-pick. {% if for_other %}You're picking for {{ clock_name }} as the owner. {% endif %}Everyone can see every player's values until the draft ends.</p>
  <p class=muted>{% for id, n in teams.items() %}{{ n }} {{ sizes[id] }}/{{ roster_max }}{{ ', ' if not loop.last }}{% endfor %}</p></div>
<p style="display:flex;gap:6px"><a class="tab{{ '' if view=='rankings' else ' on' }}" href="?view=board">Draft board</a>
  <a class="tab{{ ' on' if view=='rankings' }}" href="?view=rankings">Projected rankings</a></p>
{% endif %}
{% if live and view=='rankings' %}
<div class="card scroll"><table>
<tr><th>#</th><th>Team</th><th class=n>Lineup power</th><th class=n>Roster power</th><th class=n>Players</th></tr>
{% for r in proj %}<tr><td class=rank>{{ loop.index }}</td><td>{{ r.name }}</td><td class=n>{{ r.lineup }}</td><td class=n>{{ r.roster }}</td><td class=n>{{ r.count }}</td></tr>
{% else %}<tr><td class=muted>No teams yet.</td></tr>{% endfor %}
</table><p class=muted>Based only on player power: each team's best possible starting lineup (an Alpha or a third Prospect can fill the Alpha slot). It ignores performance, scores, power changes, and the schedule.</p></div>
{% elif live %}
<form class=row method=get style="margin-bottom:12px">
  <input name=name value="{{ fname }}" placeholder="Search name" aria-label="Search name">
  <select name=pos aria-label="Position"><option value="">All positions</option>{% for p in positions %}<option {{ 'selected' if p==fpos }}>{{ p }}</option>{% endfor %}</select>
  <select name=hol aria-label="Holiday"><option value="">All holidays</option>{% for h in holidays %}<option {{ 'selected' if h==fhol }}>{{ h }}</option>{% endfor %}</select>
  <select name=sort aria-label="Sort"><option value="">Sort by name</option><option value=power {{ 'selected' if sort=='power' }}>Sort by power</option></select>
  <button class=ghost>Filter</button></form>
<div class="card scroll tall" style="max-height:640px"><table>
<tr><th>Player</th><th>Holiday</th><th>Position</th><th class=n>Power</th><th>This week</th><th class=n>Score</th><th></th></tr>
{% for p in pool %}<tr><td>{{ pl(l.code, p.id, p.name) }}</td><td><span class=pos>{{ p.holiday or '' }}</span></td><td><span class=pos>{{ p.position or 'Tradition' }}</span></td>
  <td class=n>{{ p.power if p.power is not none else 3 }}</td>
  <td>{{ 'Underperforms' if p.perf==-1 else 'Overperforms' if p.perf==1 else 'Normal' }}</td>
  <td class=n>{{ '%g'|format(p.score) if p.score is not none else '' }}</td>
  <td class=n>{% if can_pick %}<form method=post action="/l/{{ l.code }}/draft/pick/{{ p.id }}"><button>Draft</button></form>{% endif %}</td></tr>
{% else %}<tr><td class=muted>No players match.</td></tr>{% endfor %}
</table></div>{% endif %}{% endblock %}"""

PRACTICE = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Practice draft</h1>{% include 'tabs' %}
{% if not ok %}<p class=muted>The practice draft is for team managers, before the real draft starts.</p>
{% elif not st %}<div class=card><p>Draft against bots in snake order, with a random pick position. Power is shown like in the real draft. Nothing here affects the real league.</p>
  <form method=post action="/l/{{ l.code }}/practice/start"><button>Start practice draft</button></form></div>
{% else %}
{% if st.done %}<div class="card warn"><h2>Practice draft finished</h2>
  <div class=scroll><table><tr><th>#</th><th>Team</th><th class=n>Lineup power</th><th class=n>Roster power</th></tr>
  {% for r in ranking %}<tr><td class=rank>{{ loop.index }}</td><td>{{ r.name }}</td><td class=n>{{ r.lineup }}</td><td class=n>{{ r.roster }}</td></tr>{% endfor %}</table></div>
  <p class=muted>Ranked by the power of each team's best lineup.</p>
  <form method=post action="/l/{{ l.code }}/practice/reset"><button class=ghost>Start over</button></form></div>
{% else %}<div class=card><h2>{{ 'Your pick!' if your_turn else 'Bots are picking...' }}</h2>
  <p class=muted>Round {{ round_ }}. You have {{ mine|length }} of {{ roster_max }} players.</p>
  <form class=row method=post action="/l/{{ l.code }}/practice/auto" style="display:inline"><button class=ghost>Auto-pick the rest</button></form>
  <form class=row method=post action="/l/{{ l.code }}/practice/reset" style="display:inline"><button class=ghost>Start over</button></form></div>{% endif %}
<div class=grid><div>
<form class=row method=get style="margin-bottom:12px"><input name=name value="{{ text }}" placeholder="Search name">
  <select name=pos aria-label="Position"><option value="">All positions</option>{% for p in positions %}<option {{ 'selected' if p==fpos }}>{{ p }}</option>{% endfor %}</select><button class=ghost>Filter</button></form>
<div class="card scroll tall" style="max-height:600px"><table><tr><th>Player</th><th>Holiday</th><th>Position</th><th class=n>Power</th><th></th></tr>
{% for p in pool %}<tr><td>{{ p.name }}</td><td><span class=pos>{{ p.holiday or '' }}</span></td><td><span class=pos>{{ p.position or 'Tradition' }}</span></td><td class=n>{{ p.power if p.power is not none else 3 }}</td>
  <td class=n>{% if your_turn %}<form method=post action="/l/{{ l.code }}/practice/pick/{{ p.id }}"><button>Draft</button></form>{% endif %}</td></tr>{% endfor %}</table></div></div>
<div class=card><h3>Your picks</h3>{% for p in mine %}<div>{{ loop.index }}. {{ p.name }} <span class=pos>{{ p.position or 'Tradition' }}</span></div>{% else %}<p class=muted>None yet.</p>{% endfor %}</div></div>
{% endif %}{% endblock %}"""

SIM = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Practice season</h1>{% include 'tabs' %}
<div class="card warn"><b>This is a simulation only.</b> It never changes your real league.
  {% if not sim.real %}The draft hasn't happened, so every team was auto-drafted just for this practice season.{% else %}It used your real rosters.{% endif %}
  Lineups are the best by projection each week. <form method=post action="/l/{{ l.code }}/practice-season" style="display:inline"><button class=ghost>Run another</button></form></div>
<div class="card" style="border:2px solid var(--gold)"><h2>Champion: {{ sim.champion }}</h2></div>
<div class="card scroll"><table><tr><th>#</th><th>Team</th><th class=n>Record</th><th class=n>Points for</th><th class=n>Points against</th></tr>
{% for s in sim.stand %}<tr><td class=rank>{{ loop.index }}</td><td>{{ s.name }}</td><td class=n>{{ s.w }}-{{ s.l }}{% if s.t %}-{{ s.t }}{% endif %}</td><td class=n>{{ '%g'|format(s.pf) }}</td><td class=n>{{ '%g'|format(s.pa) }}</td></tr>{% endfor %}</table>
<p class=muted>Regular season only (matchups 1 to 6).</p></div>
<div class=grid>{% for r in sim.rounds %}<div class=card><h3>{{ r.label }}</h3>
{% for g in r.games %}<div style="display:flex;justify-content:space-between;gap:8px;padding:3px 0"><span>{{ g.a }}</span><b>{% if g.b %}{{ '%g'|format(g.sa) }} to {{ '%g'|format(g.sb) }}{% else %}bye{% endif %}</b><span>{{ g.b or '' }}</span></div>{% endfor %}</div>{% endfor %}</div>
{% endblock %}"""

OWNER_PLAYERS = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Manage players</h1>{% include 'tabs' %}
<div class=card><p class=muted>Only the league owner can change these settings. Power must be from 0 to 7. Changing a player position moves them to the bench so their team can set a valid lineup again.</p>
<form method=post action="/l/{{ l.code }}/owner/players/replace" onsubmit="return confirm('Replace the entire player pool with the new 227-player list? This removes the current free-agent players and their saved player scores/lineups. It only works before the draft and when nobody is rostered.')">
  <button class=danger>Replace player pool with new list</button>
</form>
<p class=muted>This replaces the old pool with the exact 227-player list. It is available only before the draft and when no players are assigned to teams.</p>
<div class="scroll"><table>
<tr><th>Player</th><th>Team</th><th>Position</th><th>Power</th><th></th></tr>
{% for p in rows %}<tr>
<td><form id="edit-{{ p.id }}" method=post action="/l/{{ l.code }}/owner/players"><input type=hidden name=player_id value="{{ p.id }}">{{ p.name }}</form></td>
<td>{{ p.tname or 'Free agent' }}</td>
<td><select form="edit-{{ p.id }}" name=position>{% for x in positions %}<option value="{{ x }}" {{ 'selected' if (p.position or 'Tradition')==x }}>{{ x }}</option>{% endfor %}</select></td>
<td><select form="edit-{{ p.id }}" name=power>{% for n in range(8) %}<option value="{{ n }}" {{ 'selected' if (p.power if p.power is not none else 3)==n }}>{{ n }}</option>{% endfor %}</select></td>
<td><button form="edit-{{ p.id }}">Save</button></td></tr>{% endfor %}
</table></div></div>
{% endblock %}"""
OWNER_PROGRESSION = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Player progression</h1>
<p class=muted>Owner only · Recorded matchup power changes</p>
<p><a href="/l/{{ l.code }}">Back to league</a></p>
<div class=card><strong style="color:#9ed7aa">{{ ups }} upgrades</strong> · <strong style="color:#f0a39a">{{ downs }} downgrades</strong>
<p class=muted>Individual history is recorded from this update onward. Earlier changes are not reconstructed. Manual adjustments made here are listed separately.</p></div>
<h2>Current player power</h2>
{% for p in rows %}
<details class=card style="margin:8px 0;padding:12px">
<summary style="cursor:pointer"><strong>{{ p.name }}</strong> · Power {{ p.pw }}
{% if p.net %}<span style="color:{{ '#9ed7aa' if p.net > 0 else '#f0a39a' }}">({{ '%+d'|format(p.net) }})</span>{% endif %}
<p class=muted style="margin:4px 0">{{ p.position }} · {{ p.tname or 'Free agent' }}</p></summary>
<form method=post action="/l/{{ l.code }}/owner/progression/{{ p.id }}" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
<input type=hidden name=token value="{{ token }}"><input type=hidden name=expected value="{{ p.pw }}">
<button name=delta value="-1" {% if p.pw <= 0 %}disabled{% endif %}>−1 power</button>
<button name=delta value="1" {% if p.pw >= 7 %}disabled{% endif %}>+1 power</button>
</form><p class=muted>Changes future score rolls, not the current predetermined score.</p>
{% for h in p.changes %}<p>Week {{ h.round }} · {{ h.old_power }} → {{ h.new_power }} <strong style="color:{{ '#9ed7aa' if h.new_power > h.old_power else '#f0a39a' }}">{{ '%+d'|format(h.new_power-h.old_power) }}</strong></p>
{% else %}<p class=muted>No recorded changes yet.</p>{% endfor %}
</details>
{% endfor %}
<h2>Manual adjustment history</h2>
{% for h in manual %}<div class=card style="margin:8px 0;padding:12px"><strong>{{ h.player_name }}</strong><p class=muted>{{ h.changed_at[:16]|replace('T',' ') }} EST · Manual</p>{{ h.old_power }} → {{ h.new_power }}</div>
{% else %}<p class=muted>No manual adjustments yet.</p>{% endfor %}
<h2>Matchup history</h2>
{% for h in history %}<div class=card style="margin:8px 0;padding:12px"><strong>{{ h.player_name }}</strong><p class=muted>Week {{ h.round }} · {{ h.position }}</p>{{ h.old_power }} → {{ h.new_power }}</div>
{% else %}<p class=muted>History will appear when a matchup finalizes.</p>{% endfor %}
{% endblock %}"""

VALUES = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Player values</h1>{% include 'tabs' %}<p class=muted>Only you can see this page. Performance and Score are this matchup's rolls.</p>
<div class="card scroll tall" style="max-height:700px"><table>
<tr><th>Player</th><th>Holiday</th><th>Position</th><th>Team</th><th class=n>Power</th><th>Performance</th><th class=n>Plays at</th><th class=n>Score</th></tr>
{% for p in rows %}<tr><td>{{ p.name }}</td><td>{{ p.holiday or '' }}</td><td>{{ p.position or 'Tradition' }}</td><td>{{ p.tname or '' }}</td>
<td class=n>{{ p.pw }}</td><td>{{ 'Underperforms' if p.perf==-1 else 'Overperforms' if p.perf==1 else 'Normal' }}</td>
<td class=n>{{ p.plays }}</td><td class=n>{{ '%g'|format(p.score) if p.score is not none else '' }}</td></tr>{% endfor %}
</table></div>{% endblock %}"""

SECRET_POINTS = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Team points</h1>
{% if nr %}
<div class=card>
  <form method=post class=row>
    <select name=team_id required aria-label="Team">
      {% for t in rows %}<option value="{{ t.id }}">{{ t.name }}</option>{% endfor %}
    </select>
    <input type=number name=points min=0.1 max=1000 step=0.1 placeholder="Points to add" required aria-label="Points to add">
    <button>Add points</button>
  </form>
  <div class=scroll><table>
    <tr><th>Team</th><th class=n>Added this matchup</th></tr>
    {% for t in rows %}<tr><td>{{ t.name }}</td><td class=n>{{ '%g'|format(t.points) }}</td></tr>{% endfor %}
  </table></div>
</div>
{% else %}<div class=card><p class=muted>No current matchup is available.</p></div>{% endif %}
{% endblock %}"""

OWNER_MATCHUPS = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>Matchup controls</h1>
<p class=muted>Owner only · {{ l.name }}</p>
<a class="btn ghost" href="/l/{{ l.code }}">Back to league</a>
<section><h2>Team records</h2><p class=muted>Override wins, losses and ties for completed regular-season games. Future results still count. Reset restores the automatic record. Points for and against always use finalized matchup scores.</p>
<div class=grid>{% for t in records %}<div class=card>
<h3>{{ t.name }}</h3><p class=muted>{{ t.w }}–{{ t.l }}–{{ t.t }}{% if t.manual_record %} · Manual record{% endif %}</p>
<form method=post action="/l/{{ l.code }}/owner/records/{{ t.id }}" onsubmit="return confirm('Save this team record?')">
<input type=hidden name=token value="{{ token }}">
<div class=row style="flex-wrap:wrap">
{% for key,label,value in [('wins','Wins',t.w),('losses','Losses',t.l),('ties','Ties',t.t)] %}
<label>{{ label }} <input type=number name="{{ key }}" value="{{ value }}" min=0 max=6 required style="width:64px"></label>{% endfor %}
</div><div class=row><button>Save record</button>{% if t.manual_record %}<button name=reset value=1 class=ghost formnovalidate>Reset record</button>{% endif %}</div>
</form></div>{% else %}<p class=muted>No teams yet.</p>{% endfor %}</div></section>
<section><h2>Team scores</h2><p class=muted>Set a current released or finalized team score. Later player releases continue normally. Corrections do not change player stats or existing playoff pairings. Finalized semifinal scores lock once the championship is scheduled.</p>
<div class=grid>{% for gm in games %}<div class=card><h3>Matchup {{ gm.round }} · {{ 'Final' if gm.final else 'In progress' }}</h3>
{% for side,name,score in [('a',gm.name_a,gm.current_a),('b',gm.name_b,gm.current_b)] %}
<form method=post action="/l/{{ l.code }}/owner/matchups/{{ gm.id }}" onsubmit="return confirm('Correct this team score?')" style="padding:8px 0">
<input type=hidden name=token value="{{ token }}"><input type=hidden name=side value="{{ side }}">
<label>{{ name }} <input type=number name=score value="{{ '%.1f'|format(score) }}" step=0.1 min=-10000 max=10000 required></label>
<button>Save score</button></form>{% endfor %}
</div>{% else %}<p class=muted>No current or finished matchups yet.</p>{% endfor %}</div></section>
{% endblock %}"""

LEAGUE = """{% extends 'layout' %}""" + AUTH_NAV + """{% block body %}
<h1>{{ l.name }}</h1>
<p class=muted>League code <span class=code>{{ l.code }}</span>. Share it so others can join. {{ teams|length }} of {{ size }} teams.</p>
{% include 'tabs' %}
{% if l.draft_state=='live' %}<div class="card warn"><b>The draft is live.</b> <a href="/l/{{ l.code }}/draft">Open the draft board</a></div>{% endif %}
{% if champion %}<div class="card warn"><h2>Champion: {{ champion }}</h2><p class=muted>Won the matchup 8 championship.</p></div>{% endif %}
<section><h2>How the season runs</h2><div class=card><p class=muted>Everything runs by itself. The draft starts at the time the owner schedules{% if draft_at %} ({{ draft_at }}){% endif %}, or when {{ size }} teams have joined if none is scheduled, and the season is scheduled when it ends. Scores are released: Christmas at 8 pm EST the day before a matchup ends, then Hanukkah 11 am, New Years 5 pm, and Kwanzaa 8 pm on its last day. Matchups finalize at 11 pm EST on the last day.{% if deadline %} Trade deadline: {{ deadline }}.{% endif %} Matchups 1 to 6 are the regular season, matchup 7 is the semifinals, and matchup 8 is the championship.</p></div></section>
<section id="schedule"><h2>Schedule</h2><div class=grid>
{% for r in rounds %}<div class=card><h3>{{ r.label }}</h3>
  <p class=muted>{{ r.dates }}{% if r.dates and r.status %}, {% endif %}{{ r.status }}</p>
  {% for g in r.games %}<div style="display:flex;justify-content:space-between;gap:8px;padding:4px 0">
    <span>{{ g.a }}</span><b class=n>{% if not g.b %}bye{% elif g.final %}{{ '%g'|format(g.sa) }} to {{ '%g'|format(g.sb) }}{% else %}vs{% endif %}</b><span>{{ g.b or '' }}</span></div>
  {% if g.final %}<a class=muted href="/l/{{ l.code }}/game/{{ g.id }}">Details</a>{% elif g.mine %}<a class=muted href="/l/{{ l.code }}/matchup">Your matchup</a>{% endif %}
  {% else %}<p class=muted>{{ r.tbd }}</p>{% endfor %}
  {% if r.note %}<p class=muted>{{ r.note }}</p>{% endif %}</div>{% endfor %}
</div></section>
{% if a and a.role=='owner' %}
<section><h2>Owner</h2>
<div class=card><h3>Schedule the draft</h3>
  {% if l.draft_state=='setup' %}<form class=row method=post action="/l/{{ l.code }}/draft/schedule">
    <label>Start <input type=datetime-local name=when value="{{ draft_at_val }}" required></label> <span class=muted>EST</span>
    <button>Save</button>{% if draft_at %}<button class=ghost name=clear value=1 formnovalidate>Clear</button>{% endif %}</form>
  <p class=muted>{{ 'Scheduled for ' ~ draft_at ~ '.' if draft_at else 'Not scheduled, so it starts by itself when the league is full.' }} The draft needs at least 4 teams.</p>
  {% else %}<p class=muted>The draft has {{ 'started' if l.draft_state=='live' else 'finished' }}.{% if l.draft_state=='live' %} <a href="/l/{{ l.code }}/draft">Open the draft board</a> to pick for the team on the clock.{% endif %}</p>{% endif %}</div>
<div class=card><h3>Score release schedule</h3>
  <p class=muted>Choose when each holiday's scores become visible. Times use EST and are saved separately for this league.</p>
  <form method=post action="/l/{{ l.code }}/owner/release-schedule">
  {% for h in holidays %}<div class=row style="padding:7px 0;border-bottom:1px solid var(--line)">
    <b style="min-width:110px">{{ h }}</b>
    <label>Day <select name="day_{{ h }}">{% for d in range(4) %}<option value="{{ d }}" {{ 'selected' if release_options[h].day==d }}>Day {{ d+1 }}</option>{% endfor %}</select></label>
    <label>Time <select name="hour_{{ h }}">{% for hour in range(24) %}<option value="{{ hour }}" {{ 'selected' if release_options[h].hour==hour }}>{{ '%02d:00'|format(hour) }}</option>{% endfor %}</select></label>
  </div>{% endfor %}
  <p><button>Save score release schedule</button></p></form>
</div>
<div class=card><h3>Matchup management</h3><p class=muted>Correct team scores and win/loss/tie records.</p><a class="btn ghost" href="/l/{{ l.code }}/owner/matchups">Manage matchups &amp; records</a></div>
<div class=card><p class=muted>Manage player power levels and positions, veto trades, and view hidden player values.</p>
  <a class="btn ghost" href="/l/{{ l.code }}/owner/players">Manage player positions &amp; power</a>
  <form method=get action="/l/{{ l.code }}/owner/progression" style="display:inline"><button class=ghost>Player progression</button></form>
  <form method=get action="/l/{{ l.code }}/values" style="display:inline"><button class=ghost>Show player values</button></form>
  <form method=post action="/l/{{ l.code }}/practice-season" style="display:inline"><button class=ghost>Run a practice season</button></form>
  <p class=muted>A practice season is a fake, simulated season. It never changes your real league.</p></div></section>
{% endif %}{% endblock %}"""

app.jinja_loader = DictLoader({"layout": LAYOUT, "tabs": TABS, "m": MACROS, "secret-points": SECRET_POINTS,
                               "progression": PROGRESSION})

if __name__ == "__main__":
    start_ticker()  # finalizes matchups and runs the draft clock on time
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)))
