"""End-to-end smoke test: run with `python test_smoke.py` (CI does this on every push)."""
import os, re, sys, tempfile
from datetime import datetime, timedelta

tmp = tempfile.mkdtemp()
os.environ["FANTASY_DATA"] = tmp
os.environ["FANTASY_DB"] = os.path.join(tmp, "test.db")
import app  # noqa: E402

EST = app.EST
fails = []

def check(label, ok):
    print(("PASS  " if ok else "FAIL  ") + label)
    if not ok:
        fails.append(label)

def run_advance():
    with app.app.app_context():
        app.advance()

def rows(sql, *args):
    with app.app.app_context():
        return [dict(r) for r in app.q(sql, args)]

L = "/l/123456"
owner = app.app.test_client()
r = owner.post("/create", data={"code": "123456", "name": "Test", "pin": "1234", "team": "Ann", "team_pin": "1111", "size": "4"})
check("create league (and its team)", r.status_code == 302 and len(rows("select * from teams")) == 1)
check("new league seeded with 227 players", len(rows("select * from players")) == 227)
check("every player has 2+ activities", all(len(p["unit"].split("|")) >= 2 for p in rows("select unit from players")))

# Regression: an old owner position edit could mark an unassigned free agent as
# slot='bench'. That stale marker must not block replacement of an undrafted pool.
free = rows("select id, position from players where team_id is null limit 1")[0]
new_position = "Support" if free["position"] != "Support" else "Worker"
owner.post(L + "/owner/players", data={
    "player_id": free["id"], "position": new_position, "power": "3"
})
free_after = rows("select team_id, slot from players where id=?", free["id"])[0]
check("editing a free agent does not give them a roster slot",
      free_after["team_id"] is None and free_after["slot"] is None)
with app.app.app_context():
    app.ex("update players set slot='bench' where id=?", (free["id"],))
replace = owner.post(L + "/owner/players/replace", follow_redirects=True)
check("legacy bench markers do not block pool replacement",
      "Player pool replaced with all 227 players" in replace.get_data(as_text=True)
      and len(rows("select * from players")) == 227)

mgrs = {"Ann": owner}
for name, pin in [("Bo", "2222"), ("Cy", "3333"), ("Di", "4444")]:
    c = app.app.test_client()
    c.post(L + "/team/join", data={"name": name, "pin": pin})
    mgrs[name] = c
ids = {t["name"]: t["id"] for t in rows("select * from teams")}
# Freeze the simulated clock before any more requests.
app.NOW_OVERRIDE = datetime(2026, 11, 28, 12, tzinfo=EST)
# Release timing is editable by the owner and stored per league.
schedule_data = {}
for holiday, day_offset, hour in [
    ("Christmas", 2, 19), ("Hanukkah", 3, 11),
    ("New Years", 3, 17), ("Kwanzaa", 3, 20)
]:
    schedule_data[f"day_{holiday}"] = str(day_offset)
    schedule_data[f"hour_{holiday}"] = str(hour)
denied_schedule = mgrs["Bo"].post(L + "/owner/release-schedule", data=schedule_data)
owner_schedule = owner.post(L + "/owner/release-schedule", data=schedule_data)
saved_release = rows("select day_offset, hour from public.league_release_schedules "
                     "where league_id=(select id from leagues where code='123456') and holiday='Christmas'")[0]
check("only the owner can edit score release timing", denied_schedule.status_code == 403)
check("owner score release schedule is saved per holiday",
      owner_schedule.status_code == 302 and saved_release == {"day_offset": 2, "hour": 19})

# Every request runs the scheduler; the simulated clock remains fixed until tests advance it.

# ---- remember this device ----
remember_client = app.app.test_client()
remember_response = remember_client.post(L + "/login", data={
    "team": str(ids["Bo"]), "pin": "2222", "remember": "1"
})
with remember_client.session_transaction() as remembered_session:
    remember_enabled = remembered_session.permanent and remembered_session.get("auth", {}).get("123456", {}).get("team_id") == ids["Bo"]
remember_cookie = " ".join(remember_response.headers.getlist("Set-Cookie"))
check("stay logged in creates a persistent team session",
      remember_response.status_code == 302 and remember_enabled and "Expires=" in remember_cookie)
temporary_client = app.app.test_client()
temporary_response = temporary_client.post(L + "/login", data={
    "team": str(ids["Bo"]), "pin": "2222"
})
with temporary_client.session_transaction() as temporary_session:
    temporary_disabled = not temporary_session.permanent
temporary_cookie = " ".join(temporary_response.headers.getlist("Set-Cookie"))
check("unchecked stay logged in keeps a browser-session login",
      temporary_response.status_code == 302 and temporary_disabled and "Expires=" not in temporary_cookie)
remember_client.post(L + "/logout")
with remember_client.session_transaction() as logged_out_session:
    logout_cleared = not logged_out_session.permanent and "123456" not in logged_out_session.get("auth", {})
check("logout clears the remembered login", logout_cleared)

app.NOW_OVERRIDE = datetime(2026, 11, 28, 12, tzinfo=EST)
owner.get(L)
check("draft starts by itself when the league is full", rows("select draft_state s from leagues")[0]["s"] == "live")
blocked = owner.post(L + "/owner/players/replace", follow_redirects=True)
check("player pool replacement is blocked after draft start",
      "can only be replaced before the draft starts" in blocked.get_data(as_text=True)
      and len(rows("select * from players")) == 227)
late = app.app.test_client()
late.post(L + "/team/join", data={"name": "Late", "pin": "9999"})
check("no teams can be added after the draft starts", not rows("select * from teams where name='Late'"))
for _ in range(120):   # nobody picks: the clock auto-picks
    app.NOW_OVERRIDE += timedelta(seconds=app.PICK_SECONDS + 1)
    run_advance()
    if rows("select draft_state s from leagues")[0]["s"] == "done":
        break
check("draft finishes by itself", rows("select draft_state s from leagues")[0]["s"] == "done")
check("every team has 20 players", all(len(rows("select id from players where team_id=?", t)) == 20 for t in ids.values()))
check("schedule made automatically (6 regular-season games)", len(rows("select * from games")) == 12)
check("lineups filled automatically", all(len(rows("select id from players where team_id=? and slot in ('alpha','support','worker','prospect','tradition')", t)) >= 10 for t in ids.values()))
start = rows("select start_date s from leagues")[0]["s"]
check("season starts Dec 1", start == "2026-12-01")

# ---- hidden current-week team points ----
app.NOW_OVERRIDE = datetime(2026, 12, 1, 12, tzinfo=EST)
bo = ids["Bo"]
bonus_game = rows("select * from games where league_id=(select id from leagues where code='123456') and round=1 and (a=? or b=?)", bo, bo)[0]
with app.app.app_context():
    bonus_league = app.q("select * from leagues where code='123456'", one=True)
    before_bonus_view = app.matchup_view(bonus_league, bonus_game)
    bonus_base_score = app.team_score(bo)
    before_player_scores = rows("select sum(score) s from players where league_id=?", bonus_league["id"])[0]["s"]
bonus_page = mgrs["Bo"].get(L + "/secret-points")
check("hidden team-points page loads", bonus_page.status_code == 200 and "Points to add" in bonus_page.get_data(as_text=True))
mgrs["Bo"].post(L + "/secret-points", data={"team_id": str(bo), "points": "12.5"})
mgrs["Bo"].post(L + "/secret-points", data={"team_id": str(bo), "points": "2.5"})
with app.app.app_context():
    bonus_value = app.team_bonus(bonus_league["id"], bo, 1)
    after_bonus_view = app.matchup_view(bonus_league, bonus_game)
    before_sides = {x["tid"]: x for x in before_bonus_view["sides"]}
    after_sides = {x["tid"]: x for x in after_bonus_view["sides"]}
    after_player_scores = rows("select sum(score) s from players where league_id=?", bonus_league["id"])[0]["s"]
    bonus_expected_score = bonus_base_score + 15.0
    bonus_target_game_id = bonus_game["id"]
check("team bonuses add together and apply only to the selected team's current week",
      abs(bonus_value - 15.0) < 0.001
      and abs(after_sides[bo]["proj"] - before_sides[bo]["proj"] - 15.0) < 0.001
      and abs(after_sides[bonus_game["b"] if bonus_game["a"] == bo else bonus_game["a"]]["proj"]
              - before_sides[bonus_game["b"] if bonus_game["a"] == bo else bonus_game["a"]]["proj"]) < 0.001)
check("adding team points does not change any player scores", before_player_scores == after_player_scores)

# ---- owner score corrections and authorization ----
control = owner.get(L + "/owner/matchups")
with owner.session_transaction() as sess:
    edit_token = sess["matchup_edit_token"]
score_path = L + f"/owner/matchups/{bonus_target_game_id}"
side = "a" if bonus_game["a"] == bo else "b"
score_form = {"token": edit_token, "side": side, "score": "20.5"}
check("owner controls load and reject non-owners",
      control.status_code == 200 and mgrs["Bo"].get(L + "/owner/matchups").status_code == 403
      and mgrs["Bo"].post(score_path, data=score_form).status_code == 403
      and owner.post(score_path, data=dict(score_form, token="bad")).status_code == 403)
check("owner can set current released team score", owner.post(score_path, data=score_form).status_code == 302)
with app.app.app_context():
    check("corrected live team score is exact", app.team_score(bo, bonus_league, 1) == 20.5)
owner.post(score_path, data=dict(score_form, score="15"))
with app.app.app_context():
    check("repeated corrections replace the target rather than double count", app.team_score(bo, bonus_league, 1) == 15.0)

# ---- who can see what ----
app.NOW_OVERRIDE = datetime(2026, 12, 1, 12, tzinfo=EST)
g = rows("select * from games where round=1")
bo_game = next(x for x in g if ids["Bo"] in (x["a"], x["b"]))
other = next(x for x in g if x["id"] != bo_game["id"])
page = mgrs["Bo"].get(L + "/matchup").get_data(as_text=True)
others = [n for n, i in ids.items() if i in (other["a"], other["b"])]
shown = {int(x) for x in re.findall(r"roster\?team=(\d+)", page)}
check("current matchup page shows only my own matchup", shown == {bo_game["a"], bo_game["b"]})
check("other teams' current game details are hidden", mgrs["Bo"].get(f"{L}/game/{other['id']}").status_code == 302)
check("pool defaults to players without a team", "Players without a team" in mgrs["Bo"].get(L + "/pool").get_data(as_text=True))
check("pool 'all players' view works", mgrs["Bo"].get(L + "/pool?show=all&sort=rank").status_code == 200)

# ---- locks by release time ----
bo = ids["Bo"]
xs = rows("select * from players where team_id=? and holiday='Christmas' and slot in ('support','worker') limit 1", bo)[0]
app.NOW_OVERRIDE = datetime(2026, 12, 3, 20, 1, tzinfo=EST)
mgrs["Bo"].post(f"{L}/slot/{xs['id']}", data={"slot": ""})
check("released starter can't leave the lineup", rows("select slot s from players where id=?", xs["id"])[0]["s"] == xs["slot"])

# ---- lineups for future weeks ----
app.NOW_OVERRIDE = datetime(2026, 12, 1, 12, tzinfo=EST)
cy = ids["Cy"]
p = rows("select * from players where team_id=? and slot in ('support','worker') limit 1", cy)[0]
mgrs["Cy"].post(f"{L}/slot/{p['id']}", data={"slot": "", "round": "3"})
check("future lineup saved without changing this week", rows("select slot s from players where id=?", p["id"])[0]["s"] == p["slot"]
      and rows("select slot s from lineups where player_id=? and round=3", p["id"])[0]["s"] is None)
check("future tab renders", mgrs["Cy"].get(f"{L}/roster?round=3").status_code == 200)

# ---- trades ----
di, ann = ids["Di"], ids["Ann"]
dp = rows("select * from players where team_id=? limit 3", di)
ap = rows("select * from players where team_id=? and position!='Alpha' limit 1", ann)[0]
mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [ap["id"]], "get": [x["id"] for x in dp]})
t = rows("select * from trades order by id desc")[0]
mgrs["Di"].post(f"{L}/trade/{t['id']}/accept")
check("1-for-3 trade accepted", rows("select status s from trades where id=?", t["id"])[0]["s"] == "accepted")
n_ann = len(rows("select id from players where team_id=?", ann))
check("receiving team goes over 20 (temporary bench slot)", n_ann == 22)
s = rows("select slot s from players where team_id=? and slot in ('support','worker','alpha','prospect','tradition') limit 1", ann)
if s:
    pid = rows("select id from players where team_id=? and slot in ('support','worker','alpha','prospect','tradition') limit 1", ann)[0]["id"]
    mgrs["Ann"].post(f"{L}/slot/{pid}", data={"slot": ""})
    check("starters locked while over 20", rows("select slot s from players where id=?", pid)[0]["s"] is not None)
for x in rows("select id from players where team_id=? and slot is null limit 2", ann):
    mgrs["Ann"].post(f"{L}/drop/{x['id']}")
check("dropping back to 20 unlocks the lineup", len(rows("select id from players where team_id=?", ann)) == 20)
alpha = rows("select * from players where team_id=? and position='Alpha' limit 1", ann)
if alpha:
    mine = rows("select id from players where team_id=? limit 1 offset 5", di)[0]["id"]
    r = mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [alpha[0]["id"]], "get": [mine]})
    check("trading away an Alpha warns first", "warn=1" in r.headers.get("Location", ""))
bad = mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [dp[0]["id"]], "get": [dp[1]["id"]]}, follow_redirects=True)
check("can't offer a player you don't own", "only trade away players who are on your team" in bad.get_data(as_text=True))
# owner veto of a pending trade
# Explicitly choose a non-Alpha outgoing player so the Alpha-warning branch
# doesn't turn this veto/cancellation test into an unrelated redirect.
a2 = rows("select id from players where team_id=? and position!='Alpha' order by id limit 1", ann)[0]["id"]
d2 = rows("select id from players where team_id=? order by id limit 1", di)[0]["id"]
mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [a2], "get": [d2]})
t2 = rows("select * from trades order by id desc")[0]["id"]
mgrs["Bo"].post(f"{L}/trade/{t2}/veto")
check("only the owner can veto", rows("select status s from trades where id=?", t2)[0]["s"] == "pending")
owner.post(f"{L}/trade/{t2}/veto")
check("owner veto works", rows("select status s from trades where id=?", t2)[0]["s"] == "vetoed")
# pending trade cancels itself when the player leaves
mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [a2], "get": [d2]})
t3 = rows("select * from trades order by id desc")[0]["id"]
mgrs["Ann"].post(f"{L}/drop/{a2}")
run_advance()
check("trade cancels if the offered player is gone", rows("select status s from trades where id=?", t3)[0]["s"] == "cancelled")
# deadline: matchup 5, day 2, 11 pm
app.NOW_OVERRIDE = datetime(2026, 12, 1, 12, tzinfo=EST) + timedelta(days=16, hours=11, minutes=1)  # Dec 17 23:01
dl = app.fmt(datetime(2026, 12, 18, 23, tzinfo=EST))
with app.app.app_context():
    check("trade deadline is matchup 5, day 2, 11 pm", app.fmt(app.trade_deadline(app.q("select * from leagues", one=True))) == dl)

# accepted trades can be undone by the owner within a day
x1 = rows("select id from players where team_id=? and position!='Alpha' limit 1 offset 6", ann)[0]["id"]; y1 = rows("select id from players where team_id=? and position!='Alpha' limit 1 offset 6", di)[0]["id"]
app.NOW_OVERRIDE = datetime(2026, 12, 2, 12, tzinfo=EST)
mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [x1], "get": [y1]})
t4 = rows("select * from trades order by id desc")[0]["id"]
mgrs["Di"].post(f"{L}/trade/{t4}/accept")
moved = rows("select team_id t from players where id=?", x1)[0]["t"] == di
owner.post(f"{L}/trade/{t4}/veto")
check("owner can undo an accepted trade (players go back)", moved and rows("select team_id t from players where id=?", x1)[0]["t"] == ann)
# after the deadline no trades can be sent
app.NOW_OVERRIDE = datetime(2026, 12, 18, 23, 1, tzinfo=EST)
mgrs["Ann"].post(L + "/trade/propose", data={"to_team": di, "give": [x1], "get": [y1]})
check("no trades after the deadline", rows("select count(*) c from trades where status='pending'")[0]["c"] == 0)

# ---- scheduled draft, owner picks, 20-second clock ----
check("pick clock is 20 seconds", app.PICK_SECONDS == 20)
app.NOW_OVERRIDE = datetime(2026, 11, 28, 12, tzinfo=EST)
o3 = app.app.test_client()
when = "2026-11-29T18:30"
o3.post("/create", data={"code": "777777", "name": "Scheduled", "pin": "1234", "team": "T1", "team_pin": "1111", "size": "4", "draft_at": when})
S = "/l/777777"
others3 = []
for i, n in enumerate(["T2", "T3", "T4"]):
    c = app.app.test_client(); c.post(S + "/team/join", data={"name": n, "pin": "2222"}); others3.append(c)
others3[0].post(S + "/draft/schedule", data={"when": "2026-11-28T13:00"})
check("only the owner can change the draft time", rows("select draft_at a from leagues where code='777777'")[0]["a"].startswith("2026-11-29T18:30"))
o3.post(S + "/draft/schedule", data={"when": "2026-11-29T18:30"})
o3.get(S)
check("a full league waits for the scheduled time", rows("select draft_state s from leagues where code='777777'")[0]["s"] == "setup")
check("the schedule is shown to everyone", "Nov 29, 06:30 PM EST" in others3[0].get(S + "/draft").get_data(as_text=True))
app.NOW_OVERRIDE = datetime(2026, 11, 29, 18, 31, tzinfo=EST)
o3.get(S)
check("the draft starts at the scheduled time", rows("select draft_state s from leagues where code='777777'")[0]["s"] == "live")
dl = rows("select draft_deadline d from leagues where code='777777'")[0]["d"]
check("first pick has a 20-second clock", (datetime.fromisoformat(dl) - app.NOW_OVERRIDE).total_seconds() == 20)
with app.app.app_context():
    lg = app.q("select * from leagues where code='777777'", one=True)
    on_clock = app.on_clock(lg)[0]
t3 = {t["id"]: c for t, c in zip(rows("select * from teams where league_id=(select id from leagues where code='777777') and name!='T1' order by id"), others3)}
wrong = next(c for tid, c in t3.items() if tid != on_clock)
pool_id = rows("select id from players where league_id=(select id from leagues where code='777777') and team_id is null limit 1")[0]["id"]
check("a manager can't pick for another team", wrong.post(f"{S}/draft/pick/{pool_id}").status_code == 403)
o3.post(f"{S}/draft/pick/{pool_id}")
check("the owner can pick for the team on the clock", rows("select team_id t from players where id=?", pool_id)[0]["t"] == on_clock)
check("owner picks pass the clock to the next team", rows("select draft_pick p from leagues where code='777777'")[0]["p"] == 1)

# ---- practice draft (before the draft would be 'setup'; use a new league) ----
o2 = app.app.test_client()
o2.post("/create", data={"code": "654321", "name": "Practice", "pin": "1234", "team": "Zed", "team_pin": "1111", "size": "4"})
P = "/l/654321"
o2.post(P + "/practice/start")
for _ in range(60):
    pg = o2.get(P + "/practice").get_data(as_text=True)
    m = re.search(r"/practice/pick/(\d+)", pg)
    if not m:
        break
    o2.post(P + f"/practice/pick/{m.group(1)}")
check("practice draft finishes with a ranking", "Practice draft finished" in o2.get(P + "/practice").get_data(as_text=True))
check("practice draft doesn't touch the real league", rows("select count(*) c from players where league_id=(select id from leagues where code='654321') and team_id is not null")[0]["c"] == 0)
before = rows("select count(*) c from games")[0]["c"], rows("select sum(score) s from players")[0]["s"]
r = o2.post(P + "/practice-season")
check("practice season runs (owner only) and names a champion", r.status_code == 200 and "Champion:" in r.get_data(as_text=True))
check("practice season changed nothing real", before == (rows("select count(*) c from games")[0]["c"], rows("select sum(score) s from players")[0]["s"]))
check("non-owners can't run a practice season", mgrs["Bo"].post(L + "/practice-season").status_code == 403)

# ---- run the real season to the end ----
for rd in range(1, 9):
    d = datetime.fromisoformat(start).replace(tzinfo=EST) + timedelta(days=4 * (rd - 1) + 3, hours=23, minutes=1)
    app.NOW_OVERRIDE = d
    run_advance()
    if rd == 1:
        finalized_bonus_game = rows("select * from games where id=?", bonus_target_game_id)[0]
        finalized_bonus_score = finalized_bonus_game["score_a"] if finalized_bonus_game["a"] == bo else finalized_bonus_game["score_b"]
        check("team bonus carries into the finalized matchup score",
              abs(finalized_bonus_score - bonus_expected_score) < 0.001)
        opponent = finalized_bonus_game["score_b" if side == "a" else "score_a"]
        target = app.point_sum([opponent, 1])
        player_history = rows("select * from pscores order by player_id,round")
        check("owner can correct a finalized score", owner.post(score_path, data=dict(score_form, score=str(target))).status_code == 302)
        corrected = rows("select * from games where id=?", bonus_target_game_id)[0]
        with app.app.app_context():
            record = next(x for x in app.standings(bonus_league) if x["id"] == bo)
        check("corrected final score drives record and PF/PA, not player history",
              corrected["score_" + side] == target and record["w"] == 1 and record["pf"] == target
              and record["pa"] == opponent and player_history == rows("select * from pscores order by player_id,round"))
        record_path = L + f"/owner/records/{bo}"
        record_form = {"token": edit_token, "wins": "0", "losses": "1", "ties": "0"}
        check("non-owner cannot edit a record", mgrs["Bo"].post(record_path, data=record_form).status_code == 403)
        owner.post(record_path, data=record_form)
        with app.app.app_context():
            manual_record = next(x for x in app.standings(bonus_league) if x["id"] == bo)
        check("manual record does not change score or PF/PA", manual_record["l"] == 1 and manual_record["w"] == 0
              and manual_record["pf"] == target and manual_record["pa"] == opponent)
        owner.post(score_path, data=dict(score_form, score=str(finalized_bonus_score)))
    if rd == 2:
        with app.app.app_context():
            manual_record = next(x for x in app.standings(bonus_league) if x["id"] == bo)
        check("later results count on top of a manual record", manual_record["w"] + manual_record["l"] + manual_record["t"] == 2)
        owner.post(record_path, data={"token": edit_token, "reset": "1"})
        with app.app.app_context():
            restored = next(x for x in app.standings(bonus_league) if x["id"] == bo)
        check("reset restores automatic record", not restored.get("manual_record") and restored["w"] + restored["l"] + restored["t"] == 2)
check("all 8 matchups finalize by themselves", not rows("select * from games where final=0") and len(rows("select * from games")) == 15)
progression_runs = rows("select round from public.matchup_progression_runs "
                        "where league_id=(select id from leagues where code='123456') order by round")
check("each of the eight matchups records progression exactly once",
      [r["round"] for r in progression_runs] == list(range(1, 9)))
with app.app.app_context():
    test_league = app.q("select * from leagues where code='123456'", one=True)
    power_snapshot = rows("select id, power from players where league_id=?", test_league["id"])
    app.apply_matchup_progression(test_league["id"], 8)
    power_after_repeat = rows("select id, power from players where league_id=?", test_league["id"])
check("reapplying progression cannot change power twice", power_snapshot == power_after_repeat)
# The first league-page visit after a finalization automatically opens the summary.
auto_results = owner.get(L + "/last", follow_redirects=True)
check("new matchup progression screen opens automatically",
      auto_results.status_code == 200 and "Total upgrades" in auto_results.get_data(as_text=True))
progression_html = owner.get(L + "/progression/8").get_data(as_text=True)
check("progression results show position counts without player identities",
      "Total upgrades" in progression_html and "Total downgrades" in progression_html
      and "Santa Claus" not in progression_html and "Rudolph (Reindeer)" not in progression_html)
last_results = owner.get(L + "/last")
check("last matchup page lists every game",
      last_results.status_code == 200 and last_results.get_data(as_text=True).count("Matchup details") >= 1)
check("playoffs page shows the champion", "Champion:" in owner.get(L + "/playoffs").get_data(as_text=True))
for u in ["", "/roster", "/matchup", "/last", "/pool", "/trades", "/standings", "/playoffs", "/draft", "/values"]:
    check(f"page {u or '/'} loads", owner.get(L + u).status_code == 200)

check("health check endpoint answers", owner.get("/healthz").get_data(as_text=True) == "ok")
render_config = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "render.yaml")).read()
check("render.yaml has Supabase, health check and clock settings",
      all(x in render_config for x in [
          "healthCheckPath: /healthz", "DATABASE_URL", "FANTASY_TICKER",
          "generateValue: true", "--workers 1"
      ]) and "mountPath: /var/data" not in render_config)

print(f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
