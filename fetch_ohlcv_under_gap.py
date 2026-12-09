"""
One-off OHLCV gap-update: for every ACCEPTED symbol, computes the gap (in
days) between its latest stored `price_snapshots` row and yesterday
(today-1, IST). If that gap is under --gap-threshold-days (default 15),
fetches and inserts the missing days via GDFL's GetHistory, same as
fetch_latest_price_snapshots.run_incremental_update() (reuses its
fetch_history_range()/insert_price_snapshots()/latest_dates_by_symbol()
unchanged).

Symbols whose gap is >= the threshold (including symbols with no rows at
all, i.e. "infinite" gap) are left untouched -- not fetched -- and their
symbol codes are written one-per-line to a txt file instead, for manual
follow-up (large gaps are more likely to need a real backfill than a
same-day incremental top-up).

Usage:
    python fetch_ohlcv_under_gap.py
    python fetch_ohlcv_under_gap.py --gap-threshold-days 15 --status ACCEPTED
    python fetch_ohlcv_under_gap.py --output /path/to/large_gap_symbols.txt
"""
from __future__ import annotations

import argparse
import logging
import os
from datetime import datetime, timedelta

from dotenv import load_dotenv

from db.models.price_snapshots import PriceSnapshot
from db.models.symbol import Symbol
from db.session import SessionLocal
from fetch_latest_price_snapshots import (
    DEFAULT_EXCHANGE,
    fetch_history_range,
    latest_dates_by_symbol,
)
from fetch_price_snapshots import insert_price_snapshots
from fetch_results_calendar import IST
from logging_setup import configure_logging

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_GAP_THRESHOLD_DAYS = 15
DEFAULT_OUTPUT_PATH = (
    "/home/decodeup/Documents/Dhruv_alpha_decode/main_alphaDecode/"
    "alphaDecode-lovable/docs/large_ohlcv_gap_symbols.txt"
)


def run(
    status: str | None,
    exchange: str,
    gap_threshold_days: int,
    output_path: str,
    api_key: str,
    db=None,
) -> dict:
    owns_db = db is None
    if owns_db:
        db = SessionLocal()
    summary = {
        "symbols_found": 0,
        "symbols_up_to_date": 0,
        "symbols_fetched": 0,
        "symbols_skipped_large_gap": 0,
        "symbols_skipped_no_data": 0,
        "rows_inserted": 0,
    }
    large_gap_symbols: list[str] = []
    try:
        query = db.query(Symbol)
        if status:
            query = query.filter(Symbol.final_status == status)
        query = query.order_by(Symbol.id.asc())
        symbols = query.all()
        summary["symbols_found"] = len(symbols)

        latest_by_symbol = latest_dates_by_symbol(db, PriceSnapshot)
        yesterday = (datetime.now(IST) - timedelta(days=1)).date()

        logger.info(
            "Found %s symbol(s); gap threshold=%s day(s), as of yesterday=%s",
            len(symbols), gap_threshold_days, yesterday,
        )

        for idx, sym in enumerate(symbols, start=1):
            latest = latest_by_symbol.get(sym.id)
            gap_days = (yesterday - latest).days if latest is not None else None

            if gap_days is not None and gap_days <= 0:
                summary["symbols_up_to_date"] += 1
                continue

            if gap_days is None or gap_days >= gap_threshold_days:
                logger.info(
                    "[%s/%s] %s: gap=%s day(s) >= threshold, skipping (large gap)",
                    idx, len(symbols), sym.symbol, gap_days,
                )
                summary["symbols_skipped_large_gap"] += 1
                large_gap_symbols.append(sym.symbol)
                continue

            from_date = latest + timedelta(days=1)
            sym_exchange = sym.exchange or exchange
            logger.info(
                "[%s/%s] %s: gap=%s day(s), fetching %s -> %s",
                idx, len(symbols), sym.symbol, gap_days, from_date, yesterday,
            )
            ohlc_data = fetch_history_range(sym.symbol, sym_exchange, from_date, yesterday, api_key)
            if not ohlc_data:
                logger.warning("Skipping %s, no data for %s -> %s", sym.symbol, from_date, yesterday)
                summary["symbols_skipped_no_data"] += 1
                continue

            added = insert_price_snapshots(sym.id, ohlc_data, db, model=PriceSnapshot)
            db.commit()
            summary["symbols_fetched"] += 1
            summary["rows_inserted"] += added

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, "w") as f:
            f.write("\n".join(large_gap_symbols) + ("\n" if large_gap_symbols else ""))
        summary["output_path"] = output_path
        summary["large_gap_symbol_count"] = len(large_gap_symbols)
        logger.info("Wrote %s large-gap symbol(s) to %s", len(large_gap_symbols), output_path)
    except Exception as e:
        logger.exception("OHLCV gap update failed")
        summary["error"] = str(e)
    finally:
        if owns_db:
            db.close()
    return summary


def main():
    parser = argparse.ArgumentParser(
        description="Fetch/insert OHLCV only for symbols whose gap since their latest stored row is "
        "under --gap-threshold-days; write symbols left untouched (gap >= threshold, or no data at all) "
        "to a txt file."
    )
    parser.add_argument("--status", default="ACCEPTED", help="Symbol.final_status filter (default: ACCEPTED).")
    parser.add_argument("--exchange", default=DEFAULT_EXCHANGE, help="Fallback exchange for symbols with no Symbol.exchange set.")
    parser.add_argument("--gap-threshold-days", type=int, default=DEFAULT_GAP_THRESHOLD_DAYS)
    parser.add_argument("--output", default=DEFAULT_OUTPUT_PATH, help="Path to write the large-gap symbols txt file.")
    args = parser.parse_args()

    configure_logging("fetch_ohlcv_under_gap")
    api_key = os.environ.get("GDFL_ACCESS_KEY")
    if not api_key:
        raise SystemExit("GDFL_ACCESS_KEY is not set (.env or environment).")

    summary = run(
        status=args.status or None,
        exchange=args.exchange,
        gap_threshold_days=args.gap_threshold_days,
        output_path=args.output,
        api_key=api_key,
    )
    logger.info("Done: %s", summary)


if __name__ == "__main__":
    main()
