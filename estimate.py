"""Estimate monthly credit use from the free /events schedule (costs 0 credits).
Uses the polling rules in config.json: normal gap, plus every run (dense gap) 15-75 min before a kickoff.
Usage: ODDS_API_KEY=... python estimate.py [gap_minutes=config min_poll_gap_minutes]"""
import sys
from datetime import timedelta
import logger

gap = int(sys.argv[1]) if len(sys.argv) > 1 else logger.CFG["min_poll_gap_minutes"]
ks = []
for sp in logger.sports():
    ev, _ = logger.get("events", sport=sp)
    ks += [logger.parse_t(e["commence_time"]) for e in ev]
ks.sort()
if not ks:
    sys.exit("no upcoming events")
t = ks[0] - timedelta(hours=3)
t = t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)
polls, last = 0, None
while t <= ks[-1]:
    win = [{"t": k.isoformat()} for k in ks if t < k <= t + timedelta(hours=3)]
    g = logger.poll_gap_minutes(win, t) if win else gap
    if g == logger.CFG["min_poll_gap_minutes"]:
        g = gap
    if win and (last is None or (t - last).total_seconds() >= g * 60):
        polls += 1
        last = t
    t += timedelta(minutes=15)
days = max((ks[-1] - ks[0]).days, 1)
c = logger.credits_per_call() * len(logger.sports())  # upper bound: one call per league per poll
print(f"{len(ks)} fixtures over {days}d; polls={polls}; credits<={polls * c}; "
      f"~{polls * c * 30 / days:.0f}/month at {gap}-min spacing (+ every run 15-75 min before kickoff)")
