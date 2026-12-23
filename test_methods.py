"""Tests for the fair-odds methods, dense polling, extra markets/leagues switches and data migration."""
import copy, csv, json, os, shutil, tempfile
from datetime import datetime, timedelta, timezone
import logger

# --- fair-odds methods -------------------------------------------------------------------------------------------
pin = {"H": 1.45, "D": 4.6, "A": 7.5}           # strong favourite, ~2.9% margin
fp = {m: logger.fair_probs(pin, m) for m in logger.METHODS}
for m, p in fp.items():
    assert abs(sum(p.values()) - 1) < 1e-9, (m, p)
# power and Shin take more margin off the longshot than multiplicative does, and less off the favourite
assert fp["power"]["A"] < fp["shin"]["A"] < fp["mult"]["A"], fp
assert fp["power"]["H"] > fp["mult"]["H"] and fp["shin"]["H"] > fp["mult"]["H"], fp
# no margin -> every method returns the plain implied probabilities
even = {"Over": 2.0, "Under": 2.0}
assert all(abs(logger.fair_probs(even, m)["Over"] - 0.5) < 1e-9 for m in logger.METHODS)
# known value: Shin on a symmetric 2-way market equals the even split
sym = {"Over": 1.9, "Under": 1.9}
assert abs(logger.fair_probs(sym, "shin")["Over"] - 0.5) < 1e-9 and abs(logger.fair_probs(sym, "power")["Over"] - 0.5) < 1e-9
print("ok methods")

# --- value decision uses power: a longshot "edge" that only exists under multiplicative is not a value bet -------------
ev = {"id": "x", "home_team": "A", "away_team": "B", "commence_time": "2026-12-19T15:00:00Z", "bookmakers": [
    {"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [
        {"name": "A", "price": 1.2}, {"name": "Draw", "price": 7.4}, {"name": "B", "price": 11.29}]}]},
    {"key": "nordicbet", "markets": [{"key": "h2h", "outcomes": [
        {"name": "A", "price": 1.17}, {"name": "Draw", "price": 7.0}, {"name": "B", "price": 12.5}]}]}]}
rows = {r["market"]: r for r in logger.all_rows(ev)}
away = rows["1X2 Away"]
assert away["edge_mult"] >= 0.03 and away["edge_power"] < 0.03, away
logger.CFG["fair_method"] = "power"
assert logger.find_edges(ev, 0.03) == []
logger.CFG["fair_method"] = "mult"
assert [r["market"] for r in logger.find_edges(ev, 0.03)] == ["1X2 Away"]
logger.CFG["fair_method"] = "power"
print("ok decision method")

# --- dense polling window -------------------------------------------------------------------------------------------
T = datetime(2026, 12, 19, 13, 0, tzinfo=timezone.utc)
w = [{"id": "x", "t": "2026-12-19T15:00:00Z"}]
assert logger.poll_gap_minutes(w, T) == logger.CFG["min_poll_gap_minutes"]            # 120 min before
assert logger.poll_gap_minutes(w, T + timedelta(minutes=60)) == logger.CFG["dense_poll_gap_minutes"]  # 60 min before
assert logger.poll_gap_minutes(w, T + timedelta(minutes=110)) == logger.CFG["min_poll_gap_minutes"]  # 10 min before
print("ok dense window")

# --- extras are off by default; switching them on adds leagues/markets ---------------------------------------------------
assert logger.sports() == {"soccer_epl": "Premier League"} and logger.markets() == ("h2h", "totals")
assert logger.credits_per_call() == 2
cfg = copy.deepcopy(logger.CFG)
logger.CFG["extra_leagues"]["enabled"] = True
logger.CFG["extra_markets"]["enabled"] = True
assert "soccer_efl_champ" in logger.sports() and logger.markets() == ("h2h", "totals", "spreads")
assert logger.credits_per_call() == 3
logger.CFG.clear(); logger.CFG.update(cfg)
# Asian handicap rows: half/whole lines both books price; quarter lines skipped
ev2 = copy.deepcopy(ev)
ev2["bookmakers"][0]["markets"].append({"key": "spreads", "outcomes": [
    {"name": "A", "price": 1.95, "point": -1.5}, {"name": "B", "price": 1.95, "point": 1.5},
    {"name": "A", "price": 1.9, "point": -1.25}, {"name": "B", "price": 2.0, "point": 1.25}]})
ev2["bookmakers"][1]["markets"].append({"key": "spreads", "outcomes": [
    {"name": "A", "price": 2.05, "point": -1.5}, {"name": "B", "price": 1.8, "point": 1.5},
    {"name": "A", "price": 1.9, "point": -1.25}, {"name": "B", "price": 1.9, "point": 1.25}]})
mk = {r["market"]: r for r in logger.all_rows(ev2, ("h2h", "totals", "spreads"))}
assert "AH Home -1.5" in mk and "AH Away +1.5" in mk and not any("1.25" in k for k in mk), mk.keys()
assert abs(mk["AH Home -1.5"]["fair_prob_power"] - 0.5) < 1e-9
assert not any(k.startswith("AH") for k in {r["market"] for r in logger.all_rows(ev2)})  # off by default
assert logger.market_group("AH Home -1.5") == logger.market_group("AH Away +1.5")
print("ok extras")

# --- migration: old snapshots.csv gets method columns; old bets get power/Shin edges and minutes before kickoff ------
here = os.getcwd()
tmp = tempfile.mkdtemp()
os.chdir(tmp)
OLD = ["time", "event_id", "match", "kickoff", "mins_to_kickoff", "market", "nordic_odds", "pinnacle_odds", "fair_prob", "edge"]
t1, t2, ko = "2026-12-19T13:00:00+00:00", "2026-12-19T14:30:00+00:00", "2026-12-19T15:00:00Z"
def old_rows(t, pins, nords):
    p = logger.fair_probs(dict(zip(["1X2 Home", "1X2 Draw", "1X2 Away"], pins)))
    return [dict(time=t, event_id="x", match="A - B", kickoff=ko, mins_to_kickoff=0, market=m, nordic_odds=n,
                 pinnacle_odds=pi, fair_prob=round(p[m], 5), edge=round(n * p[m] - 1, 5))
            for m, pi, n in zip(["1X2 Home", "1X2 Draw", "1X2 Away"], pins, nords)]
with open("snapshots.csv", "w", newline="") as f:
    wr = csv.DictWriter(f, OLD); wr.writeheader()
    wr.writerows(old_rows(t1, [1.2, 7.4, 11.29], [1.17, 7.0, 12.5]) + old_rows(t2, [1.19, 7.6, 12.5], [1.17, 7.0, 14.5]))
logger.upgrade_snapshots()
snap = list(csv.DictReader(open("snapshots.csv")))
assert list(snap[0].keys()) == logger.SNAP_COLS and all(r["edge_power"] for r in snap)
assert snap[0]["edge"] == old_rows(t1, [1.2, 7.4, 11.29], [1.17, 7.0, 12.5])[0]["edge"].__str__()  # old values untouched
st = {"bets": [dict(key="x|1X2 Away", type="value", logged_at=t1, match="A - B", kickoff=ko, market="1X2 Away",
                    open_nordic_odds=12.5, open_edge=0.0696, close_time=t2, close_fair_odds=12.89)]}
logger.migrate_bets(st)
b = st["bets"][0]
assert b["open_mins_to_kickoff"] == 120 and b["open_edge"] == 0.0696 and b["close_fair_odds"] == 12.89
assert b["open_edge_power"] < 0.03 < b["open_edge_mult"], b
assert b["close_fair_odds_power"] > b["close_fair_odds"], b   # power puts the longshot's fair odds higher
logger.write_bets(st["bets"])
assert list(csv.DictReader(open("bets.csv")))[0]["open_edge_shin"]
os.chdir(here)
shutil.rmtree(tmp)
print("ok migration")
