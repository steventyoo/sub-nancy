"""Off-Railway data sync — run by GitHub Actions on a schedule.

Railway's server IP is blocked by the data sources, so the fetch must happen
off-box. GitHub Actions runners have their own (non-blocked) IPs. This script:
  1. Fetches the Unusual Whales public politics page (primary source)
  2. Fetches Capitol Trades recent pages (redundant source)
  3. POSTs both to the Railway ingest endpoints (parsing happens server-side)
  4. Triggers dedupe + name normalization
  5. Fires the Slack daily report
  6. Exits non-zero if data looks stale, so the GH Actions run shows red
     and emails on failure (the watchdog that prevents silent multi-week gaps).

No secrets required — sources are public and the Railway admin endpoints are
unauthenticated. The Slack webhook lives in Railway's env, not here.
"""
import json
import os
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from uw_profile_sweep import sweep  # noqa: E402

B = "https://sub-nancy-production.up.railway.app"
HDR = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}


def get(url, timeout=45):
    return urllib.request.urlopen(urllib.request.Request(url, headers=HDR), timeout=timeout).read().decode()


def post(path, obj, timeout=150):
    req = urllib.request.Request(
        B + path, data=json.dumps(obj).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except Exception as e:
        print(f"  POST {path} failed: {e}")
        return {}


def main():
    new = 0

    # Snapshot the row count before ingest so the watchdog can tell
    # "reported new but nothing persisted" (a real bug) apart from
    # "nothing newer to fetch" (normal on weekends / recess).
    try:
        h0 = json.load(urllib.request.urlopen(B + "/api/health", timeout=30))
        total_before = h0.get("total_trades") or 0
        latest_before = (h0.get("latest_filing_date") or "")[:10]
    except Exception:
        total_before, latest_before = None, ""

    # Source 1: Unusual Whales public page. It ignores ?page=N (every page
    # returns the same newest 100), so one fetch is all it gives.
    raw = []
    try:
        html = get("https://unusualwhales.com/politics")
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>', html, re.DOTALL)
        if m:
            pp = json.loads(m.group(1)).get("props", {}).get("pageProps", {})
            # Flat `trade_data` until 2026-12-23; now `filings`, a list of
            # per-PTR lists. Accept both.
            for key in ("trade_data", "filings"):
                for item in pp.get(key) or []:
                    raw.extend(r for r in (item if isinstance(item, list) else [item])
                               if isinstance(r, dict) and "txn_type" in r)
                if raw:
                    break
    except Exception as e:
        print(f"UW page fetch failed: {e}")
    # Small batches: per-trade commits + sector enrichment make a 400-trade
    # ingest slow enough to hit Railway's gateway timeout (502), which loses
    # the returned `new` count even though rows persist. 75/batch finishes
    # well inside the timeout, keeping `new` accurate for the watchdog.
    for i in range(0, len(raw), 75):
        new += post("/api/admin/ingest-uw-raw", {"raw": raw[i:i + 75]}).get("new", 0)
    print(f"UW: fetched {len(raw)} raw trades")

    # Source 1b: per-politician UW profiles (newest 100 trades per member).
    # Covers what the 100-row feed can't. The look-back reaches 7 days before
    # our newest filing (and at least 14 days), so after an outage the next
    # run fills the hole on its own.
    since = (date.today() - timedelta(days=14)).isoformat()
    if latest_before:
        since = min(since, (date.fromisoformat(latest_before) - timedelta(days=7)).isoformat())
    sw = sweep(since)
    new += sw["new"]

    # Source 2: Capitol Trades (redundancy)
    ct_pages = 0
    for p in range(1, 6):
        try:
            html = get(f"https://www.capitoltrades.com/trades?page={p}&pageSize=96")
        except Exception as e:
            print(f"CT page {p} fetch failed: {e}")
            break
        r = post("/api/admin/ingest-ct-html", {"html": html})
        new += r.get("new", 0)
        ct_pages += 1
    print(f"Capitol Trades: fetched {ct_pages} pages")
    print(f"TOTAL NEW INGESTED: {new}")

    # Snapshot again right after ingest, BEFORE dedupe can remove rows —
    # so the persistence check compares like-for-like.
    try:
        total_after_ingest = json.load(urllib.request.urlopen(B + "/api/health", timeout=30)).get("total_trades") or 0
    except Exception:
        total_after_ingest = None

    # Cleanup: dedupe members, normalize names. (dedupe-trades is NOT called
    # any more: it collapsed every identical row, including trades the
    # Senate's own filings list several times — e.g. one purchase per child
    # account — so it fought the scraper, which re-added them each run.
    # Ingest now blocks cross-source duplicates itself, and the daily
    # dedupe_audit below verifies it against source counts.)
    post("/api/admin/dedupe-smart", {})
    post("/api/admin/normalize-member-names", {})

    # Slack daily report
    slack = post("/api/admin/slack-daily-summary", {})
    print(f"Slack sent: {slack.get('sent')}")

    # Watchdog: fail the run (red X + failure email) only on a REAL pipeline
    # breakage — not merely because Congress filed nothing newer (normal on
    # weekends and during recess). Three precise signals, any of which is a
    # genuine fault:
    health = json.load(urllib.request.urlopen(B + "/api/health", timeout=30))
    lf = (health.get("latest_filing_date") or "")[:10]
    total = health.get("total_trades")
    print(f"latest_filing={lf} total={total} raw_fetched={len(raw)} new={new} "
          f"total_before={total_before} total_after_ingest={total_after_ingest}")

    fail = None

    # 1. Source/parse breakage: the primary source yielded zero rows. If UW
    #    changes its page and our parser silently returns nothing, `new` stays
    #    0 forever and the data quietly freezes — this catches that directly.
    if len(raw) == 0:
        fail = f"SOURCE EMPTY — Unusual Whales returned 0 parsable trades (parser or page likely changed)"
    elif sw["profiles"] == 0 or sw["failed"] > sw["profiles"] // 4:
        fail = (f"UW PROFILE SWEEP BROKEN — {sw['failed']} of {sw['profiles']} profiles failed "
                "(roster or profile page structure likely changed)")

    # 2. Persistence breakage (the bug fixed 2026-08-24): ingest reported new
    #    trades but the row count didn't move. Never fires on a quiet day
    #    because `new` is 0 then.
    elif new > 0 and total_before is not None and total_after_ingest is not None \
            and total_after_ingest <= total_before:
        fail = f"NOT PERSISTING — reported {new} new but total stayed {total_before} (ingest rollback bug?)"

    # 3. Long-horizon backstop: even if the above pass, a >7-day-old newest
    #    filing means something is wrong that the targeted checks missed.
    #    7 days (was 3) tolerates weekends + short recesses without false alarms.
    elif lf:
        days_behind = (datetime.now(timezone.utc).date() - datetime.strptime(lf, "%Y-%m-%d").date()).days
        if days_behind > 7:
            fail = f"DATA STALE — latest filing {lf} is {days_behind} days behind"

    # 4. Completeness (added 2026-12-16): every check above measures freshness,
    #    which stayed green while thousands of trades were missing. Once a day
    #    (11:00 UTC run, or any manual run) compare every sitting member's UW
    #    record against our DB, ingest what's missing, and fail if anything
    #    couldn't be filled.
    if not fail and (datetime.now(timezone.utc).hour == 11 or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"):
        from completeness_audit import main as audit
        a = audit(fix=True)
        unfilled = a["missing"] - a["fixed"]
        print(f"COMPLETENESS: {a['checked']} UW trades checked, {a['missing']} missing, "
              f"{a['fixed']} filled, {unfilled} unfilled")
        if unfilled > 5:
            fail = (f"INCOMPLETE — {unfilled} trades Unusual Whales lists are missing from our DB "
                    "and could not be ingested (run scripts/completeness_audit.py)")
        # Duplicates (added 2026-12-16): ~2,600 had accumulated unnoticed. The
        # ingest check now blocks the known causes; this proves it daily.
        # Report-only here: deleting needs DB access, done locally with
        # `python scripts/dedupe_audit.py --fix`.
        if not fail:
            from dedupe_audit import main as dedupe
            dup = dedupe(fix=False)["duplicates"]
            print(f"DUPLICATES: {dup}")
            if dup > 10:
                fail = (f"DUPLICATES — {dup} duplicate trades in the DB "
                        "(run scripts/dedupe_audit.py --fix locally)")

    if fail:
        print(f"::error::{fail}")
        sys.exit(1)
    print("sync OK")


if __name__ == "__main__":
    main()
