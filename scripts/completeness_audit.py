"""Completeness audit: is every trade Unusual Whales has also in our DB?

Pulls every sitting member's UW profile (newest 100 trades each), parses each
row with the same parser production uses, and looks for a matching trade in
our database on (member surname, trade date, buy/sell, amount bracket). Rows
with a ticker must also match on ticker.

    python scripts/completeness_audit.py            # report only
    python scripts/completeness_audit.py --fix      # also ingest what's missing
"""
import argparse
import collections
import json
import os
import re
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from src.scrapers.unusual_whales import _parse_trade  # noqa: E402
from src.services.trade_service import normalize_member_name  # noqa: E402
from uw_profile_sweep import _post, _profile_rows, roster  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

B = "https://sub-nancy-production.up.railway.app"
SUFFIX = re.compile(r"^(jr|sr|ii|iii|iv|v)\.?$", re.I)


def surname(name):
    toks = [t for t in re.split(r"[\s,]+", name or "") if t and not SUFFIX.match(t)]
    return toks[-1].lower().strip(".") if toks else ""


def base(name, tdate, ttype):
    """(surname, first initial, trade date, buy/sell) after production's name
    normalization. Surname + initial keeps Susan vs Mike Collins apart without
    keying on chamber, which breaks for members who moved House -> Senate."""
    n = normalize_member_name(name or "")
    first = n.split()[0][0].lower() if n.split() else ""
    return (surname(n), first, str(tdate)[:10] if tdate else "", (ttype or "").lower())


def our_keys():
    with urllib.request.urlopen(f"{B}/api/trades/recent?limit=200000", timeout=300) as r:
        rows = json.load(r)
    by_tk, by_amt_notk, by_amt_any = set(), set(), set()
    for t in rows:
        b = base(t["member_name"], t.get("transaction_date"), t.get("transaction_type"))
        tk, amt = (t.get("ticker") or "").upper(), int(t.get("amount_low") or 0)
        (by_tk.add(b + (tk,)) if tk else by_amt_notk.add(b + (amt,)))
        by_amt_any.add(b + (amt,))
    return len(rows), by_tk, by_amt_notk, by_amt_any


def present(p, by_tk, by_amt_notk, by_amt_any):
    """A UW trade is present if we hold the same member/date/side and either
    the same ticker, or (when a ticker is missing on either side) the same
    amount bracket. Different tickers on one day are different trades."""
    b = base(p["member_name"], p["transaction_date"], p["transaction_type"])
    tk, amt = (p["ticker"] or "").upper(), int(p["amount_low"] or 0)
    if tk:
        return (b + (tk,)) in by_tk or (b + (amt,)) in by_amt_notk
    return (b + (amt,)) in by_amt_any


def main(fix=None):
    if fix is None:
        ap = argparse.ArgumentParser()
        ap.add_argument("--fix", action="store_true")
        fix = ap.parse_args().fix

    n_ours, by_tk, by_amt_notk, by_amt_any = our_keys()
    names = roster()
    rows, failed = [], []
    with ThreadPoolExecutor(4) as ex:
        for nm, rs in ex.map(_profile_rows, names):
            (failed.append(nm) if rs is None else rows.extend(rs))

    checked, missing = 0, []
    tot, miss = collections.Counter(), collections.Counter()
    for raw in rows:
        if raw.get("member_type") not in ("house", "senate"):
            continue  # Congress only; executive-branch filers are out of scope
        p = _parse_trade(raw)
        if not p or not p.get("transaction_date"):
            continue
        checked += 1
        found = present(p, by_tk, by_amt_notk, by_amt_any)
        bucket = (p["chamber"], str(p["filing_date"])[:4])
        tot[bucket] += 1
        if not found:
            miss[bucket] += 1
            missing.append((raw, p))

    print(f"Our DB: {n_ours} trades")
    print(f"UW: {len(names)} profiles ({len(failed)} failed: {', '.join(failed)}), "
          f"{checked} trades checked")
    print(f"MISSING from our DB: {len(missing)}  ({100 * len(missing) / max(checked, 1):.2f}%)")
    for b in sorted(tot):
        print(f"  {b[0]:7} {b[1]}: {tot[b] - miss[b]:5}/{tot[b]:5} present ({100 * (tot[b] - miss[b]) / tot[b]:.1f}%)")
    by_member = collections.Counter(p["member_name"] for _, p in missing)
    by_month = collections.Counter(str(p["filing_date"])[:7] for _, p in missing)
    if missing:
        print("  by member:", by_member.most_common(15))
        print("  by filing month:", sorted(by_month.items())[-12:])
        for _, p in missing[:10]:
            print("   e.g.", p["member_name"], str(p["transaction_date"])[:10], p["transaction_type"],
                  p["ticker"], p["amount_low"], "filed", str(p["filing_date"])[:10])

    new = 0
    if fix and missing:
        batch = [raw for raw, _ in missing]
        for i in range(0, len(batch), 75):
            new += _post("/api/admin/ingest-uw-raw", {"raw": batch[i:i + 75]}).get("new", 0)
        print(f"FIX: posted {len(batch)} missing rows, {new} ingested as new")
    return {"checked": checked, "missing": len(missing), "fixed": new, "profiles_failed": len(failed)}


if __name__ == "__main__":
    main()
