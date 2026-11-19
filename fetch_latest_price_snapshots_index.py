"""
Incremental OHLCV updater for `price_snapshots_index` (db/models/price_snapshots_index.py).

For every distinct `index_name` already present in price_snapshots_index,
finds the latest `date` stored for that index, then fetches just the missing
days -- from the day after that latest date through yesterday (today-1, IST)
-- via GDFL's GetHistory endpoint (gdfl/client.py's GDFLClient.get_history()).

Indices aren't tied to the `symbols` table (price_snapshots_index has no
symbol_id FK, just a free-text index_name), and there is no xlsx driving
this script -- the set of indices to update is read directly from the
distinct index_name values already in price_snapshots_index (per-run
instructions: this script does not discover brand-new indices on its own).

Exchange: tries NSE_IDX first, then BSE_IDX, for every index (per-run
instructions: "both of them"). As of 2026-10-30 this account has NSE_IDX
disabled entirely ("Data for requested exchange is disabled" -- the same
account-level NSE restriction already noted in gdfl/client.py's module
docstring for equities, confirmed live via GDFLClient.get_instruments
(exchange="NSE_IDX") too), and BSE_IDX does not carry the NIFTY_* index set
stored in this table (BSE has its own, differently-named index list --
confirmed live via GDFLClient.get_instruments(exchange="BSE_IDX"), which
lists BSE's own indices like BANKEX/AUTO/BS1000, no NIFTY_* names). So on
the current GDFL_ACCESS_KEY, every index already in this table currently
comes back with zero new rows from both exchanges.

This script still tries both exchanges every run (in case the key is
upgraded or an index's data becomes available), and never fails hard on a
missing/disabled exchange -- it records, per index, how many calendar days
of data are missing and prints a clear "still missing" report at the end
instead of crashing.

Usage:
    python fetch_latest_price_snapshots_index.py
    python fetch_latest_price_snapshots_index.py --indices NIFTY_50,NIFTY_BANK
    python fetch_latest_price_snapshots_index.py --exchanges NSE_IDX --dry-run
"""
from __future__ import annotations

import argparse
import logging
import os
import time
from datetime import date, datetime, timedelta

from dotenv import load_dotenv
from sqlalchemy import func
from sqlalchemy.orm import Session

from db.models.price_snapshots_index import PriceSnapshotIndex
from db.session import SessionLocal
from fetch_results_calendar import IST
from gdfl import GDFLClient
from gdfl.exceptions import GDFLAPIError
from logging_setup import configure_logging

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_EXCHANGES = ["NSE_IDX", "BSE_IDX"]
USER_TAG = "decodeAlpha"


def distinct_index_names(db: Session) -> list[str]:
    rows = db.query(PriceSnapshotIndex.index_name).distinct().order_by(PriceSnapshotIndex.index_name).all()
    return [r[0] for r in rows]


def latest_dates_by_index(db: Session) -> dict[str, date]:
    """{index_name: latest `date` already stored} for every index with at least one row."""
    rows = (
        db.query(PriceSnapshotIndex.index_name, func.max(PriceSnapshotIndex.date))
        .group_by(PriceSnapshotIndex.index_name)
        .all()
    )
    return {index_name: latest for index_name, latest in rows}


def fetch_index_history(
    client: GDFLClient, index_name: str, exchange: str, from_date: date, to_date: date,
) -> tuple[list[dict], str | None]:
    """Returns (ohlc_rows, error_message). error_message is set only on a hard API error
    (e.g. exchange disabled); an empty-but-successful response is ([], None)."""
    try:
        resp = client.get_history(
            index_name,
            exchange=exchange,
            periodicity="DAY",
            period=1,
            from_date=from_date,
            to_date=to_date,
            user_tag=USER_TAG,
        )
    except GDFLAPIError as exc:
        return [], str(exc)
    if not isinstance(resp, dict):
        return [], f"Unexpected non-JSON response: {str(resp)[:200]}"
    return resp.get("OHLC", []), None


def insert_index_snapshots(index_name: str, ohlc: list[dict], db: Session) -> int:
    existing_dates = set(
        r[0] for r in db.query(PriceSnapshotIndex.date).filter(PriceSnapshotIndex.index_name == index_name).all()
    )
    to_insert = []
    for row in ohlc:
        d = datetime.utcfromtimestamp(row["LASTTRADETIME"] // 1000).date()
        if d in existing_dates:
            continue
        to_insert.append(PriceSnapshotIndex(
            index_name=index_name,
            date=d,
            open_price=row.get("OPEN"),
            close_price=row.get("CLOSE"),
            high=row.get("HIGH"),
            low=row.get("LOW"),
            volume=row.get("TRADEDQTY", 0),
        ))
        existing_dates.add(d)
    if to_insert:
        db.bulk_save_objects(to_insert)
    return len(to_insert)


def run_incremental_index_update(
    exchanges: list[str],
    limit: int | None,
    sleep: float,
    api_key: str,
    indices_filter: set[str] | None = None,
    dry_run: bool = False,
    db: Session | None = None,
) -> dict:
    """
    `db` lets a caller pass in a session it already owns; when omitted, this
    opens and closes its own. Returns a summary dict, including a `still_missing`
    list of {index_name, calendar_days_missing, reason} for anything this run
    could not fully fill in -- the thing to report back when data isn't available.

    `dry_run=True` still calls the real GetHistory API (no other way to know
    what's available) but rolls back instead of committing.
    """
    owns_db = db is None
    if owns_db:
        db = SessionLocal()
    client = GDFLClient(access_key=api_key)
    summary = {
        "indices_found": 0,
        "indices_up_to_date": 0,
        "indices_updated": 0,
        "rows_inserted": 0,
        "still_missing": [],
    }
    try:
        index_names = distinct_index_names(db)
        if indices_filter:
            index_names = [n for n in index_names if n in indices_filter]
        if limit:
            index_names = index_names[:limit]
        summary["indices_found"] = len(index_names)

        latest_by_index = latest_dates_by_index(db)
        yesterday = (datetime.now(IST) - timedelta(days=1)).date()

        prefix = "[DRY RUN] " if dry_run else ""
        logger.info(
            "%sFound %s index(es) in price_snapshots_index; filling OHLCV gaps up to %s (today-1, IST) "
            "via exchanges=%s", prefix, len(index_names), yesterday, exchanges,
        )

        for idx, index_name in enumerate(index_names, start=1):
            latest = latest_by_index.get(index_name)
            if latest is None:
                logger.warning("%s[%s/%s] %s has no existing rows; skipping (nothing to anchor from)",
                                prefix, idx, len(index_names), index_name)
                continue

            from_date = latest + timedelta(days=1)
            calendar_days_missing = (yesterday - latest).days

            if from_date > yesterday:
                logger.info("%s[%s/%s] %s already up to date (latest=%s)", prefix, idx, len(index_names), index_name, latest)
                summary["indices_up_to_date"] += 1
                continue

            logger.info(
                "%s[%s/%s] %s: fetching %s -> %s (latest stored: %s, %s calendar day(s) behind)",
                prefix, idx, len(index_names), index_name, from_date, yesterday, latest, calendar_days_missing,
            )

            added = 0
            exchange_used = None
            errors: list[str] = []
            for exchange in exchanges:
                ohlc_data, error = fetch_index_history(client, index_name, exchange, from_date, yesterday)
                if error:
                    errors.append(f"{exchange}: {error}")
                    logger.warning("%s%s via %s failed: %s", prefix, index_name, exchange, error)
                    continue
                if not ohlc_data:
                    logger.info("%s%s via %s returned no rows for %s -> %s", prefix, index_name, exchange, from_date, yesterday)
                    continue
                added = insert_index_snapshots(index_name, ohlc_data, db)
                exchange_used = exchange
                if added:
                    break

            if dry_run:
                db.rollback()
            else:
                db.commit()

            verb = "would insert" if dry_run else "inserted"
            if added:
                logger.info("%s%s %s new record(s) for %s via %s", prefix, verb, added, index_name, exchange_used)
                summary["indices_updated"] += 1
                summary["rows_inserted"] += added
            else:
                reason = "; ".join(errors) if errors else f"no data returned from {exchanges}"
                logger.warning(
                    "%sNo new data for %s (still %s calendar day(s) behind, latest=%s): %s",
                    prefix, index_name, calendar_days_missing, latest, reason,
                )
                summary["still_missing"].append({
                    "index_name": index_name,
                    "latest_date_stored": latest.isoformat(),
                    "calendar_days_missing": calendar_days_missing,
                    "reason": reason,
                })

            if sleep and idx < len(index_names):
                time.sleep(sleep)
    except Exception as e:
        logger.exception("Incremental index snapshot update failed")
        summary["error"] = str(e)
    finally:
        if owns_db:
            db.close()
    return summary


def main():
    parser = argparse.ArgumentParser(
        description="For every index already in price_snapshots_index, fetch OHLCV (GDFL GetHistory) "
        "from the day after its latest stored row through yesterday (today-1, IST), trying each "
        "exchange in --exchanges in order, and insert only the missing dates."
    )
    parser.add_argument(
        "--exchanges", default=",".join(DEFAULT_EXCHANGES),
        help=f"Comma-separated exchanges to try in order for every index (default: {','.join(DEFAULT_EXCHANGES)}).",
    )
    parser.add_argument("--indices", help="Comma-separated index_name list to restrict to (for testing).")
    parser.add_argument("--limit", type=int, default=None, help="Max number of indices to process.")
    parser.add_argument("--sleep", type=float, default=0.0, help="Seconds to sleep between indices (rate limiting).")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Still call GetHistory for real, but roll back instead of committing -- nothing is written.",
    )
    args = parser.parse_args()

    configure_logging("fetch_latest_price_snapshots_index")
    api_key = os.environ.get("GDFL_ACCESS_KEY")
    if not api_key:
        raise SystemExit("GDFL_ACCESS_KEY is not set (.env or environment).")

    exchanges = [e.strip() for e in args.exchanges.split(",") if e.strip()]
    indices_filter = {s.strip() for s in args.indices.split(",") if s.strip()} if args.indices else None

    summary = run_incremental_index_update(
        exchanges=exchanges,
        limit=args.limit,
        sleep=args.sleep,
        api_key=api_key,
        indices_filter=indices_filter,
        dry_run=args.dry_run,
    )

    prefix = "[DRY RUN] " if args.dry_run else ""
    logger.info("%sDone: indices_found=%s up_to_date=%s updated=%s rows_inserted=%s",
                prefix, summary["indices_found"], summary["indices_up_to_date"],
                summary["indices_updated"], summary["rows_inserted"])
    if summary["still_missing"]:
        logger.warning("%s%s index(es) still have missing data:", prefix, len(summary["still_missing"]))
        for item in summary["still_missing"]:
            logger.warning(
                "%s  - %s: %s calendar day(s) missing since %s -- %s",
                prefix, item["index_name"], item["calendar_days_missing"],
                item["latest_date_stored"], item["reason"],
            )


if __name__ == "__main__":
    main()
