"""
Fetch daily P/E, P/B and Dividend Yield for BSE and NSE indices into
`index_valuations` (db/models/index_valuation.py).

Sources (each exchange's own EOD CSV):
  BSE: https://www.bseindia.com/downloads/allindices/allindices_DDMMYYYY.csv
  NSE: https://www.niftyindices.com/Daily_Snapshot/ind_close_all_DDMMYYYY.csv

Confirmed empirically:
  - BSE's own download archive only retains ~23 months: the earliest date
    that returns real data is 2024-12-20; everything earlier 404s (real
    HTTP 404).
  - NSE's (niftyindices.com) archive goes back 5+ years; verified real
    data from at least 2020-01-01 through today. NSE's server returns
    HTTP 200 even for bogus/weekend/holiday dates (a branded HTML error
    page, not a real 404) - so "was there a trading day" is decided by
    whether the body actually looks like the real CSV, not by status code.

NSE's CSV has no separate index-code column (only "Index Name", e.g.
"Nifty 50") - index_code is derived by slugifying index_name (upper-cased,
non-alnum -> "_"), e.g. "Nifty 50" -> "NIFTY_50". BSE's CSV already has an
"Index Code" column (e.g. "SENSEX") and that's used directly.

Idempotent: a date already present in `index_valuations` for a given
exchange is skipped on re-run - that doubles as the resume/checkpoint
mechanism for a long backfill, no separate progress file needed.

Usage:
    python fetch_index_valuations.py --exchange NSE --backfill
    python fetch_index_valuations.py --exchange BSE --backfill
    python fetch_index_valuations.py --exchange NSE --date 2026-12-03   # daily cron
    python fetch_index_valuations.py --exchange NSE --start 2024-01-01 --end 2024-12-31
    python fetch_index_valuations.py --exchange NSE --date 2026-12-03 --dry-run
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import time
from datetime import date, datetime, timedelta

import requests
from sqlalchemy.orm import Session

from db.models.index_valuation import IndexValuation
from db.session import SessionLocal
from fetch_results_calendar import IST
from logging_setup import configure_logging

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

EXCHANGE_CONFIG = {
    "BSE": {
        "url": "https://www.bseindia.com/downloads/allindices/allindices_{:%d%m%Y}.csv",
        "referer": "https://www.bseindia.com/",
        "origin": "https://www.bseindia.com",
        # Confirmed empirically: BSE's own archive for this file 404s before this date.
        "earliest_available": date(2024, 12, 20),
        "code_field": "Index Code",
        "name_field": "Index Name",
        "close_field": "Close",
        "pe_field": "P/E",
        "pb_field": "P/B",
        "div_yield_field": "Div Yield",
        "header_marker": "Index Code",
    },
    "NSE": {
        "url": "https://www.niftyindices.com/Daily_Snapshot/ind_close_all_{:%d%m%Y}.csv",
        "referer": "https://www.niftyindices.com/",
        "origin": "https://www.niftyindices.com",
        # Confirmed empirically: real data as far back as tested (2020-01-01).
        "earliest_available": date(2020, 1, 1),
        "code_field": None,  # derived from name_field, see _slug_index_code()
        "name_field": "Index Name",
        "close_field": "Closing Index Value",
        "pe_field": "P/E",
        "pb_field": "P/B",
        "div_yield_field": "Div Yield",
        "header_marker": "Index Name",
    },
}


def _slug_index_code(index_name: str) -> str:
    slug = re.sub(r"[^A-Z0-9]+", "_", index_name.strip().upper())
    return slug.strip("_")


def _to_float(value) -> float | None:
    if value is None:
        return None
    value = str(value).strip()
    if value in ("", "-", "NA", "N/A", "#DIV/0!"):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def fetch_day(exchange: str, d: date) -> list[dict] | None:
    """Returns parsed rows for this trading day, or None if there's no data
    (weekend/holiday/not yet published/before the archive's earliest date)."""
    cfg = EXCHANGE_CONFIG[exchange]
    url = cfg["url"].format(d)
    headers = {**HEADERS, "Referer": cfg["referer"], "Origin": cfg["origin"]}

    resp = requests.get(url, headers=headers, timeout=30)
    if resp.status_code == 404:
        return None

    text = resp.text
    first_line = text.lstrip().splitlines()[0] if text.strip() else ""
    if cfg["header_marker"] not in first_line:
        # NSE returns HTTP 200 with a branded HTML error page for
        # weekends/holidays/bogus dates instead of a real 404 - this is
        # what actually distinguishes "no trading day" there.
        return None

    reader = csv.DictReader(io.StringIO(text))
    rows = []
    for row in reader:
        name = (row.get(cfg["name_field"]) or "").strip()
        if not name:
            continue
        code = (row.get(cfg["code_field"]) or "").strip() if cfg["code_field"] else _slug_index_code(name)
        if not code:
            continue
        rows.append({
            "index_code": code,
            "index_name": name,
            "close_price": _to_float(row.get(cfg["close_field"])),
            "pe": _to_float(row.get(cfg["pe_field"])),
            "pb": _to_float(row.get(cfg["pb_field"])),
            "div_yield": _to_float(row.get(cfg["div_yield_field"])),
        })
    return rows


def _existing_dates(db: Session, exchange: str, start: date, end: date) -> set[date]:
    rows = (
        db.query(IndexValuation.date)
        .filter(
            IndexValuation.exchange == exchange,
            IndexValuation.date >= start,
            IndexValuation.date <= end,
        )
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


def run(
    db: Session,
    exchange: str,
    start: date,
    end: date,
    sleep: float = 1.0,
    dry_run: bool = False,
) -> dict:
    exchange = exchange.upper()
    cfg = EXCHANGE_CONFIG[exchange]
    start = max(start, cfg["earliest_available"])

    stats = {"days_fetched": 0, "days_skipped_existing": 0, "days_no_data": 0, "rows_written": 0}
    if start > end:
        return stats

    already = _existing_dates(db, exchange, start, end)

    d = start
    while d <= end:
        if d in already:
            stats["days_skipped_existing"] += 1
            d += timedelta(days=1)
            continue

        rows = fetch_day(exchange, d)
        if not rows:
            stats["days_no_data"] += 1
            d += timedelta(days=1)
            time.sleep(sleep)
            continue

        for row in rows:
            db.add(IndexValuation(exchange=exchange, date=d, **row))
        stats["rows_written"] += len(rows)
        stats["days_fetched"] += 1

        if dry_run:
            db.rollback()
        else:
            db.commit()

        logger.info("%s %s: %d indices", exchange, d, len(rows))
        d += timedelta(days=1)
        time.sleep(sleep)

    return stats


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--exchange", required=True, choices=["BSE", "NSE"])
    parser.add_argument(
        "--backfill", action="store_true",
        help="Fetch from the exchange's earliest available date through yesterday (IST).",
    )
    parser.add_argument("--date", type=_parse_date, help="Fetch a single day (YYYY-MM-DD).")
    parser.add_argument("--start", type=_parse_date)
    parser.add_argument("--end", type=_parse_date)
    parser.add_argument("--sleep", type=float, default=1.0, help="Seconds to sleep between requests (politeness).")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Fetch and parse for real, but roll back instead of committing.",
    )
    args = parser.parse_args()

    configure_logging("fetch_index_valuations")

    yesterday = datetime.now(IST).date() - timedelta(days=1)
    if args.backfill:
        start, end = EXCHANGE_CONFIG[args.exchange]["earliest_available"], yesterday
    elif args.date:
        start = end = args.date
    elif args.start and args.end:
        start, end = args.start, args.end
    else:
        parser.error("Specify one of --backfill, --date, or --start/--end")
        return

    db = SessionLocal()
    try:
        stats = run(db, args.exchange, start, end, sleep=args.sleep, dry_run=args.dry_run)
        logger.info("Done: %s", stats)
        print(stats)
    finally:
        db.close()


if __name__ == "__main__":
    main()
