"""Business logic for storing and querying trades."""

import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import Session

from src.db.models import Member, Sector, Trade

logger = logging.getLogger(__name__)


_TITLE_TOKENS = {"hon", "hon.", "hon..", "rep", "rep.", "sen", "sen.", "dr", "dr.",
                 "mr", "mr.", "mrs", "mrs.", "ms", "ms."}
_SUFFIX_TOKENS = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv"}

# Canonical display names for members whose sources disagree on first name
# (legal name vs the name they go by). Keyed by lowercased last name.
# These can't be derived algorithmically (Addison ≠ Mitch) so we map them.
_CANONICAL_NAMES = {
    "mcconnell": "Mitch McConnell",
}

# Full legal name -> the name the member goes by. Older sources (Capitol
# Trades, Senate archive) file under legal names, Unusual Whales under common
# ones, and same_person() can't tie e.g. Gerald/Jerry or Rochelle/Chellie, so
# each member was split across two rows. Keyed on the whole normalized name so
# only that exact person is remapped.
_NAME_ALIASES = {
    "gerald moran": "Jerry Moran",
    "william hagerty": "Bill Hagerty",
    "william keating": "Bill Keating",
    "rochelle pingree": "Chellie Pingree",
    "christine smith": "Tina Smith",
    "susan lofgren": "Zoe Lofgren",
    "george kelly": "Mike Kelly",
    "john ricketts": "Pete Ricketts",
    "john williams": "Roger Williams",
    "rebecca sherrill": "Mikie Sherrill",
    "william steube": "Greg Steube",
    "anthony wied": "Tony Wied",
    "elizabeth fletcher": "Lizzie Fletcher",
    "james scott": "Austin Scott",
    "clifford franklin": "Scott Franklin",
    "scott scott franklin": "Scott Franklin",
}


def _proper_case_token(tok: str) -> str:
    """Capitalize a name token correctly: McConnell, MacArthur, O'Brien,
    Van Hollen, hyphenated names, Roman-numeral suffixes.
    """
    low = tok.lower()
    if low in ("ii", "iii", "iv", "v", "vi"):
        return tok.upper()
    if "-" in tok:
        return "-".join(_proper_case_token(p) for p in tok.split("-"))
    if low.startswith("mc") and len(tok) > 2:
        return "Mc" + tok[2:].capitalize()
    if low.startswith("mac") and len(tok) > 4 and low not in ("mack", "macey", "macie"):
        return "Mac" + tok[3:].capitalize()
    if low.startswith("o'") and len(tok) > 2:
        return "O'" + tok[2:].capitalize()
    if low.startswith("d'") and len(tok) > 2:
        return "D'" + tok[2:].capitalize()
    return tok.capitalize()


def _proper_case(name: str) -> str:
    return " ".join(_proper_case_token(t) for t in name.split())


def normalize_member_name(raw: str) -> str:
    """Normalize a politician name into a canonical "First Last" form.

    Sources publish names in wildly different formats:
      - Capitol Trades: "Robert Bresnahan"
      - House Clerk:    "Bresnahan, Hon.. Rob"
      - Senate Disc:    "Bresnahan, Robert"
      - Variants:       "Michael F Bennet" vs "Michael Bennet"

    Returns a stable key suitable for matching across sources. Strategy:
      1. If name contains a comma, flip "Last, First" → "First Last"
      2. Strip honorifics (Hon., Rep., Sen., Dr., Mr., Mrs.)
      3. Strip trailing suffixes (Jr., II, III)
      4. Collapse multiple spaces
      5. Title-case for canonical display
    """
    if not raw:
        return raw
    s = raw.strip()

    # Flip "Last, First..." to "First... Last"
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if len(parts) == 2:
            s = f"{parts[1]} {parts[0]}"

    # Tokenize, strip honorifics + suffixes + standalone initials
    tokens = []
    for tok in s.split():
        low = tok.lower().rstrip(".,")
        if low in _TITLE_TOKENS or low + "." in _TITLE_TOKENS:
            continue
        if low in _SUFFIX_TOKENS:
            continue
        # Drop standalone initials anywhere ("A.", "F", "B.") — these cause
        # "A. Mitchell Mcconnell" / "Michael F Bennet" style noise and split rows.
        if tok.endswith(".") and len(low) <= 1:
            continue
        if len(low) == 1 and tok.isalpha():
            continue
        tokens.append(tok)

    cleaned = " ".join(tokens)
    result = _proper_case(cleaned)

    # Apply canonical-name override for known legal-vs-common mismatches
    alias = _NAME_ALIASES.get(result.lower())
    if alias:
        return alias
    parts = result.split()
    if parts:
        canon = _CANONICAL_NAMES.get(parts[-1].lower())
        if canon:
            return canon
    return result


def name_tokens(name: str) -> list[str]:
    """Lowercase content tokens of a normalized name (no titles/suffixes/initials)."""
    n = normalize_member_name(name or "")
    return [t.lower() for t in n.split()
            if t.lower() not in _SUFFIX_TOKENS and len(t) > 1]


def _first_names_compatible(a: str, b: str) -> bool:
    """Nickname/prefix match: Tim/Timothy, Josh/Joshua, Susie/Suzanne,
    Mike/Michael, Bob/Robert.

    Includes a same-first-letter fallback. This is only safe because every
    caller (get_or_create_member, dedupe_smart, the audit) additionally
    constrains on chamber + state — two genuinely different members sharing
    last name + state + chamber + first initial does not occur in current
    Congress (e.g. Austin vs David Scott differ on first initial → kept apart).
    """
    if not a or not b:
        return True
    if a == b or a.startswith(b) or b.startswith(a):
        return True
    if len(a) >= 3 and len(b) >= 3 and a[:3] == b[:3]:
        return True
    if a[0] == b[0]:
        return True
    return False


def same_person(name_a: str, name_b: str) -> bool:
    """True if two member names refer to the same person.

    The hard cases this must get right:
      - MERGE  "Ladda Tammy Duckworth" == "Tammy Duckworth"  (legal vs common name → token subset)
      - MERGE  "Tim Walberg" == "Timothy Walberg"            (nickname)
      - MERGE  "Bresnahan, Hon.. Rob" == "Robert Bresnahan"  (format + nickname)
      - KEEP   "Austin Scott" != "David Scott"  (both House-GA, DIFFERENT people)
      - KEEP   "Greg Stanton" != "Greg Steube"  (different last names)

    Rule: last names must match. Then EITHER the first names are
    nickname-compatible OR one full token-set is a subset of the other
    (subset handles middle-name-only differences). Crucially, if the first
    names are clearly different real names (no prefix/3-char overlap) AND
    neither token set is a subset, they are different people.
    """
    ta, tb = name_tokens(name_a), name_tokens(name_b)
    if not ta or not tb:
        return False
    if ta[-1] != tb[-1]:
        return False  # different last name → different person
    set_a, set_b = set(ta), set(tb)
    if set_a <= set_b or set_b <= set_a:
        return True  # e.g. {tammy,duckworth} ⊆ {ladda,tammy,duckworth}
    return _first_names_compatible(ta[0], tb[0])


def get_or_create_member(db: Session, name: str, chamber: str, **kwargs) -> Member:
    """Find an existing member by normalized name OR create a new one.

    Matches across sources that publish names in different formats by
    normalizing both sides before comparing. Falls back to exact-match for
    safety (e.g. two real different people named the same).
    """
    canonical = normalize_member_name(name) if name else name

    # First try exact match (cheap)
    member = db.query(Member).filter(
        Member.name == canonical, Member.chamber == chamber
    ).first()

    # Then try matching any existing member whose normalized name == canonical
    if not member:
        candidates = db.query(Member).filter(Member.chamber == chamber).all()
        for c in candidates:
            if normalize_member_name(c.name) == canonical:
                member = c
                # Upgrade the stored name to the cleaner canonical form
                if c.name != canonical:
                    c.name = canonical
                break

    # Third: match via same_person() — the SAME logic the dedupe + audit use.
    # This is the dupe-prevention net: catches nickname/legal-name/middle-name
    # variants (Tom/Thomas Udall, Jack/John Reed, Ladda Tammy/Tammy Duckworth,
    # Tim/Timothy Walberg) so we never CREATE a duplicate row in the first place.
    # State must be compatible (one side null OR equal) to avoid collapsing two
    # genuinely different same-last-name members; same_person already keeps
    # distinct first names (Austin vs David Scott) apart.
    if not member and canonical:
        incoming_state = kwargs.get("state")
        for c in db.query(Member).filter(Member.chamber == chamber).all():
            if same_person(canonical, c.name):
                if not incoming_state or not c.state or incoming_state == c.state:
                    member = c
                    # Upgrade to the cleaner/longer canonical name form
                    if len(canonical) > len(c.name):
                        c.name = canonical
                    break

    if not member:
        member = Member(name=canonical, chamber=chamber, **kwargs)
        db.add(member)
        db.flush()
        db.commit()
    else:
        # Update party/state/district if we have them now and didn't before
        for key in ("party", "state", "district"):
            val = kwargs.get(key)
            if val and not getattr(member, key, None):
                setattr(member, key, val)
    return member


def enrich_sector(db: Session, ticker: str | None) -> tuple[str | None, str | None]:
    """Look up sector/industry for a ticker. Falls back to yfinance API if not in seed data."""
    if not ticker:
        return None, None
    # Skip tickers that are clearly not stocks (crypto, special prefixes)
    if ticker.startswith("$$") or len(ticker) > 10:
        return None, None
    sector_row = db.query(Sector).filter(Sector.ticker == ticker).first()
    if sector_row:
        return sector_row.sector, sector_row.industry

    # Fallback: try yfinance for unknown tickers
    sector, industry, company_name = _lookup_yfinance(ticker)
    if sector:
        # Cache it in the sectors table for future lookups
        new_sector = Sector(
            ticker=ticker,
            sector=sector,
            industry=industry,
            company_name=company_name,
        )
        try:
            db.add(new_sector)
            db.flush()
            logger.info(f"Auto-enriched sector for {ticker}: {sector} / {industry}")
        except Exception:
            db.rollback()  # Duplicate ticker race condition
        return sector, industry

    return None, None


_yfinance_failed_cache: set[str] = set()


def _lookup_yfinance(ticker: str) -> tuple[str | None, str | None, str | None]:
    """Look up sector/industry from yfinance. Returns (sector, industry, company_name)."""
    # Skip tickers we've already failed on this session
    if ticker in _yfinance_failed_cache:
        return None, None, None
    # Skip tickers with special characters that yfinance can't handle
    if "/" in ticker or " " in ticker:
        _yfinance_failed_cache.add(ticker)
        return None, None, None
    try:
        import yfinance as yf
        info = yf.Ticker(ticker).info
        sector = info.get("sector")
        industry = info.get("industry")
        company_name = info.get("shortName") or info.get("longName")
        if sector:
            return sector, industry, company_name
        _yfinance_failed_cache.add(ticker)
    except Exception as e:
        _yfinance_failed_cache.add(ticker)
        logger.debug(f"yfinance lookup failed for {ticker}: {e}")
    return None, None, None


# Advisory-lock namespace for ingest (per member: base + member id).
_INGEST_LOCK_BASE = 815_000_000


def _norm_desc(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def _day(v):
    return v.date() if hasattr(v, "date") else v


def existing_copies(db: Session, member_id: int, trade_data: dict) -> int:
    """How many rows we already hold for this trade.

    Identity is member + trade DATE + side + amount bracket + ticker (or, for
    ticker-less assets, the whitespace/case-normalized description). Two things
    are deliberately NOT part of identity, because sources disagree on them
    for the same real trade (these leaks produced ~2,600 duplicates found
    2026-12-16):
      * filing date — sources differ by 1-3 days (time zones) and amended
        filings re-report the same trade weeks later;
    Owner IS part of identity (blank = the filer). Cross-source copies that
    differ only by a blank owner are caught by scripts/dedupe_audit.py.
    """
    filters = [Trade.member_id == member_id]
    td = trade_data.get("transaction_date")
    filters.append(func.date(Trade.transaction_date) == _day(td) if td else Trade.transaction_date.is_(None))
    if trade_data.get("transaction_type"):
        filters.append(Trade.transaction_type == trade_data["transaction_type"])
    if trade_data.get("amount_low") is not None:
        filters.append(Trade.amount_low == trade_data["amount_low"])
    if trade_data.get("ticker"):
        filters.append(Trade.ticker == trade_data["ticker"])
    else:
        filters.append(or_(Trade.ticker.is_(None), Trade.ticker == ""))
        desc = func.lower(func.trim(Trade.asset_description))
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            desc = func.regexp_replace(desc, r"\s+", " ", "g")  # SQLite (local dev) lacks it
        filters.append(desc == _norm_desc(trade_data.get("asset_description")))
    # Owner must match exactly. A blank owner on a House PTR means the member
    # themself, not "unknown": Moskowitz's PTR 20034963 lists AMAT bought
    # for two child accounts AND (owner blank) his own account the same day.
    if trade_data.get("owner"):
        filters.append(Trade.owner == trade_data["owner"])
    else:
        filters.append(Trade.owner.is_(None))
    return db.query(func.count(Trade.id)).filter(and_(*filters)).scalar() or 0


def trade_exists(db: Session, member_id: int, trade_data: dict) -> bool:
    return existing_copies(db, member_id, trade_data) > 0


def ingest_trades(db: Session, raw_trades: list[dict]) -> int:
    """Ingest a list of scraped trades, deduplicating against existing records.

    Commits in batches to avoid autoflush FK violations on large imports.
    Returns the count of new trades inserted.
    """
    new_count = 0
    # A member can genuinely make the same trade twice on one day (e.g. the
    # same stock bought in two different IRAs), and a source then lists it
    # twice. So instead of "skip if any copy exists", insert only while this
    # source has listed MORE copies of the trade than we already hold. That
    # keeps real repeats while making re-scrapes and cross-source overlap
    # (UW + Capitol Trades + eFD ...) idempotent.
    listed: dict[tuple, int] = {}

    for i, raw in enumerate(raw_trades):
        # House Clerk index rows ("PTR Original", "Extension", "New Filer")
        # are filing metadata, not trades: no trade date, ticker or amount.
        if not raw.get("transaction_date") and raw.get("amount_low") is None and not raw.get("ticker"):
            continue
        try:
            with db.no_autoflush:
                member = get_or_create_member(
                    db,
                    name=raw["member_name"],
                    chamber=raw["chamber"],
                    state=raw.get("state"),
                    district=raw.get("district"),
                    party=raw.get("party"),
                )

            sector, industry = enrich_sector(db, raw.get("ticker"))

            trade_data = {
                "ticker": raw.get("ticker"),
                "transaction_date": raw.get("transaction_date"),
                "transaction_type": raw.get("transaction_type"),
                "amount_low": raw.get("amount_low"),
                "amount_high": raw.get("amount_high"),
                "asset_description": raw.get("asset_description"),
                "filing_date": raw.get("filing_date"),
                "owner": raw.get("owner"),
            }

            k = (raw.get("source"), member.id, str(_day(raw.get("transaction_date"))),
                 raw.get("transaction_type"), raw.get("amount_low"),
                 raw.get("ticker") or _norm_desc(raw.get("asset_description")), raw.get("owner"))
            listed[k] = listed.get(k, 0) + 1
            # Serialize check-then-insert per member. Railway runs 2 uvicorn
            # workers, each with its own scheduler, and the GitHub sync posts
            # concurrently; without this, two writers both saw "hold 1, source
            # lists 2" and each inserted one (found 2026-12-16). The lock is
            # transaction-scoped: released by the commit/rollback below.
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _INGEST_LOCK_BASE + member.id})
            if existing_copies(db, member.id, trade_data) >= listed[k]:
                db.commit()  # ends the transaction -> releases the lock (keeps any new member row)
                continue

            trade = Trade(
                member_id=member.id,
                transaction_date=raw.get("transaction_date"),
                filing_date=raw.get("filing_date"),
                ticker=raw.get("ticker"),
                asset_description=raw.get("asset_description"),
                asset_type=raw.get("asset_type"),
                transaction_type=raw.get("transaction_type"),
                amount_low=raw.get("amount_low"),
                amount_high=raw.get("amount_high"),
                owner=raw.get("owner"),
                sector=sector,
                industry=industry,
                source_url=raw.get("source_url"),
                raw_filing_url=raw.get("raw_filing_url"),
            )
            db.add(trade)
            # Commit each trade individually. A batch-wide commit meant one
            # bad trade's rollback wiped every uncommitted trade in the batch
            # (why the newest filings silently never persisted). Per-trade
            # commit isolates failures to the single offending row.
            db.commit()
            new_count += 1

            if new_count % 500 == 0:
                logger.info(f"{new_count} new trades committed so far (processed {i + 1}/{len(raw_trades)})")

        except Exception as e:
            logger.warning(f"Skipping trade {i}: {e}")
            db.rollback()
            continue

    logger.info(f"Ingested {new_count} new trades (out of {len(raw_trades)} scraped)")
    return new_count


def get_recent_trades(db: Session, hours: int = 24) -> list[Trade]:
    """Get trades added in the last N hours."""
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    return (
        db.query(Trade)
        .filter(Trade.created_at >= cutoff)
        .order_by(Trade.created_at.desc())
        .all()
    )


def search_trades(
    db: Session,
    member_name: str | None = None,
    ticker: str | None = None,
    sector: str | None = None,
    transaction_type: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int = 100,
    offset: int = 0,
    owner: str | None = None,
    party: str | None = None,
    chamber: str | None = None,
    min_amount: float | None = None,
    max_amount: float | None = None,
) -> list[Trade]:
    """Search trades with optional filters."""
    query = db.query(Trade).join(Member)

    if member_name:
        # Split on whitespace and require every token to be a substring of the
        # member name. So "Tim Walberg" matches "Timothy Walberg" because "Tim"
        # is a substring of "Timothy" and "Walberg" matches. Single-token
        # queries still work like a plain ilike.
        tokens = [t for t in member_name.strip().split() if t]
        for tok in tokens:
            query = query.filter(Member.name.ilike(f"%{tok}%"))
    if party:
        query = query.filter(Member.party.ilike(f"%{party}%"))
    if chamber:
        query = query.filter(Member.chamber == chamber)
    if min_amount is not None:
        # Trade amount range overlaps [min_amount, +inf) when amount_high >= min_amount
        query = query.filter(Trade.amount_high >= min_amount)
    if max_amount is not None:
        # Trade amount range overlaps (-inf, max_amount] when amount_low <= max_amount
        query = query.filter(Trade.amount_low <= max_amount)
    if ticker:
        query = query.filter(Trade.ticker == ticker.upper())
    if sector:
        query = query.filter(Trade.sector.ilike(f"%{sector}%"))
    if transaction_type:
        query = query.filter(Trade.transaction_type.ilike(f"%{transaction_type}%"))
    if owner:
        query = query.filter(Trade.owner.ilike(f"%{owner}%"))
    if date_from:
        query = query.filter(Trade.transaction_date >= date_from)
    if date_to:
        query = query.filter(Trade.transaction_date <= date_to)

    # Newest disclosures first (filing date), then transaction date as tiebreak.
    return (
        query.order_by(Trade.filing_date.desc().nullslast(), Trade.transaction_date.desc().nullslast())
        .offset(offset).limit(limit).all()
    )
