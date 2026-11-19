"""
Backfills BOTH Standalone and Consolidated data, for every (FY-start year,
period) combo in fetch_historical_financials.STATEMENT_YEAR_PERIODS --
FY2021-22 Q1 through FY2026-27 Q1, unchanged -- from already-downloaded local
CSV exports, into `financials` AND `pnl_financials`/`balance_sheet_financials`/
`cashflow_financials`, using the exact same extraction/storage logic as the
live-API path (store_financials_for_symbol() / store_detailed_financials_for_symbol(),
both imported unchanged). Both of those now store each nature (Consolidated,
Standalone) as its own row instead of merging down to one Consolidated-
priority winner per metric, so this backfill lands both natures wherever
both are available on disk.

Per (statement type, year, period, nature) combo, the source CSV is resolved
from two possible local dumps, preferring the newer/targeted one:
  1. data/{standalone,consolidated}/<year>/<year><period>/<SYMBOL>_<StatementType>.csv
     (written by fetch_standalone_missing_from_report.py /
     fetch_consolidated_missing_from_report.py)
  2. upload_data_from_files/data_13_april_2026/{Standalone,Consolidated}/<StatementType>/<year><period>/<SYMBOL>.csv
     (the original bulk GDFL CSV dump)
A combo missing from both sources is simply skipped for that nature, same as
a missing (nature, year, period) combo on the live-API path.

Usage:
    python backfill_standalone_and_consolidated_from_files.py --symbols RELIANCE,TCS
    python backfill_standalone_and_consolidated_from_files.py --limit 5
    python backfill_standalone_and_consolidated_from_files.py
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

from sqlalchemy.orm import Session

from db.models.symbol import Symbol
from db.session import SessionLocal
from fetch_historical_financial_stock_details import load_metric_mappings, store_detailed_financials_for_symbol
from fetch_historical_financials import STATEMENT_TYPES, STATEMENT_YEAR_PERIODS, store_financials_for_symbol
from logging_setup import configure_logging
from upload_data_from_files.upload_script import _csv_items

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROGRESS_FILE = os.path.join(BASE_DIR, ".backfill_both_natures_progress.json")

DATA_ROOT = os.path.join(BASE_DIR, "data")
UPLOAD_ROOT = os.path.join(BASE_DIR, "upload_data_from_files", "data_13_april_2026")

# nature -> (data/ subfolder name, upload_data_from_files subfolder name)
NATURE_DIRS = {
    "Consolidated": ("consolidated", "Consolidated"),
    "Standalone": ("standalone", "Standalone"),
}


def _resolve_csv_path(nature: str, stmt_type: str, year: int, period: str, symbol: str) -> str | None:
    data_dir_name, upload_dir_name = NATURE_DIRS[nature]

    data_path = os.path.join(DATA_ROOT, data_dir_name, str(year), f"{year}{period}", f"{symbol}_{stmt_type}.csv")
    if os.path.exists(data_path):
        return data_path

    upload_path = os.path.join(UPLOAD_ROOT, upload_dir_name, stmt_type, f"{year}{period}", f"{symbol}.csv")
    if os.path.exists(upload_path):
        return upload_path

    return None


def fetch_historical_financials_from_local_files(symbol: str) -> dict:
    """
    Same nested shape as fetch_historical_financials.fetch_historical_financials():
        {stmt_type: {year: {period: {nature: {"Value": [...]} or {"error": "..."}}}}}
    sourced from local CSV files instead of GDFL's live API.
    """
    results: dict = {}
    for stmt_type in STATEMENT_TYPES:
        results[stmt_type] = {}
        for year, period in STATEMENT_YEAR_PERIODS.get(stmt_type, []):
            results[stmt_type].setdefault(year, {})[period] = {}
            for nature in ("Consolidated", "Standalone"):
                path = _resolve_csv_path(nature, stmt_type, year, period, symbol)
                items = _csv_items(path) if path else None
                results[stmt_type][year][period][nature] = (
                    {"Value": items} if items is not None
                    else {"error": f"missing file for {nature} {stmt_type} {year}{period}"}
                )
    return results


def load_progress() -> dict:
    if not os.path.exists(PROGRESS_FILE):
        return {}
    try:
        with open(PROGRESS_FILE) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_progress(index: int, total: int, symbol: str) -> None:
    with open(PROGRESS_FILE, "w") as f:
        json.dump(
            {
                "last_index": index,
                "total": total,
                "last_symbol": symbol,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
            f,
            indent=2,
        )


def prompt_start_index(default_index: int) -> int:
    prompt = f"Start from which index? [default: {default_index}]: "
    try:
        raw = input(prompt).strip()
    except EOFError:
        return default_index
    if not raw:
        return default_index
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid index '%s', using default %s.", raw, default_index)
        return default_index


def main():
    parser = argparse.ArgumentParser(
        description="Backfill both Standalone and Consolidated data (FY2021-22 Q1 - FY2026-27 Q1) "
                    "from local GDFL CSV exports into financials/pnl_financials/"
                    "balance_sheet_financials/cashflow_financials."
    )
    parser.add_argument("--symbols", help="Comma-separated symbol list to restrict to (for testing).")
    parser.add_argument("--limit", type=int, help="Only process the first N symbols (for testing).")
    parser.add_argument(
        "--start-index",
        type=int,
        help="1-based index in the symbol list to start from, skipping the interactive prompt "
        "(use this for cron/non-interactive runs).",
    )
    args = parser.parse_args()

    configure_logging("backfill_standalone_and_consolidated_from_files")
    load_metric_mappings()  # fail fast if the xlsx is missing/malformed

    db: Session = SessionLocal()
    try:
        if args.symbols:
            requested = [s.strip() for s in args.symbols.split(",") if s.strip()]
            db_symbols = (
                db.query(Symbol).filter(Symbol.symbol.in_(requested)).order_by(Symbol.symbol).all()
            )
        else:
            db_symbols = (
                db.query(Symbol).filter(Symbol.symbol.isnot(None)).order_by(Symbol.symbol).all()
            )

        total = len(db_symbols)
        logger.info("%s symbol(s) to process.", total)

        progress = load_progress()
        default_start_index = progress.get("last_index", 0) + 1 if progress else 1
        default_start_index = min(default_start_index, total) if total else 1

        if args.start_index is not None:
            start_index = args.start_index
        elif args.symbols:
            start_index = 1
        elif sys.stdin.isatty():
            if progress.get("last_symbol"):
                logger.info("Last run stopped at index %s (%s).", progress["last_index"], progress["last_symbol"])
            start_index = prompt_start_index(default_start_index)
        else:
            start_index = default_start_index

        start_index = max(1, start_index)
        db_symbols = db_symbols[start_index - 1:]

        if args.limit:
            db_symbols = db_symbols[: args.limit]

        rejected_symbols: dict[str, list[str]] = {}
        for idx, db_symbol in enumerate(db_symbols, start=start_index):
            symbol = db_symbol.symbol
            logger.info("[%s/%s] %s", idx, total, symbol)

            data = fetch_historical_financials_from_local_files(symbol)
            written_financials = store_financials_for_symbol(db, db_symbol.id, symbol, data, rejected_symbols)
            written_detailed = store_detailed_financials_for_symbol(db, db_symbol.id, symbol, data, rejected_symbols)
            db.commit()
            save_progress(idx, total, symbol)
            if written_financials or written_detailed:
                logger.info(
                    "stored/updated %s financials row(s), %s detailed row(s)",
                    written_financials, written_detailed,
                )

        if rejected_symbols:
            for symbol, reasons in rejected_symbols.items():
                for reason in reasons:
                    logger.warning("%s: %s", symbol, reason)
    finally:
        db.close()


if __name__ == "__main__":
    main()
