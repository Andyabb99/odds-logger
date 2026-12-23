"""Report on the Bets tab: per Source and per fair-odds method.

Usage (Windows: py instead of python):
  1. In the Bet_tracker sheet, open the Bets tab, File > Download > Comma-separated values (.csv).
  2. python analyze.py "Bet_tracker - Bets.csv"
     python analyze.py "Bet_tracker - Bets.csv" --bets-csv bets.csv   # fill empty M-T cells from the bot's bets.csv

Reads columns by header name, so it works with the sheet as it is (A-L) and with the research columns M-T.
Only reads; never writes to the sheet.

CLV = my odds / closing odds - 1, against:
  mult  : column L  "Closing odds"      (Pinnacle fair close, multiplicative; same as the Dashboard)
  power : column R  "Fair close power"
  shin  : column S  "Fair close shin"
  NB    : column M  "NordicBet close"   (NordicBet's own closing odds)
"""
import argparse, csv, math, sys
from collections import OrderedDict
from datetime import datetime

METHODS = OrderedDict([("mult", "Closing odds"), ("power", "Fair close power"), ("shin", "Fair close shin")])
EDGE_COL = {"mult": "Edge mult", "power": "Edge power", "shin": "Edge shin"}
NB_COL, MINS_COL = "NordicBet close", "Found (min before KO)"
MIN_EDGE = 0.03


def num(x):
    try:
        return float(str(x or "").strip().replace(",", "."))
    except ValueError:
        return None


def pct_num(x):
    """Edge cells may be exported as '4.3%' or 0.043."""
    s = str(x or "").strip()
    if s.endswith("%"):
        v = num(s[:-1])
        return None if v is None else v / 100
    return num(s)


def profit(row):
    odds, stake, res = num(row.get("Odds")), num(row.get("Stake")), str(row.get("Result", "")).strip().upper()
    if odds is None or stake is None or not res:
        return None
    return {"W": stake * (odds - 1), "L": -stake, "HW": stake * (odds - 1) / 2, "HL": -stake / 2}.get(res, 0.0)


def mean_se(xs):
    if not xs:
        return None, None
    m = sum(xs) / len(xs)
    if len(xs) < 2:
        return m, None
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
    return m, sd / math.sqrt(len(xs))


def clv_stats(rows, col):
    xs = []
    for r in rows:
        o, c = num(r.get("Odds")), num(r.get(col))
        if o and c and c > 1:
            xs.append(o / c - 1)
    m, se = mean_se(xs)
    beat = sum(x > 0 for x in xs) / len(xs) if xs else None
    return len(xs), m, se, beat


def fmt(v, pct=True, d=1):
    if v is None:
        return "-"
    return f"{v * 100:+.{d}f}%" if pct else f"{v:.{d}f}"


def clv_line(label, rows, col):
    n, m, se, beat = clv_stats(rows, col)
    band = f" ± {se * 200:.1f}" if se else ""
    verdict = ""
    if se and n >= 20:
        verdict = "  clearly > 0" if m - 2 * se > 0 else ("  clearly < 0" if m + 2 * se < 0 else "  not yet clear")
    return f"    {label:<24} n={n:<4} avg CLV {fmt(m)}{band:<9} beat close {fmt(beat, d=0) if beat is not None else '-':>5}{verdict}"


def fill_from_bets_csv(rows, path):
    """Empty research cells are filled from bets.csv (matched on match + market + date), like the Apps Script does."""
    fields = {NB_COL: "close_nordic_odds", MINS_COL: "open_mins_to_kickoff", "Edge mult": "open_edge_mult",
              "Edge power": "open_edge_power", "Edge shin": "open_edge_shin",
              "Fair close power": "close_fair_odds_power", "Fair close shin": "close_fair_odds_shin",
              "Fair method": "fair_method"}
    bot_only = {MINS_COL, "Edge mult", "Edge power", "Edge shin", "Fair method"}
    idx = {}
    for b in csv.DictReader(open(path, newline="", encoding="utf-8")):
        idx.setdefault((b["match"].strip().lower(), b["market"].strip().lower()), []).append(b)
    n = 0
    for r in rows:
        cands = idx.get((str(r.get("Match", "")).strip().lower(), str(r.get("Market", "")).strip().lower()), [])
        d = parse_date(r.get("Match date"))
        cands = [b for b in cands if d is None or abs((datetime.fromisoformat(b["kickoff"][:10]) - d).days) <= 1]
        if len(cands) != 1:
            continue
        bot = str(r.get("Source", "")).lower().startswith("model")
        for col, f in fields.items():
            if (col in bot_only and not bot) or str(r.get(col, "")).strip():
                continue
            if cands[0].get(f, "") != "":
                r[col] = cands[0][f]
                n += 1
    print(f"(filled {n} empty research cells from {path})\n")


def parse_date(s):
    s = str(s or "").strip()
    for f in ("%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s[:10], f)
        except ValueError:
            pass
    return None


def report(rows):
    rows = [r for r in rows if str(r.get("Match", "")).strip() and "TEST" not in str(r.get("Match", ""))]
    sources = sorted({str(r.get("Source", "")).strip() or "(blank)" for r in rows})
    for src in sources:
        rs = [r for r in rows if (str(r.get("Source", "")).strip() or "(blank)") == src]
        settled = [r for r in rs if profit(r) is not None]
        staked = sum(num(r.get("Stake")) or 0 for r in settled)
        pl = sum(profit(r) for r in settled)
        print(f"=== {src} ===")
        print(f"  bets {len(rs)}, settled {len(settled)}, staked {staked:.2f}, profit {pl:+.2f}, "
              f"ROI {fmt(pl / staked) if staked else '-'}   (ROI is mostly luck over small samples)")
        print("  CLV against each closing price:")
        for m, col in METHODS.items():
            print(clv_line(f"Pinnacle fair, {m}", rs, col))
        print(clv_line("NordicBet close", rs, NB_COL))
        if any(str(r.get(EDGE_COL["power"], "")).strip() for r in rs):
            print(f"  Bets that pass {MIN_EDGE * 100:.0f}%+ edge under each method (CLV vs that method's fair close):")
            for m, col in METHODS.items():
                q = [r for r in rs if (pct_num(r.get(EDGE_COL[m])) or -1) >= MIN_EDGE]
                st = [r for r in q if profit(r) is not None]
                stk = sum(num(r.get("Stake")) or 0 for r in st)
                roi = fmt(sum(profit(r) for r in st) / stk) if stk else "-"
                print(clv_line(f"{m} {MIN_EDGE * 100:.0f}%+ (ROI {roi})", q, col))
        mins = [(num(r.get(MINS_COL)), r) for r in rs if num(r.get(MINS_COL)) is not None]
        if mins:
            print("  By time found before kickoff (CLV vs power fair close):")
            for lo, hi in ((0, 30), (30, 75), (75, 135), (135, 10000)):
                b = [r for v, r in mins if lo <= v < hi]
                if b:
                    print(clv_line(f"{lo}-{hi if hi < 10000 else '+'} min", b, METHODS["power"]))
        print()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bets_tab_csv", help="CSV download of the Bets tab")
    ap.add_argument("--bets-csv", help="bot's bets.csv: fills research columns that are still empty in the sheet")
    a = ap.parse_args()
    rows = list(csv.DictReader(open(a.bets_tab_csv, newline="", encoding="utf-8-sig")))
    if not rows or "Source" not in rows[0]:
        sys.exit("No 'Source' column found: is this the Bets tab?")
    if a.bets_csv:
        fill_from_bets_csv(rows, a.bets_csv)
    print("CLV = my odds / closing odds - 1. '± x' = 2 standard errors; 'clearly > 0' needs n >= 20 and the whole "
          "band above 0.\n")
    report(rows)


if __name__ == "__main__":
    main()
