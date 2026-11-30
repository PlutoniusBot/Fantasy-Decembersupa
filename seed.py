"""Replace an existing league's player pool with the authoritative list.

Usage: python seed.py LEAGUECODE

This is intended for leagues that have not drafted any players. It refuses to
run if any player is assigned to a team or roster slot.
"""
import sys
import app
from players_data import all_players


def main(code):
    with app.app.app_context():
        league = app.q("select * from leagues where code=?", (code,), one=True)
        if not league:
            sys.exit(f"No league with code {code}")

        lid = league["id"]
        if league["draft_state"] != "setup":
            sys.exit("Stopped: the player pool can only be replaced before the draft starts.")
        # team_id is the authoritative roster assignment. A slot by itself may
        # be a stale/legacy bench marker on an unassigned free agent.
        assigned = app.q(
            "select count(*) as n from players where league_id=? and team_id is not null",
            (lid,), one=True)
        if assigned and assigned["n"]:
            sys.exit(
                f"Stopped: {assigned['n']} players are still assigned to teams. "
                "No players were changed."
            )

        players = list(all_players())
        if len(players) != 227:
            sys.exit(f"Expected 227 source players, found {len(players)}. No players were changed.")

        # Remove the old free-agent pool, then insert the exact supplied list.
        # The schema cascades this deletion to any player score/lineup rows.
        # Replace the pool atomically: if an insert fails, the old pool remains.
        database = app.db()
        try:
            database.execute("delete from players where league_id=?", (lid,))
            database.executemany(
                "insert into players(league_id,name,holiday,position,power,unit) "
                "values(?,?,?,?,?,?)",
                [(lid, name, holiday, position, power, "|".join(app.units_for(name)))
                 for holiday, name, position, power in players],
            )
            database.commit()
        except Exception:
            database.connection.rollback()
            raise
        print(f"Replaced the league player pool with {len(players)} players.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python seed.py LEAGUECODE")
    main(sys.argv[1])
