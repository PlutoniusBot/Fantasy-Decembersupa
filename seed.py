"""Refresh an existing league's player pool (new leagues fill themselves automatically).

Usage:  python seed.py LEAGUECODE
Adds any missing players, renames older names, and gives every player their positions
and 2 or 3 activities. Points and drifted powers are never overwritten.
"""
import sys
import app
from players_data import all_players

RENAMES = {"Christmas": {"Mr. Claus": "Santa Claus"},
           "New Years": {f"{c} Firework": f"Large {c} Firework" for c in
                         ["Red", "Orange", "Gold", "Yellow", "Lime Green", "Emerald", "Turquoise",
                          "Sky Blue", "Royal Blue", "Purple", "Magenta", "Hot Pink", "Silver", "White"]}}


def main(code):
    with app.app.app_context():
        league = app.q("select * from leagues where code=?", (code,), one=True)
        if not league:
            sys.exit(f"No league with code {code}")
        lid = league["id"]
        for holiday, olds in RENAMES.items():
            for old, new in olds.items():
                if app.q("select 1 from players where league_id=? and holiday=? and name=?", (lid, holiday, old), one=True) \
                   and not app.q("select 1 from players where league_id=? and holiday=? and name=?", (lid, holiday, new), one=True):
                    app.ex("update players set name=? where league_id=? and holiday=? and name=?", (new, lid, holiday, old))
        added = updated = 0
        for holiday, name, position, power in all_players():
            unit = "|".join(app.units_for(name))
            row = app.q("select id, position from players where league_id=? and holiday=? and name=?", (lid, holiday, name), one=True)
            if row and row["position"] != position:
                app.ex("update players set position=?, power=?, slot=null, unit=? where id=?", (position, power, unit, row["id"]))
                updated += 1
            elif row:
                app.ex("update players set power=coalesce(power, ?), unit=? where id=?", (power, unit, row["id"]))
                updated += 1
            else:
                app.ex("insert into players(league_id,name,holiday,position,power,unit) values(?,?,?,?,?,?)",
                       (lid, name, holiday, position, power, unit))
                added += 1
        print(f"{added} players added, {updated} already there")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python seed.py LEAGUECODE")
    main(sys.argv[1])
