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
from uw_profile_sweep import _post, _profile_rows, roster  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

B = "https://sub-nancy-production.up.railway.app"
SUFFIX = re.compile(r"^(jr|sr|ii|iii|iv|v)\.?$", re.I)


def surname(name):
    toks = [t for t in re.split(r"[\s,]+", name or "") if t and not SUFFIX.match(t)]
    return toks[-1].lower().strip(".") if toks else ""


def key(name, tdate, ttype, low, ticker=None):
    d = str(tdate)[:10] if tdate else ""
    return (surname(name), d, (ttype or "").lower(), int(low or 0), (ticker or "").upper())


def our_keys():
    with urllib.request.urlopen(f"{B}/api/trades/recent?limit=200000", timeout=300) as r:
        rows = json.load(r)
    with_tk, no_tk = set(), set()
    for t in rows:
        k = key(t["member_name"], t.get("transaction_date"), t.get("transaction_type"),
                t.get("amount_low"), t.get("ticker"))
        with_tk.add(k)
        no_tk.add(k[:4])
    return len(rows), with_tk, no_tk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fix", action="store_true")
    a = ap.parse_args()

    n_ours, with_tk, no_tk = our_keys()
    names = roster()
    rows, failed = [], []
    with ThreadPoolExecutor(4) as ex:
        for nm, rs in ex.map(_profile_rows, names):
            (failed.append(nm) if rs is None else rows.extend(rs))

    checked, missing = 0, []
    for raw in rows:
        p = _parse_trade(raw)
        if not p or not p.get("transaction_date"):
            continue
        checked += 1
        k = key(p["member_name"], p["transaction_date"], p["transaction_type"], p["amount_low"], p["ticker"])
        found = (k in with_tk) if p["ticker"] else (k[:4] in no_tk)
        if not found:
            missing.append((raw, p))

    print(f"Our DB: {n_ours} trades")
    print(f"UW: {len(names)} profiles ({len(failed)} failed: {', '.join(failed)}), "
          f"{checked} trades checked")
    print(f"MISSING from our DB: {len(missing)}  ({100 * len(missing) / max(checked, 1):.2f}%)")
    by_member = collections.Counter(p["member_name"] for _, p in missing)
    by_month = collections.Counter(str(p["filing_date"])[:7] for _, p in missing)
    if missing:
        print("  by member:", by_member.most_common(15))
        print("  by filing month:", sorted(by_month.items())[-12:])
        for _, p in missing[:10]:
            print("   e.g.", p["member_name"], str(p["transaction_date"])[:10], p["transaction_type"],
                  p["ticker"], p["amount_low"], "filed", str(p["filing_date"])[:10])

    if a.fix and missing:
        new = 0
        batch = [raw for raw, _ in missing]
        for i in range(0, len(batch), 75):
            new += _post("/api/admin/ingest-uw-raw", {"raw": batch[i:i + 75]}).get("new", 0)
        print(f"FIX: posted {len(batch)} missing rows, {new} ingested as new")
    return len(missing)


if __name__ == "__main__":
    main()
