"""Per-politician Unusual Whales sweep.

UW's /politics page ignores ?page=N — every page returns the same newest
100 trades (found 2026-12-15), so the feed alone can't backfill an outage
or keep up with a heavy filing day. Each politician's profile page
(/politics/profile/<Full Name>) carries that member's newest 100 trades, so
sweeping the profiles of every sitting member with trades covers everything
recent.

Used by daily_sync.py (once a day) and runnable by hand for a backfill:
    python scripts/uw_profile_sweep.py --since 2026-10-15
"""
import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

B = "https://sub-nancy-production.up.railway.app"
UW = "https://unusualwhales.com"
HDR = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>', re.S)


def _page_props(url, retries=3):
    for attempt in range(retries):
        try:
            html = urllib.request.urlopen(
                urllib.request.Request(url, headers=HDR), timeout=40).read().decode()
            m = NEXT_DATA.search(html)
            return json.loads(m.group(1))["props"]["pageProps"] if m else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(3 * (attempt + 1))
        except Exception:
            time.sleep(3 * (attempt + 1))
    return None


def roster():
    """Sitting members (and officials) UW lists with at least one trade."""
    # The member list moved from /politics to /politics/politicians on
    # 2026-12-23; try the new page first and keep the old one as a fallback.
    pols = []
    for path in ("/politics/politicians", "/politics"):
        pols = (_page_props(UW + path) or {}).get("politician_data") or []
        if pols:
            break
    return [p["full_name"] for p in pols
            if p.get("is_current_member") and (p.get("total_trades") or 0) > 0 and p.get("full_name")]


def _profile_rows(full_name):
    pp = _page_props(UW + "/politics/profile/" + urllib.parse.quote(full_name))
    if pp is None:
        return full_name, None
    rows = []
    for grp in pp.get("trades") or []:
        for r in (grp if isinstance(grp, list) else [grp]):
            if isinstance(r, dict):
                # Profile rows carry a truncated `name` ("Maria Elvira"); the
                # parser prefers `name`, so pin it to the roster's full name.
                r["name"] = full_name
                rows.append(r)
    return full_name, rows


def _post(path, obj, timeout=150):
    req = urllib.request.Request(B + path, data=json.dumps(obj).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except Exception as e:
        print(f"  POST {path} failed: {e}")
        return {}


def sweep(since: str, workers: int = 4, batch: int = 75):
    """Fetch every profile, ingest rows filed on/after `since` (YYYY-MM-DD).

    Returns dict(profiles, failed, rows_recent, new).
    """
    names = roster()
    if not names:
        print("UW sweep: roster empty — page structure may have changed")
        return {"profiles": 0, "failed": 0, "rows_recent": 0, "new": 0}
    recent, failed = [], []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for name, rows in ex.map(_profile_rows, names):
            if rows is None:
                failed.append(name)
                continue
            recent.extend(r for r in rows if (r.get("filed_at_date") or "") >= since)
    new = 0
    for i in range(0, len(recent), batch):
        new += _post("/api/admin/ingest-uw-raw", {"raw": recent[i:i + batch]}).get("new", 0)
    print(f"UW sweep: {len(names)} profiles ({len(failed)} failed), "
          f"{len(recent)} rows filed since {since}, {new} new")
    if failed:
        print("  failed profiles:", ", ".join(failed[:20]))
    return {"profiles": len(names), "failed": len(failed), "rows_recent": len(recent), "new": new}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=(date.today() - timedelta(days=45)).isoformat())
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    r = sweep(a.since, a.workers)
    sys.exit(0 if r["profiles"] else 1)
