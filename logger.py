"""Paper-only value-bet logger. Never places bets; only logs to a Google Form."""
import csv, html, json, os, sys, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.the-odds-api.com/v4/sports"
SPORT = "soccer_epl"
BOOKS = "nordicbet,pinnacle"
BASE_MARKETS = ("h2h", "totals")
STATE_FILE = "state.json"
CFG = json.load(open("config.json"))


def sports():
    """{odds-api sport key: league name for the sheet}. Extra leagues only when switched on in config.json."""
    out = {SPORT: "Premier League"}
    x = CFG.get("extra_leagues", {})
    if x.get("enabled"):
        out.update(x.get("leagues", {}))
    return out


def markets():
    """Odds API markets per poll. Extra markets (e.g. spreads = Asian handicap) only when switched on."""
    x = CFG.get("extra_markets", {})
    return BASE_MARKETS + tuple(m for m in (x.get("markets", []) if x.get("enabled") else []) if m not in BASE_MARKETS)


def credits_per_call():
    return len(markets())  # 1 credit per market per region (eu); bookmakers are in one region


def now():
    return datetime.now(timezone.utc)


def parse_t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def get(path, sport=SPORT, **params):
    params["apiKey"] = os.environ["ODDS_API_KEY"]
    url = f"{API}/{sport}/{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r), r.headers


METHODS = ("mult", "power", "shin")


def _bisect(f, lo, hi, n=100):
    """Root of a decreasing function f on [lo, hi]."""
    for _ in range(n):
        mid = (lo + hi) / 2
        if f(mid) > 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def fair_probs(prices, method="mult"):
    """prices: {outcome: decimal odds} -> margin-free probabilities.
    mult : divide the margin evenly (proportional). Overstates longshots.
    power: p_i = (1/odds_i)^k with k chosen so the p_i sum to 1. Takes more margin off longshots.
    shin : Shin (1993) model of insider trading; also takes more margin off longshots, a bit less than power.
    Falls back to mult when there is no margin to remove (overround <= 1)."""
    inv = {k: 1 / v for k, v in prices.items()}
    total = sum(inv.values())
    if method == "mult" or total <= 1:
        return {k: v / total for k, v in inv.items()}
    if method == "power":
        k = _bisect(lambda k: sum(q ** k for q in inv.values()) - 1, 1.0, 20.0)
        return {o: q ** k for o, q in inv.items()}
    if method == "shin":
        def probs(z):
            return {o: ((z * z + 4 * (1 - z) * q * q / total) ** 0.5 - z) / (2 * (1 - z)) for o, q in inv.items()}
        z = _bisect(lambda z: sum(probs(z).values()) - 1, 0.0, 0.5)
        return probs(z)
    raise ValueError(f"unknown fair-odds method {method!r}")


def method():
    """Fair-odds method used for decisions (value bets, lean pick, digest)."""
    return CFG.get("fair_method", "power")


def P(r):
    """Decision fair probability of a row."""
    return r.get(f"fair_prob_{method()}", r["fair_prob"])


def E(r):
    """Decision edge of a row (None when NordicBet has no price)."""
    return r.get(f"edge_{method()}", r["edge"])


def method_fields(nord, p_by_method, prefix=""):
    """{fair_prob_power: .., edge_power: .., ...} for every method (edge None without a NordicBet price)."""
    out = {}
    for m, p in p_by_method.items():
        out[f"{prefix}fair_prob_{m}"] = round(p, 5)
        out[f"{prefix}edge_{m}"] = round(nord * p - 1, 5) if nord else None
    return out


def market_prices(event, book, key, point=None):
    for b in event.get("bookmakers", []):
        if b["key"] != book:
            continue
        for m in b["markets"]:
            if m["key"] == key:
                outs = [o for o in m["outcomes"] if point is None or o.get("point") == point]
                return {o["name"]: o["price"] for o in outs}
    return {}


def fmt_point(p):
    return "0" if p == 0 else f"{p:+g}"


def spread_prices(event, book, home_point):
    """Asian handicap pair {home: odds at home_point, away: odds at -home_point}."""
    out = {}
    for b in event.get("bookmakers", []):
        if b["key"] != book:
            continue
        for m in b["markets"]:
            if m["key"] != "spreads":
                continue
            for o in m["outcomes"]:
                if o["name"] == event["home_team"] and o.get("point") == home_point:
                    out[o["name"]] = o["price"]
                elif o["name"] == event["away_team"] and o.get("point") == -home_point:
                    out[o["name"]] = o["price"]
    return out


def label(event, key, outcome, point):
    if key == "totals":
        return f"{outcome} {point}"
    if key == "spreads":
        if outcome == event["home_team"]:
            return f"AH Home {fmt_point(point)}"
        return f"AH Away {fmt_point(-point)}"
    if outcome == event["home_team"]:
        return "1X2 Home"
    if outcome == event["away_team"]:
        return "1X2 Away"
    return "1X2 Draw"


def all_rows(event, mkts=BASE_MARKETS):
    """Every outcome Pinnacle prices fully, with NordicBet odds/edge where available.
    fair_prob/edge = multiplicative (kept for continuity); fair_prob_<method>/edge_<method> for every method."""
    rows = []
    # Totals: 2.5 always, plus any other whole/half line (1.5, 3.5, ...) that NordicBet also prices.
    # The API returns every listed line for the same credits. Quarter lines are skipped (half-push).
    lines = {o.get("point") for b in event.get("bookmakers", []) if b["key"] == "nordicbet"
             for m in b["markets"] if m["key"] == "totals" for o in m["outcomes"]}
    pts = [2.5] + sorted(p for p in lines if p is not None and p != 2.5 and (p * 2) % 1 == 0)
    groups = (("h2h", None, 3),) + tuple(("totals", p, 2) for p in pts)
    if "spreads" in mkts:  # home handicap lines NordicBet prices; quarter lines skipped (half win/loss)
        hps = {o.get("point") for b in event.get("bookmakers", []) if b["key"] == "nordicbet"
               for m in b["markets"] if m["key"] == "spreads" for o in m["outcomes"] if o["name"] == event["home_team"]}
        groups += tuple(("spreads", p, 2) for p in sorted(p for p in hps if p is not None and (p * 2) % 1 == 0))
    for key, point, n in groups:
        if key == "spreads":
            pin, nor = spread_prices(event, "pinnacle", point), spread_prices(event, "nordicbet", point)
        else:
            pin = market_prices(event, "pinnacle", key, point)
            nor = market_prices(event, "nordicbet", key, point)
        if len(pin) != n:
            continue
        fp = {m: fair_probs(pin, m) for m in METHODS}
        for outcome, p in fp["mult"].items():
            nord = nor.get(outcome)
            rows.append(dict(market=label(event, key, outcome, point), nordic_odds=nord,
                             pinnacle_odds=pin[outcome], fair_prob=p,
                             edge=(nord * p - 1) if nord else None,
                             **method_fields(nord, {m: fp[m][outcome] for m in METHODS})))
    return rows


def totals_gap_rows(event, t, mins):
    """Raw totals lines (all points, quarter lines too) from both books when either lacks a full Over/Under 2.5 pair.
    A book with no totals at all gets one row with empty point/outcome/price."""
    raw = {}
    for book in ("pinnacle", "nordicbet"):
        raw[book] = [o for b in event.get("bookmakers", []) if b["key"] == book
                     for m in b["markets"] if m["key"] == "totals" for o in m["outcomes"]]
    missing = [b for b, outs in raw.items()
               if {o["name"] for o in outs if o.get("point") == 2.5} != {"Over", "Under"}]
    if not missing:
        return []
    base = dict(time=t.isoformat(), event_id=event["id"], kickoff=event["commence_time"], mins_to_kickoff=mins,
                match=f"{event['home_team']} - {event['away_team']}", missing="+".join(missing))
    return [dict(base, book=b, point=o.get("point"), outcome=o["name"], price=o["price"])
            for b, outs in raw.items() for o in outs] +            [dict(base, book=b) for b, outs in raw.items() if not outs]


def find_edges(event, min_edge, mkts=BASE_MARKETS):
    """Value rows under the decision method (config fair_method, default power)."""
    return [r for r in all_rows(event, mkts) if E(r) is not None and E(r) >= min_edge]


def local_date(kickoff):
    try:
        from zoneinfo import ZoneInfo
        return parse_t(kickoff).astimezone(ZoneInfo("Europe/Helsinki")).strftime("%Y-%m-%d")
    except Exception:
        return parse_t(kickoff).strftime("%Y-%m-%d")


def post_form(home, away, kickoff, market, odds, test=False, source="Model (paper)", league="Premier League"):
    url = os.environ["FORM_URL"]  # .../formResponse
    f = CFG["form_fields"]
    data = {
        f["date"] + "_year": local_date(kickoff)[:4],
        f["date"] + "_month": str(int(local_date(kickoff)[5:7])),
        f["date"] + "_day": str(int(local_date(kickoff)[8:10])),
        f["match"]: "TEST - DELETE THIS ROW" if test else f"{home} - {away}",
        f["league"]: "TEST" if test else league,
        f["market"]: market,
        f["bet_type"]: "Single",
        f["odds"]: f"{odds:.2f}",
        f["stake"]: "1",
        f["bookmaker"]: "NordicBet",
        f["source"]: source,
    }
    req = urllib.request.Request(url, urllib.parse.urlencode(data).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status < 400


SNAP_FILE, BETS_FILE, GAPS_FILE = "snapshots.csv", "bets.csv", "totals_gaps.csv"
GAP_COLS = ["time", "event_id", "match", "kickoff", "mins_to_kickoff", "missing", "book", "point", "outcome", "price"]
# fair_prob / edge = multiplicative (as before); the *_mult/_power/_shin columns were added at the end.
SNAP_COLS = ["time", "event_id", "match", "kickoff", "mins_to_kickoff", "market",
             "nordic_odds", "pinnacle_odds", "fair_prob", "edge",
             "fair_prob_mult", "edge_mult", "fair_prob_power", "edge_power", "fair_prob_shin", "edge_shin", "league"]
# open_* / close_* without a method suffix = multiplicative (Apps Script column L uses close_fair_odds, unchanged).
BET_COLS = ["key", "logged_at", "match", "kickoff", "market", "open_nordic_odds", "open_pinnacle_odds",
            "open_fair_prob", "open_edge", "close_time", "close_nordic_odds", "close_pinnacle_odds",
            "close_fair_prob", "close_fair_odds", "close_edge", "type", "late",
            "open_mins_to_kickoff", "fair_method", "league",
            "open_edge_mult", "open_edge_power", "open_edge_shin",
            "open_fair_prob_power", "open_fair_prob_shin",
            "close_fair_odds_power", "close_fair_odds_shin",
            "close_edge_mult", "close_edge_power", "close_edge_shin"]
# late: "" = logged live at the digest poll, "late" = logged after kickoff from the latest snapshot (missed poll),
# "backfill" = created afterwards from the snapshot nearest 60 min before kickoff. logged_at is then that snapshot's time.


# ---------- Telegram digest / alerts ----------
TG_LIMIT = 3800  # Telegram caps messages at 4096 chars


def tg_send(text, attempts=2):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID); skipping.")
        return False
    data = urllib.parse.urlencode(dict(chat_id=chat, text=text, parse_mode="HTML",
                                       disable_web_page_preview="true")).encode()
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30) as r:
                return r.status < 400
        except urllib.error.HTTPError as e:  # never print the URL: it contains the bot token
            print("Telegram send failed:", e.code, e.read().decode(errors="replace")[:200])
        except Exception as e:
            print("Telegram send failed:", type(e).__name__)
    return False


def notify(text, dry):
    if dry:
        print("[telegram dry-run]\n" + text)
        return True
    return tg_send(text)


def helsinki(dt):
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("Europe/Helsinki"))
    except Exception:  # no tz database: EEST from last Sun Mar 01:00 UTC to last Sun Oct 01:00 UTC
        def last_sun(m):
            d = datetime(dt.year, m, 31, 1, tzinfo=timezone.utc)
            return d - timedelta(days=(d.weekday() + 1) % 7)
        return dt.astimezone(timezone(timedelta(hours=3 if last_sun(3) <= dt < last_sun(10) else 2)))


def hhmm(kickoff):
    return helsinki(parse_t(kickoff)).strftime("%H:%M")


def short(market):
    return {"1X2 Home": "H", "1X2 Draw": "D", "1X2 Away": "A"}.get(market) or \
        market.replace("Over ", "O").replace("Under ", "U")


def first_odds_today(day):
    """{(event_id, market): first NordicBet odds seen on this Helsinki day} from snapshots.csv."""
    out = {}
    if os.path.exists(SNAP_FILE):
        for r in csv.DictReader(open(SNAP_FILE, newline="")):
            if r["nordic_odds"] and local_date(r["time"]) == day:
                out.setdefault((r["event_id"], r["market"]), float(r["nordic_odds"]))
    return out


def arrow(odds, first):
    if first is None or abs(odds - first) < 0.005:
        return ""
    return f" {'▲' if odds > first else '▼'}{abs(odds - first):.2f}"


def match_block(m, first):
    """m: dict(id, name, kickoff, rows). Star = best edge (diamond if even the best is negative)."""
    rows = m["rows"]
    fair = " · ".join(f"{short(r['market'])} {P(r) * 100:.0f}%" for r in rows)
    best = max((r for r in rows if r["nordic_odds"]), key=E, default=None)
    out = [f"<b>{html.escape(m['name'])}</b> · {hhmm(m['kickoff'])}", f"Pinnacle fair ({method()}): {fair}"]
    for r in rows:
        name = r["market"].replace("1X2 ", "")
        fo = f"{1 / P(r):.2f}"
        if not r["nordic_odds"]:
            out.append(f"▫️ {name}: no NordicBet price · fair {fo}")
            continue
        body = (f"{name} {r['nordic_odds']:.2f} · fair {fo} · {E(r) * 100:+.1f}%"
                f"{arrow(r['nordic_odds'], first.get((m['id'], r['market'])))}")
        if r is best:
            out.append(f"{'⭐' if E(r) >= 0 else '🔹'} <b>{body}</b>")
        else:
            out.append(f"▫️ {body}")
    return "\n".join(out)


def parlay_text(matches):
    """Best leg per match with edge >= 0 (legs from one match are mutually exclusive or correlated)."""
    legs = []
    for m in matches:
        ok = [r for r in m["rows"] if E(r) is not None and E(r) >= 0]
        if ok:
            legs.append((m, max(ok, key=E)))
    if not legs:
        return "no qualifying legs"
    if len(legs) == 1:
        return "only 1 qualifying leg - no parlay"
    odds = prob = 1.0
    for _, r in legs:
        odds *= r["nordic_odds"]
        prob *= P(r)
    lines = [f"• {html.escape(m['name'])}: {r['market'].replace('1X2 ', '')} @{r['nordic_odds']:.2f} "
             f"({E(r) * 100:+.1f}%)" for m, r in legs]
    lines.append(f"Combined @{odds:.2f} · fair {1 / prob:.2f} · <b>edge {(odds * prob - 1) * 100:+.1f}%</b>")
    return "\n".join(lines)


def build_digest(matches, first, min_edge, title):
    """Messages for one kickoff slot (split on match boundaries if too long)."""
    vb = [f"• {html.escape(m['name'])}: {r['market'].replace('1X2 ', '')} @{r['nordic_odds']:.2f} "
          f"(fair {1 / P(r):.2f}, <b>{E(r) * 100:+.1f}%</b>)"
          for m in matches for r in m["rows"] if E(r) is not None and E(r) >= min_edge]
    tail = (f"<b>Value bets ({min_edge * 100:.0f}%+)</b>\n" + ("\n".join(vb) if vb else "none") +
            f"\n\n<b>Value-only parlay</b> (best leg per match, edge ≥ 0)\n{parlay_text(matches)}")
    msgs, cur = [], title
    for b in [match_block(m, first) for m in matches] + [tail]:
        if len(cur) + len(b) + 2 > TG_LIMIT and cur != title:
            msgs.append(cur)
            cur = title + " (cont.)"
        cur += "\n\n" + b
    return msgs + [cur]


def alert_text(m, r, mins):
    return (f"🚨 <b>Value bet</b> · {html.escape(m['name'])}\n"
            f"{r['market']} · NordicBet <b>{r['nordic_odds']:.2f}</b> · fair {1 / P(r):.2f} ({method()}) · "
            f"edge <b>{E(r) * 100:+.1f}%</b>\n"
            f"Kickoff in {mins} min ({hhmm(m['kickoff'])})\n"
            f"Only bet if the odds are still this or better.")


def send_test_digest(dry=False):
    """Sample digest from the latest poll in snapshots.csv. Touches neither the form nor state.json."""
    if not os.path.exists(SNAP_FILE):
        sys.exit("snapshots.csv not found")
    rows = list(csv.DictReader(open(SNAP_FILE, newline="")))
    last = rows[-1]["time"]
    by_ev = {}
    for r in rows:
        if r["time"] == last:
            m = by_ev.setdefault(r["event_id"], dict(id=r["event_id"], name=r["match"],
                                                     kickoff=r["kickoff"], rows=[]))
            m["rows"].append(parse_snap(r))
    slots = {}
    for m in by_ev.values():
        slots.setdefault(m["kickoff"], []).append(m)
    first = first_odds_today(local_date(last))
    sent = 0
    for ko, ms in sorted(slots.items())[:3]:
        title = (f"🧪 <b>TEST digest</b> · KO {hhmm(ko)} (Helsinki)\n"
                 f"sample from snapshot {helsinki(parse_t(last)):%d.%m. %H:%M}")
        for text in build_digest(ms, first, CFG["min_edge"], title):
            sent += notify(text, dry)
    print(f"TEST telegram: {sent} message(s) sent")
    return sent > 0


def _f(x):
    return float(x) if x not in (None, "") else None


def parse_snap(r):
    """snapshots.csv row -> row dict like all_rows() returns (numbers as floats, method columns included)."""
    out = dict(market=r["market"], nordic_odds=_f(r["nordic_odds"]), pinnacle_odds=_f(r["pinnacle_odds"]),
               fair_prob=_f(r["fair_prob"]), edge=_f(r["edge"]))
    for m in METHODS:
        if r.get(f"fair_prob_{m}"):
            out[f"fair_prob_{m}"] = _f(r[f"fair_prob_{m}"])
            out[f"edge_{m}"] = _f(r.get(f"edge_{m}"))
    return out


def market_group(market):
    """Outcomes that are de-margined together: '1X2', a totals line ('2.5') or a handicap line."""
    if market.startswith("1X2"):
        return "1X2"
    if market.startswith("AH "):  # AH Home -0.5 pairs with AH Away +0.5
        side, pt = market.split()[1], float(market.split()[2])
        return "AH " + str(pt if side == "Home" else -pt)
    return market.split()[1]


def recompute_methods(rows):
    """Fill the per-method columns of snapshot rows (all rows of one poll) from their stored Pinnacle odds."""
    groups = {}
    for r in rows:
        groups.setdefault((r["event_id"], market_group(r["market"])), []).append(r)
    for g in groups.values():
        n = 3 if market_group(g[0]["market"]) == "1X2" else 2
        if len(g) != n or not all(r["pinnacle_odds"] for r in g):
            continue
        pin = {r["market"]: float(r["pinnacle_odds"]) for r in g}
        for m in METHODS:
            fp = fair_probs(pin, m)
            for r in g:
                nord = float(r["nordic_odds"]) if r["nordic_odds"] else None
                r.update(method_fields(nord, {m: fp[r["market"]]}))


def upgrade_snapshots():
    """One-off: snapshots.csv written before the method columns existed gets them, recomputed from the stored
    Pinnacle odds (all outcomes of a market are in the same poll). Old columns and rows are kept unchanged."""
    if not os.path.exists(SNAP_FILE):
        return
    with open(SNAP_FILE, newline="") as f:
        rd = csv.DictReader(f)
        if rd.fieldnames == SNAP_COLS:
            return
        rows = list(rd)
    polls = {}
    for r in rows:
        polls.setdefault(r["time"], []).append(r)
    for pr in polls.values():
        recompute_methods(pr)
    for r in rows:
        r.setdefault("league", "Premier League")
    with open(SNAP_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, SNAP_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"snapshots.csv upgraded: method columns added to {len(rows)} rows")


def append_snap(rows):
    new = not os.path.exists(SNAP_FILE)
    with open(SNAP_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, SNAP_COLS)
        if new:
            w.writeheader()
        w.writerows(rows)


def append_gaps(rows):
    if not rows:
        return
    new = not os.path.exists(GAPS_FILE)
    with open(GAPS_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, GAP_COLS)
        if new:
            w.writeheader()
        w.writerows(rows)


def write_bets(bets):
    with open(BETS_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, BET_COLS, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows({"type": "value", **b} for b in bets)


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except FileNotFoundError:
        return {"logged": [], "events": [], "events_at": None, "month": None,
                "calls": 0, "last_poll": None, "remaining": None, "bets": []}


def save(st, dry):
    if not dry:
        json.dump(st, open(STATE_FILE, "w"), indent=1)


def fair_odds(p):
    """Pinnacle fair (de-margined) decimal odds for a fair probability."""
    return round(1 / p, 4) if p else None


def close_fields(time, r):
    """Closing columns of a bet from a row of the last pre-kickoff poll (empty when the market vanished)."""
    if r is None:
        return {}
    out = dict(close_time=time, close_nordic_odds=r["nordic_odds"], close_pinnacle_odds=r["pinnacle_odds"],
               close_fair_prob=round(r["fair_prob"], 5), close_fair_odds=fair_odds(r["fair_prob"]),
               close_edge=None if r["edge"] is None else round(r["edge"], 5))
    for m in METHODS:
        if r.get(f"fair_prob_{m}"):
            if m != "mult":
                out[f"close_fair_odds_{m}"] = fair_odds(r[f"fair_prob_{m}"])
            out[f"close_edge_{m}"] = None if r.get(f"edge_{m}") is None else round(r[f"edge_{m}"], 5)
    return out


def open_fields(r, logged_at, kickoff):
    """Opening columns of a bet: odds, edge under every method, minutes before kickoff when it was found."""
    out = dict(open_nordic_odds=r["nordic_odds"], open_pinnacle_odds=r["pinnacle_odds"],
               open_fair_prob=round(r["fair_prob"], 5), open_edge=None if r["edge"] is None else round(r["edge"], 5),
               open_mins_to_kickoff=round((parse_t(kickoff) - parse_t(logged_at)).total_seconds() / 60))
    for m in METHODS:
        if r.get(f"fair_prob_{m}"):
            out[f"open_edge_{m}"] = None if r.get(f"edge_{m}") is None else round(r[f"edge_{m}"], 5)
            if m != "mult":
                out[f"open_fair_prob_{m}"] = round(r[f"fair_prob_{m}"], 5)
    return out


def pick_lean(rows):
    """Lean pick: the outcome with the highest edge (decision method) across all priced markets (even if negative)."""
    cands = [r for r in rows if E(r) is not None]
    return max(cands, key=E) if cands else None


def has_lean(st, event_id):
    return f"lean|{event_id}" in st["sent"] or \
        any(b["type"] == "lean" and b["key"].startswith(event_id + "|") for b in st["bets"])


def log_lean(st, event_id, name, kickoff, best, logged_at, close_time, close, dry, late="", league="Premier League"):
    """Post the lean pick to the form and record it. False if the POST failed (retried next run)."""
    lean_key, key = f"lean|{event_id}", f"{event_id}|{best['market']}"
    if key in st["logged"]:
        print("Lean skipped (already logged as value bet):", key)
        st["sent"].append(lean_key)
        return True
    print(f"LEAN BET ({late}):" if late else "LEAN BET:", key, best)
    home, away = name.split(" - ", 1)
    if not (dry or post_form(home, away, kickoff, best["market"], best["nordic_odds"], source="Model (lean)",
                             league=league)):
        print("Lean form POST failed; will retry next run.")
        return False
    st["sent"].append(lean_key)
    st["bets"].append(dict(key=key + "|lean", type="lean", logged_at=logged_at, match=name, kickoff=kickoff,
                           market=best["market"], late=late, fair_method=method(), league=league,
                           **open_fields(best, logged_at, kickoff), **close_fields(close_time, close)))
    return True


def snap_events():
    """{event_id: dict(id, name, kickoff, polls={poll time: [row dicts]})} from snapshots.csv, pre-kickoff polls only."""
    out = {}
    if os.path.exists(SNAP_FILE):
        for r in csv.DictReader(open(SNAP_FILE, newline="")):
            if parse_t(r["time"]) >= parse_t(r["kickoff"]):
                continue
            e = out.setdefault(r["event_id"], dict(id=r["event_id"], name=r["match"], kickoff=r["kickoff"], polls={},
                                                   league=r.get("league") or "Premier League"))
            e["polls"].setdefault(r["time"], []).append(parse_snap(r))
    return out


def last_poll(e):
    k = max(e["polls"], key=parse_t)
    return k, e["polls"][k]


def late_leans(st, t, dry):
    """Matches that kicked off without a lean row (missed poll): log from the latest pre-kickoff snapshot, marked late."""
    horizon = t - timedelta(hours=CFG["late_lookback_hours"])
    for e in snap_events().values():
        if not horizon <= parse_t(e["kickoff"]) <= t or has_lean(st, e["id"]):
            continue
        when, rows = last_poll(e)
        best = pick_lean(rows)
        if best is None:
            st["sent"].append(f"lean|{e['id']}")  # nothing priced by both books: don't re-check every run
        else:
            log_lean(st, e["id"], e["name"], e["kickoff"], best, when, when, best, dry, late="late", league=e["league"])
        save(st, dry)


def backfill(st, dry):
    """One-off: lean rows for every match since CFG['backfill_since'] without one, from the snapshot nearest 60 min
    before kickoff (same pick rule), closing odds from the last pre-kickoff snapshot."""
    n = 0
    for e in sorted(snap_events().values(), key=lambda e: e["kickoff"]):
        ko = parse_t(e["kickoff"])
        if e["kickoff"][:10] < CFG["backfill_since"] or ko > now() or has_lean(st, e["id"]):
            continue
        when = min(e["polls"], key=lambda k: abs((ko - parse_t(k)).total_seconds() - 3600))
        best = pick_lean(e["polls"][when])
        if best is None:
            print("No priced outcome, skipping:", e["name"])
            continue
        end, end_rows = last_poll(e)
        close = next((r for r in end_rows if r["market"] == best["market"]), None)
        if log_lean(st, e["id"], e["name"], e["kickoff"], best, when, end, close, dry, late="backfill",
                    league=e["league"]):
            n += 1
        save(st, dry)
    print(f"Backfill: {n} lean row(s) added.")


def migrate_bets(st):
    """Bets logged before close_fair_odds existed: derive it from their closing fair probability.
    Bets logged before the power/Shin columns existed: recompute them from snapshots.csv (the poll the bet was
    logged at, and its closing poll). Existing values are never changed; only missing fields are filled."""
    for b in st["bets"]:
        if not b.get("close_fair_odds") and b.get("close_fair_prob"):
            b["close_fair_odds"] = fair_odds(float(b["close_fair_prob"]))
        if b.get("open_mins_to_kickoff") in (None, "") and b.get("logged_at"):
            b["open_mins_to_kickoff"] = round((parse_t(b["kickoff"]) - parse_t(b["logged_at"])).total_seconds() / 60)
        b.setdefault("league", "Premier League")
    todo = [b for b in st["bets"] if b.get("open_edge_power") in (None, "") or
            (b.get("close_time") and b.get("close_fair_odds_power") in (None, ""))]
    if not todo:
        return
    index = {}
    for e in snap_events().values():
        for t, rows in e["polls"].items():
            for r in rows:
                index[(e["id"], t, r["market"])] = r
    for b in todo:
        eid = b["key"].split("|")[0]
        r = index.get((eid, b.get("logged_at"), b.get("market")))
        if r and r.get("fair_prob_power") is not None and b.get("open_edge_power") in (None, ""):
            for k, v in open_fields(r, b["logged_at"], b["kickoff"]).items():
                if k.startswith(("open_edge_", "open_fair_prob_")):
                    b[k] = v
        c = index.get((eid, b.get("close_time"), b.get("market")))
        if c and c.get("fair_prob_power") is not None and b.get("close_fair_odds_power") in (None, ""):
            for k, v in close_fields(b["close_time"], c).items():
                if k.endswith(("_power", "_shin", "_mult")):
                    b[k] = v


def poll_gap_minutes(window, t):
    """Minimum gap between polls: dense (every run) while any match is 15-75 min from kickoff, when lineups come out
    and Pinnacle moves; the normal gap otherwise."""
    lo, hi = CFG.get("dense_window_minutes", [15, 75])
    if any(lo * 60 <= (parse_t(e["t"]) - t).total_seconds() <= hi * 60 for e in window):
        return CFG.get("dense_poll_gap_minutes", CFG["min_poll_gap_minutes"])
    return CFG["min_poll_gap_minutes"]


def refresh_schedule(st, t):
    """Schedule cache: /events costs no credits; refreshed every few hours (and when the league set changes)."""
    want = sorted(sports())
    stale = not st["events_at"] or t - parse_t(st["events_at"]) > timedelta(hours=CFG["schedule_refresh_hours"])
    if not stale and st.get("events_sports", [SPORT]) == want:
        return
    evs = []
    for sp in want:
        ev, _ = get("events", sport=sp)
        evs += [{"id": e["id"], "t": e["commence_time"], "sport": sp} for e in ev]
    st.update(events=evs, events_at=t.isoformat(), events_sports=want)


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    st = load_state()
    st.setdefault("bets", [])
    st.setdefault("sent", [])  # alert|<key>, lean|<event>, digest|<kickoff>: never repeat these
    t = now()
    month = t.strftime("%Y-%m")
    if st["month"] != month:
        st.update(month=month, calls=0, credits=0)
    st.setdefault("credits", st["calls"] * 2)  # credits used this month (every call cost 2 credits before)

    if not dry:
        upgrade_snapshots()
    migrate_bets(st)
    late_leans(st, t, dry)  # before any early return: a missed lean is logged on the next run
    if not dry:
        write_bets(st["bets"])

    refresh_schedule(st, t)
    window = [e for e in st["events"]
              if t < parse_t(e["t"]) <= t + timedelta(hours=CFG["window_hours"])]
    if not window:
        print("No kickoff within window; skipping (0 credits).")
        return save(st, dry)

    gap = poll_gap_minutes(window, t)
    if st["last_poll"] and t - parse_t(st["last_poll"]) < timedelta(minutes=gap - 1):
        print(f"Throttled by poll gap ({gap} min).")
        return save(st, dry)

    by_sport = {}
    for e in window:
        by_sport.setdefault(e.get("sport", SPORT), []).append(e)
    leagues, mk = sports(), markets()
    snaps, matches, gaps = [], [], []
    lo, hi = CFG["digest_window_minutes"]
    first = first_odds_today(local_date(t.isoformat()))  # first NordicBet odds per match/market today
    polled = False
    for sp, evs in sorted(by_sport.items()):
        cost = credits_per_call()
        if st["credits"] + cost > CFG["monthly_credit_cap"] or \
                (st["remaining"] is not None and st["remaining"] <= CFG["reserve_credits"]):
            print(f"Credit budget exhausted; skipping {sp}.")
            continue
        odds, hdr = get("odds", sport=sp, bookmakers=BOOKS, markets=",".join(mk), oddsFormat="decimal",
                        eventIds=",".join(e["id"] for e in evs))
        polled = True
        st["calls"] += 1
        st["credits"] += cost
        rem = hdr.get("x-requests-remaining")
        st["remaining"] = int(float(rem)) if rem is not None else st["remaining"]
        print(f"{sp}: credits remaining {st['remaining']}, used this month {st['credits']}")
        league = leagues.get(sp, sp)

        for ev in odds:
            mins = round((parse_t(ev["commence_time"]) - t).total_seconds() / 60)
            name = f"{ev['home_team']} - {ev['away_team']}"
            rows = all_rows(ev, mk)
            gaps += totals_gap_rows(ev, t, mins)
            m = dict(id=ev["id"], name=name, kickoff=ev["commence_time"], rows=rows)
            matches.append(m)
            for r in rows:
                key = f"{ev['id']}|{r['market']}"
                edge = None if r["edge"] is None else round(r["edge"], 5)
                snaps.append(dict(time=t.isoformat(), event_id=ev["id"], kickoff=ev["commence_time"],
                                  match=name, mins_to_kickoff=mins, market=r["market"],
                                  nordic_odds=r["nordic_odds"], pinnacle_odds=r["pinnacle_odds"],
                                  fair_prob=round(r["fair_prob"], 5), edge=edge, league=league,
                                  **{k: v for k, v in r.items() if k.startswith(("fair_prob_", "edge_"))}))
                # logged bets (value and lean) keep their closing odds updated; the last pre-kickoff snapshot wins
                for bet in st["bets"]:
                    if bet["key"].removesuffix("|lean") == key:
                        bet.update(close_fields(t.isoformat(), r))
                if E(r) is None or E(r) < CFG["min_edge"] or key in st["logged"]:
                    continue
                print("PAPER BET:", key, r)
                if dry or post_form(ev["home_team"], ev["away_team"], ev["commence_time"],
                                    r["market"], r["nordic_odds"], league=league):
                    st["logged"].append(key)  # mark only after a successful log
                    st["bets"].append(dict(key=key, type="value", logged_at=t.isoformat(), match=name,
                                           kickoff=ev["commence_time"], market=r["market"], fair_method=method(),
                                           league=league, **open_fields(r, t.isoformat(), ev["commence_time"])))
                    save(st, dry)  # persist right after the POST so a later crash can't cause a re-log
                    if f"alert|{key}" not in st["sent"] and notify(alert_text(m, r, mins), dry):
                        st["sent"].append(f"alert|{key}")
                        save(st, dry)
                else:
                    print("Form POST failed; will retry next run.")

            # lean bet: first poll in the digest window (45-75 min before kickoff), so later polls measure closing value
            secs = (parse_t(ev["commence_time"]) - t).total_seconds()
            best = pick_lean(rows)
            if best and lo * 60 <= secs <= hi * 60 and f"lean|{ev['id']}" not in st["sent"]:
                log_lean(st, ev["id"], name, ev["commence_time"], best, t.isoformat(), t.isoformat(), best, dry,
                         league=league)
                save(st, dry)
    if polled:
        st["last_poll"] = t.isoformat()

    # digest: one message per kickoff slot, on the first poll 45-75 min before kickoff
    slots = {}
    for m in matches:
        secs = (parse_t(m["kickoff"]) - t).total_seconds()
        if lo * 60 <= secs <= hi * 60 and m["rows"] and f"digest|{m['kickoff']}" not in st["sent"]:
            slots.setdefault(m["kickoff"], []).append(m)
    for ko, ms in sorted(slots.items()):
        mins = round((parse_t(ko) - t).total_seconds() / 60)
        title = f"📅 <b>Matchday digest</b> · KO {hhmm(ko)} (Helsinki) · in {mins} min"
        if any([notify(text, dry) for text in build_digest(ms, first, CFG["min_edge"], title)]):
            st["sent"].append(f"digest|{ko}")
            save(st, dry)

    if not dry:
        append_snap(snaps)
        append_gaps(gaps)
        write_bets(st["bets"])
    save(st, dry)


if __name__ == "__main__":
    if "--test-telegram" in sys.argv:
        sys.exit(0 if send_test_digest() else 1)
    elif "--backfill" in sys.argv:
        dry = os.environ.get("DRY_RUN") == "1"
        _st = load_state()
        _st.setdefault("bets", [])
        _st.setdefault("sent", [])
        if not dry:
            upgrade_snapshots()
        migrate_bets(_st)
        backfill(_st, dry)
        if not dry:
            write_bets(_st["bets"])
            save(_st, False)
    elif "--test-form" in sys.argv:
        ok = post_form("TEST", "TEST", now().isoformat(), "Over 2.5", 1.0, test=True)
        print("TEST form submission:", "OK" if ok else "FAILED")
    else:
        main()
