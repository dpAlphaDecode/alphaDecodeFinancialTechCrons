"""
Closes the Standalone gaps in financials_metric_availability_report.xlsx for
exactly the ONLY_CONSOLIDATED and NEITHER symbols ("All Symbols" sheet,
classification column) -- i.e. every symbol that does NOT already have a
complete Standalone picture. Consolidated is left untouched here; use
backfill_missing_metrics_from_report.py for the general (both-natures) case.

Reuses backfill_missing_metrics_from_report.py's own combo resolution/storage
unchanged: parse_slots()/combos_for_periods() turn standalone_missing_slots
("Net Profit|2023Q2, Total Debt|2024") into (statement_type, year, GDFL
period code) combos, and process_combo() resolves each combo from a local
GDFL CSV export first --
  1. data/standalone/<year>/<year><period>/<SYMBOL>_<StatementType>.csv
  2. upload_data_from_files/data_13_april_2026/Standalone/<StatementType>/<year><period>/<SYMBOL>.csv
-- falling back to GDFL's live GetFinancialResults API (format=Csv) only when
neither local file exists, writing the raw response to
data/standalone/<year>/<year><period>/<SYMBOL>_<StatementType>.csv for next
time. Either way, results are stored into both `financials` (headline) and
the matching pnl_financials/balance_sheet_financials/cashflow_financials
detailed table, same as everywhere else in this repo.

Usage:
    python backfill_standalone_for_only_consolidated_and_neither.py --plan-only
    python backfill_standalone_for_only_consolidated_and_neither.py --limit 5
    python backfill_standalone_for_only_consolidated_and_neither.py --symbols RELIANCE,TCS
    python backfill_standalone_for_only_consolidated_and_neither.py
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

import pandas as pd
from dotenv import load_dotenv

from backfill_missing_metrics_from_report import (
    REPORT_PATH,
    REPORT_SHEET,
    combos_for_periods,
    parse_slots,
    process_combo,
)
from db.models.symbol import Symbol
from db.session import SessionLocal
from fetch_historical_financial_stock_details import load_metric_mappings
from gdfl import GDFLClient
from logging_setup import configure_logging

load_dotenv()

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROGRESS_FILE = os.path.join(BASE_DIR, ".backfill_standalone_only_consolidated_neither_progress.json")

TARGET_CLASSIFICATIONS = {"ONLY_CONSOLIDATED", "NEITHER"}


def load_targets(symbols_filter: set[str] | None = None) -> dict[str, set[tuple[str, int, str]]]:
    """{symbol: {(stmt_type, year, period_code), ...}} for every ONLY_CONSOLIDATED/NEITHER
    symbol with >=1 missing (metric, period) slot on the Standalone side."""
    df = pd.read_excel(REPORT_PATH, sheet_name=REPORT_SHEET)

    targets: dict[str, set[tuple[str, int, str]]] = {}
    for _, row in df.iterrows():
        if row.get("classification") not in TARGET_CLASSIFICATIONS:
            continue
        symbol = row["symbol"]
        if symbols_filter and symbol not in symbols_filter:
            continue
        combos = combos_for_periods(parse_slots(row.get("standalone_missing_slots")))
        if not combos:
            continue
        targets[symbol] = combos
    return targets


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
            {"last_index": index, "total": total, "last_symbol": symbol, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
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
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbols", help="Comma-separated symbol list to restrict to (for testing).")
    parser.add_argument("--limit", type=int, help="Only process the first N symbols-with-gaps (for testing).")
    parser.add_argument(
        "--start-index", type=int,
        help="1-based index (into the symbols-with-gaps list) to start from, skipping the "
        "interactive prompt (use this for cron/non-interactive runs).",
    )
    parser.add_argument("--plan-only", action="store_true", help="Print the call plan and exit, no network/DB calls.")
    parser.add_argument(
        "--api-only", action="store_true",
        help="Skip the local-file check entirely and always hit GDFL's live API "
        "(still writes the raw CSV response to data/standalone/... as usual).",
    )
    parser.add_argument(
        "--no-data-report", help="Path to write a JSON report of symbols that ended up with "
        "zero rows written and the per-combo reason why (default: "
        ".no_standalone_data_<timestamp>.json next to this script).",
    )
    args = parser.parse_args()

    configure_logging("backfill_standalone_for_only_consolidated_and_neither")
    load_metric_mappings()  # fail fast if the xlsx is missing/malformed

    symbols_filter = {s.strip() for s in args.symbols.split(",") if s.strip()} if args.symbols else None
    targets = load_targets(symbols_filter)
    all_items = sorted(targets.items())
    total_all = len(all_items)
    total_combos = sum(len(combos) for combos in targets.values())
    print(f"ONLY_CONSOLIDATED/NEITHER symbols with >=1 missing Standalone slot: {total_all}")
    print(f"Total (symbol, statement, year, period) combos to resolve: {total_combos}")

    progress = load_progress()
    default_start_index = progress.get("last_index", 0) + 1 if progress else 1
    default_start_index = min(default_start_index, total_all) if total_all else 1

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
    items = all_items[start_index - 1 :]
    if args.limit:
        items = items[: args.limit]

    if start_index > 1 or args.limit:
        combos_here = sum(len(c) for _, c in items)
        print(f"Starting at index {start_index}: {len(items)} symbol(s), {combos_here} combo(s)")

    if args.plan_only:
        for symbol, combos in items[:30]:
            print(f"  {symbol}: Standalone={len(combos)}")
        return

    db = SessionLocal()
    client = GDFLClient()
    rejected_symbols: dict[str, list[str]] = {}
    summary = {"combos": 0, "headline_written": 0, "detailed_written": 0, "skipped": 0}
    skip_reasons: dict[str, int] = {}
    no_data_symbols: dict[str, list[str]] = {}
    try:
        db_symbols = {
            s.symbol: s.id
            for s in db.query(Symbol).filter(Symbol.symbol.in_([sym for sym, _ in items])).all()
        }

        total = len(items)
        for offset, (symbol, combos) in enumerate(items):
            idx = start_index + offset
            symbol_id = db_symbols.get(symbol)
            if symbol_id is None:
                logger.warning("[%s/%s] %s: not found in symbols table, skipped", idx, total_all, symbol)
                save_progress(idx, total_all, symbol)
                no_data_symbols[symbol] = ["symbol not found in symbols table"]
                continue

            logger.info("[%s/%s] %s: %s combo(s)", idx, total_all, symbol, len(combos))

            symbol_headline = 0
            symbol_detailed = 0
            combo_reasons: list[str] = []
            for stmt_type, year, period_code in sorted(combos):
                h, d, skip_reason = process_combo(
                    db, symbol_id, symbol, "Standalone", stmt_type, year, period_code, client, rejected_symbols,
                    use_local_file=not args.api_only,
                )
                summary["combos"] += 1
                summary["headline_written"] += h
                summary["detailed_written"] += d
                symbol_headline += h
                symbol_detailed += d
                if skip_reason:
                    summary["skipped"] += 1
                    skip_reasons[skip_reason] = skip_reasons.get(skip_reason, 0) + 1
                    combo_reasons.append(f"{stmt_type} {year}{period_code}: {skip_reason}")
            db.commit()
            save_progress(idx, total_all, symbol)

            if symbol_headline or symbol_detailed:
                logger.info("stored/updated %s headline row(s), %s detailed row(s)", symbol_headline, symbol_detailed)
            else:
                no_data_symbols[symbol] = combo_reasons or ["no combos attempted"]

        print(
            f"\nDone. Combos processed: {summary['combos']}, headline rows written: "
            f"{summary['headline_written']}, detailed rows written: {summary['detailed_written']}, "
            f"skipped: {summary['skipped']}"
        )
        if skip_reasons:
            print("Skip reasons:")
            for reason, count in sorted(skip_reasons.items(), key=lambda kv: -kv[1]):
                print(f"  {count:6d}  {reason}")
        if rejected_symbols:
            for symbol, reasons in rejected_symbols.items():
                for reason in reasons:
                    logger.warning("%s: %s", symbol, reason)

        if no_data_symbols:
            report_path = args.no_data_report or os.path.join(
                BASE_DIR, f".no_standalone_data_{time.strftime('%Y%m%d_%H%M%S')}.json"
            )
            with open(report_path, "w") as f:
                json.dump(no_data_symbols, f, indent=2)
            print(f"\n{len(no_data_symbols)} symbol(s) got zero new rows this run. Reasons written to {report_path}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
