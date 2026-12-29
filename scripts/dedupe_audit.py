"""Find duplicate trades in production, verified against the sources.

A repeated trade (same member, trade date, side, amount, ticker/asset) is a
duplicate unless an original source lists it that many times — members do
genuinely make the same trade twice in one day (e.g. in two IRAs), and those
repeats must survive. Rules, in order:

  1. Group rows by member + trade date + side + amount + ticker (or the
     normalized description when there is no ticker).
  2. A blank owner means the filer. It is treated as a copy of the single
     named owner only when wording or filing date differ (another source).
  3. Per owner, keep one row (named owner, earliest filing first) — or, for
     undated Senate archive rows, as many as the Senate archive lists.
  4. Safety nets: restore any deletion that would leave us holding fewer
     copies than Unusual Whales lists (by member/date/side/amount, and by
     ticker); outside UW's coverage, keep blank-owner rows whose description
     differs from the kept copy.

First run (2026-12-16) removed 2,588 duplicates; the completeness audit
stayed at 0 missing afterwards. Backups go to backups/ (gitignored).

    python scripts/dedupe_audit.py           # report
    python scripts/dedupe_audit.py --fix     # delete (direct DB; run locally)
"""
import argparse
import collections
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import uw_profile_sweep as s  # noqa: E402
from src.scrapers.unusual_whales import _parse_trade  # noqa: E402
from src.services.trade_service import normalize_member_name as nm  # noqa: E402

B = "https://sub-nancy-production.up.railway.app"
ARCHIVE = ("https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data/"
           "master/aggregate/all_transactions.json")

norm = lambda x: re.sub(r"\s+", " ", (x or "").lower()).strip()  # noqa: E731
TK = lambda t: (t.get("ticker") or "").upper()  # noqa: E731
TD = lambda t: (t.get("transaction_date") or "")[:10]  # noqa: E731
FD = lambda t: (t.get("filing_date") or "")[:10]  # noqa: E731
from completeness_audit import base, surname as last  # noqa: E402  (suffix-aware: "David A Perdue , Jr")


def _get(url, timeout=300):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def _arc_date(v):
    try:
        return datetime.strptime(v, "%m/%d/%Y").date().isoformat()
    except (TypeError, ValueError):
        return v


def plan(ours, archive, uw_trades):
    # The Senate's own PTRs list some trades several times as separate line
    # items (e.g. Wyden buying NVDA for three child accounts, one filing),
    # so the archive's count is the floor for undated Senate rows — ticker
    # or not.
    def _ident(ticker, desc):
        tk = (ticker or "").strip().upper()
        return tk if tk and tk != "--" else norm(desc)
    arcN = collections.Counter((last(a.get("senator")), _arc_date(a.get("transaction_date")),
                                _ident(a.get("ticker"), a.get("asset_description"))) for a in archive)
    core = lambda t: (t["member_name"], TD(t), t["transaction_type"], TK(t),  # noqa: E731
                      t["amount_low"], t["amount_high"]) + (() if TK(t) else (norm(t["asset_description"]),))
    rank = lambda t: (t["owner"] is None, FD(t) == "", FD(t) or "9999", t["id"])  # noqa: E731
    grp = collections.defaultdict(list)
    for t in ours:
        grp[core(t)].append(t)

    delete, why = [], {}
    for v in grp.values():
        if len(v) < 2:
            continue
        named = {t["owner"] for t in v if t["owner"]}
        parts = collections.defaultdict(list)
        for t in v:
            if t["owner"]:
                parts[t["owner"]].append(t)
        for t in v:
            if t["owner"]:
                continue
            # A blank owner on a PTR means the filer (Moskowitz PTR 20034963:
            # AMAT for two child accounts + his own, same filing). Treat it
            # as a copy of the named-owner row only when it plainly came from
            # another source: different wording or a different filing date.
            twin = None
            if len(named) == 1:
                o = next(iter(named))
                if all(norm(t["asset_description"]) != norm(x["asset_description"]) or FD(t) != FD(x)
                       for x in parts[o]):
                    twin = o
            parts[twin].append(t)
        for rows in parts.values():
            if len(rows) < 2:
                continue
            rows.sort(key=rank)
            keep, allow = rows[0], 1
            if keep["chamber"] == "Senate" and not FD(keep):
                allow = max(1, arcN.get((last(keep["member_name"]), TD(keep),
                                         _ident(keep["ticker"], keep["asset_description"])), 0))
            for t in rows[allow:]:
                f1, f2 = FD(keep), FD(t)
                if t["owner"] is None and keep["owner"]:
                    r = "copy with blank owner"
                elif not f1 or not f2:
                    r = "copy with blank filing date" if (f1 or f2) else "Senate archive loaded twice"
                elif f1 == f2:
                    r = "same filing ingested twice"
                elif abs((date.fromisoformat(f2) - date.fromisoformat(f1)).days) <= 3:
                    r = "filing date off by 1-3 days"
                else:
                    r = "re-filed/amended later"
                delete.append(t)
                why[t["id"]] = r

    # Safety nets against UW's own counts.
    # Identity = surname + first initial (UW says "Josh Gottheimer", we store
    # "Joshua Gottheimer"; a full-name key silently skipped the check).
    coarse = lambda m, td, ty, lo: base(m, td, ty) + (lo,)  # noqa: E731
    fine = lambda m, td, ty, tk, lo: base(m, td, ty) + ((tk or "").upper(), lo)  # noqa: E731
    uw_c = collections.Counter(coarse(p["member_name"], p["transaction_date"], p["transaction_type"],
                                      p["amount_low"]) for p in uw_trades)
    uw_f = collections.Counter(fine(p["member_name"], p["transaction_date"], p["transaction_type"],
                                    p["ticker"], p["amount_low"]) for p in uw_trades if p["ticker"])
    dele = {t["id"] for t in delete}
    keep_c = collections.Counter(coarse(t["member_name"], TD(t), t["transaction_type"], t["amount_low"])
                                 for t in ours if t["id"] not in dele)
    keep_f = collections.Counter(fine(t["member_name"], TD(t), t["transaction_type"], t["ticker"], t["amount_low"])
                                 for t in ours if TK(t) and t["id"] not in dele)
    restore = set()
    for t in sorted(delete, key=rank):
        kc = coarse(t["member_name"], TD(t), t["transaction_type"], t["amount_low"])
        kf = fine(t["member_name"], TD(t), t["transaction_type"], t["ticker"], t["amount_low"])
        if keep_c[kc] < uw_c.get(kc, 0) or (TK(t) and keep_f[kf] < uw_f.get(kf, 0)):
            keep_c[kc] += 1
            keep_f[kf] += 1
            restore.add(t["id"])
    kept_text = collections.defaultdict(set)
    for t in ours:
        if t["id"] not in dele or t["id"] in restore:
            kept_text[core(t)].add(norm(t["asset_description"]))
    # Ids confirmed real against the filing itself. Needed because the UW
    # safety net only sees each member's newest ~100 trades: once verified
    # repeats age out of that window they would otherwise be flagged again.
    vpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dedupe_verified.json")
    verified = {int(k) for k in json.load(open(vpath))["verified"]} if os.path.exists(vpath) else set()
    final = [t for t in delete if t["id"] not in restore and t["id"] not in verified and not (
        t["owner"] is None and norm(t["asset_description"]) not in kept_text[core(t)])]
    return final, why


def main(fix=None):
    if fix is None:
        ap = argparse.ArgumentParser()
        ap.add_argument("--fix", action="store_true")
        fix = ap.parse_args().fix
    ours = _get(f"{B}/api/trades/recent?limit=200000")
    archive = _get(ARCHIVE)
    uw_trades = []
    with ThreadPoolExecutor(4) as ex:
        for _, rows in ex.map(s._profile_rows, s.roster()):
            for r in rows or []:
                p = _parse_trade(r)
                if p and p.get("transaction_date"):
                    uw_trades.append(p)
    final, why = plan(ours, archive, uw_trades)
    print(f"Our DB: {len(ours)} trades | duplicates found: {len(final)}")
    for r, n in collections.Counter(why[t["id"]] for t in final).most_common():
        print(f"  {n:6}  {r}")
    for t in final[:10]:
        print("   e.g.", t["id"], t["member_name"], TD(t), t["transaction_type"],
              TK(t) or norm(t["asset_description"])[:30], t["amount_low"], t["owner"], "filed", FD(t))
    deleted = 0
    if fix and final:
        # Deletes go straight to the database (needs DATABASE_URL, i.e. run
        # locally), not through an HTTP endpoint: the admin API is reachable
        # from the internet, so it must not expose a delete. Every row is
        # re-checked against the snapshot; any mismatch aborts the lot.
        from src.db.database import SessionLocal
        from src.db.models import Trade
        os.makedirs(os.path.join(ROOT, "backups"), exist_ok=True)
        path = os.path.join(ROOT, "backups", f"duplicates_removed_{datetime.now():%Y-%m-%d_%H%M}.json")
        json.dump(final, open(path, "w"))
        db = SessionLocal()
        live = {t.id: t for t in db.query(Trade).filter(Trade.id.in_([t["id"] for t in final]))}
        for t in final:
            row = live.get(t["id"])
            if (not row or row.ticker != t["ticker"] or row.transaction_type != t["transaction_type"]
                    or row.amount_low != t["amount_low"]):
                raise SystemExit(f"ABORT: row {t['id']} changed since the snapshot; nothing deleted")
        deleted = db.query(Trade).filter(Trade.id.in_(list(live))).delete(synchronize_session=False)
        db.commit()
        print(f"FIX: deleted {deleted} (backup: {path})")
    return {"duplicates": len(final), "deleted": deleted}


if __name__ == "__main__":
    main()
