"""
Closes the specific gaps in financials_metric_availability_report.xlsx -- the
headline `financials` table's per-metric/per-period completeness report
(Equity Share Capital, Net Profit, Face Value Of Equity Share Capital, sales,
Share Holder's Equity, Reserve & Surplus, Total Debt, Dividend Paid), for
Consolidated and Standalone independently.

For each symbol with 1+ missing (metric, period) slot on a given nature
("All Symbols" sheet, consolidated_missing_slots/standalone_missing_slots
columns, e.g. "Net Profit|2023Q2, Total Debt|2024"), resolves the distinct
(statement_type, year, GDFL period code) combos those slots imply -- a
quarterly slot needs ProfitLoss at that (year, quarter) only (PNL is the
only statement type fetched quarterly); an annual slot (bare year, no
quarter) could have come from ProfitLoss/BalanceSheet/CashFlow's own M12
filing (extract_metrics() pulls whichever labels are present regardless of
which statement was queried, same as fetch_historical_financials.py's own
fetch), so all three are tried for that year. Then, per combo:

  1. tries a local GDFL CSV export first -- same two source roots/layout
     backfill_standalone_and_consolidated_from_files.py already resolves
     (data/<nature>/<year>/<year><period>/<SYMBOL>_<StatementType>.csv, then
     upload_data_from_files/data_13_april_2026/<Nature>/<StatementType>/<year><period>/<SYMBOL>.csv)
  2. falls back to GDFL's live GetFinancialResults API (format=Csv) only
     when no local file is found, writing the raw response to
     data/<nature>/<year>/<year><period>/<SYMBOL>_<StatementType>.csv for
     next time (same convention fetch_consolidated_missing_from_report.py /
     fetch_standalone_missing_from_report.py use) -- GDFLClient already
     self-throttles to the account's hourly cap, so this is safe to run
     unattended.

Either way, once item rows are in hand they're run through the same
extraction/storage used everywhere else in this repo: extract_metrics() +
store_financials() for the headline `financials` table, and
extract_detailed_metrics() + upsert_detailed_metric() for
pnl_financials/balance_sheet_financials/cashflow_financials -- so a filing
pulled here also fills in anything those detailed tables were missing for
the same combo, at no extra cost.

Usage:
    python backfill_missing_metrics_from_report.py --plan-only
    python backfill_missing_metrics_from_report.py --symbols RELIANCE,TCS
    python backfill_missing_metrics_from_report.py --limit 5
    python backfill_missing_metrics_from_report.py
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import io
import json
import logging
import os
import re
import sys
import time

import pandas as pd
from dotenv import load_dotenv

from backfill_standalone_and_consolidated_from_files import _resolve_csv_path
from db.models.symbol import Symbol
from db.session import SessionLocal
from fetch_historical_financial_stock_details import (
    STATEMENT_TABLE_CONFIG,
    extract_detailed_metrics,
    load_metric_mappings,
    resolve_sector,
    upsert_detailed_metric,
)
from fetch_historical_financials import DEFAULT_EXCHANGE, FULL_YEAR_PERIOD
from financial_metrics import extract_metrics, fy_year_and_quarter, resolve_period_date, store_financials
from gdfl import GDFLAPIError, GDFLClient
from logging_setup import configure_logging
from upload_data_from_files.upload_script import _csv_items

load_dotenv()

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPORT_PATH = os.path.join(BASE_DIR, "financials_metric_availability_report.xlsx")
REPORT_SHEET = "All Symbols"
PROGRESS_FILE = os.path.join(BASE_DIR, ".backfill_missing_metrics_progress.json")

NATURE_DATA_DIR = {"Consolidated": "consolidated", "Standalone": "standalone"}
ANNUAL_STMT_TYPES = ("ProfitLoss", "BalanceSheet", "CashFlow")
QUARTER_CODE = {"Q1": "QJ", "Q2": "QS", "Q3": "QD", "Q4": "QM"}

_SLOT_RE = re.compile(r"^(?P<metric>.+)\|(?P<year>\d{4})(?P<quarter>Q[1-4])?$")

# Indian FY (April-March) quarter-end date implied by a requested (FY-start
# year, GDFL period code) pair, e.g. year=2025 M12/QM -> 2026-03-31,
# QJ -> 2025-06-30, QS -> 2025-09-30, QD -> 2025-12-31. Used only when a
# filing is missing DateOfEndOfReportingPeriod/DateOfEndOfFinancialYear --
# otherwise the actual filing date is always preferred.
_PERIOD_END_FROM_REQUEST = {
    "M12": lambda year: _dt.date(year + 1, 3, 31),
    "QJ": lambda year: _dt.date(year, 6, 30),
    "QS": lambda year: _dt.date(year, 9, 30),
    "QD": lambda year: _dt.date(year, 12, 31),
    "QM": lambda year: _dt.date(year + 1, 3, 31),
}


def fallback_period_date(year: int, period_code: str) -> _dt.date | None:
    fn = _PERIOD_END_FROM_REQUEST.get(period_code)
    return fn(year) if fn else None


def parse_slots(raw) -> set[tuple[int, str | None]]:
    """{(year, quarter_label_or_None)} parsed out of a 'Metric|2021, Metric|2022Q3, ...' slot
    string -- the metric name itself doesn't matter for refetching, only the period does."""
    periods: set[tuple[int, str | None]] = set()
    if not isinstance(raw, str) or not raw.strip():
        return periods
    for slot in raw.split(","):
        slot = slot.strip()
        if not slot:
            continue
        m = _SLOT_RE.match(slot)
        if not m:
            logger.warning("Could not parse missing slot %r", slot)
            continue
        periods.add((int(m.group("year")), m.group("quarter")))
    return periods


def combos_for_periods(periods: set[tuple[int, str | None]]) -> set[tuple[str, int, str]]:
    """{(statement_type, year, GDFL period code)} to (re)fetch for a set of missing periods."""
    combos: set[tuple[str, int, str]] = set()
    for year, quarter in periods:
        if quarter is None:
            for stmt_type in ANNUAL_STMT_TYPES:
                combos.add((stmt_type, year, FULL_YEAR_PERIOD))
        else:
            combos.add(("ProfitLoss", year, QUARTER_CODE[quarter]))
    return combos


def load_targets(symbols_filter: set[str] | None = None) -> dict[str, dict[str, set[tuple[str, int, str]]]]:
    """{symbol: {"Consolidated": {(stmt_type, year, period_code), ...}, "Standalone": {...}}}"""
    df = pd.read_excel(REPORT_PATH, sheet_name=REPORT_SHEET)

    targets: dict[str, dict[str, set[tuple[str, int, str]]]] = {}
    for _, row in df.iterrows():
        symbol = row["symbol"]
        if symbols_filter and symbol not in symbols_filter:
            continue
        cons_combos = combos_for_periods(parse_slots(row.get("consolidated_missing_slots")))
        stan_combos = combos_for_periods(parse_slots(row.get("standalone_missing_slots")))
        if not cons_combos and not stan_combos:
            continue
        targets[symbol] = {"Consolidated": cons_combos, "Standalone": stan_combos}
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


def _write_raw_csv(nature: str, symbol: str, year: int, period_code: str, stmt_type: str, raw_text: str) -> None:
    folder = os.path.join(BASE_DIR, "data", NATURE_DATA_DIR[nature], str(year), f"{year}{period_code}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{symbol}_{stmt_type}.csv")
    with open(path, "w", newline="") as f:
        f.write(raw_text)


def _store_items(
    db,
    symbol_id: int,
    symbol: str,
    nature: str,
    stmt_type: str,
    year: int,
    period_code: str,
    items: list[dict],
    rejected_symbols: dict[str, list[str]],
) -> tuple[int, int]:
    """Stores one nature's items into `financials` (headline) and the matching detailed
    per-sector table. Returns (headline_rows_written, detailed_rows_written)."""
    consolidated_items = items if nature == "Consolidated" else None
    standalone_items = items if nature == "Standalone" else None

    date = resolve_period_date(consolidated_items, standalone_items)
    if date is None:
        # Filing has no DateOfEndOfReportingPeriod/DateOfEndOfFinancialYear --
        # fall back to the Indian-FY quarter-end implied by what we actually
        # requested (year, period_code) rather than dropping the filing.
        date = fallback_period_date(year, period_code)
        if date is None:
            rejected_symbols.setdefault(symbol, []).append(
                f"no DateOfEndOfReportingPeriod/DateOfEndOfFinancialYear for {stmt_type} {period_code} {nature}, "
                f"and no fallback date for period code {period_code!r}"
            )
            return 0, 0
        logger.warning(
            "%s: %s %s%s %s has no DateOfEndOfReportingPeriod/DateOfEndOfFinancialYear, "
            "using requested-period fallback date %s",
            symbol, stmt_type, year, period_code, nature, date,
        )

    is_annual = period_code == FULL_YEAR_PERIOD
    frequency = "annual" if is_annual else "quarterly"
    fy_year, quarter = fy_year_and_quarter(date)
    stored_period = "" if is_annual else quarter

    headline_written = 0
    metrics = extract_metrics(items, symbol, rejected_symbols)
    if metrics:
        sources = {metric_name: nature for metric_name in metrics}
        headline_written = store_financials(
            db, symbol_id, metrics, sources, date,
            frequency=frequency, period=stored_period, year=fy_year,
        )

    detailed_written = 0
    sector = resolve_sector(consolidated_items, standalone_items, symbol)
    if sector is not None:
        sector_mapping = load_metric_mappings()[stmt_type].get(sector)
        if sector_mapping:
            detailed_metrics, detail_sources = extract_detailed_metrics(consolidated_items, standalone_items, sector_mapping)
            model = STATEMENT_TABLE_CONFIG[stmt_type]
            for metric_name, value in detailed_metrics.items():
                upsert_detailed_metric(
                    db, model,
                    symbol_id=symbol_id, statement_type=detail_sources[metric_name], date=date,
                    frequency=frequency, period=stored_period, metric_name=metric_name,
                    metric_value=value, year=fy_year,
                )
                detailed_written += 1

    return headline_written, detailed_written


def process_combo(
    db, symbol_id: int, symbol: str, nature: str, stmt_type: str, year: int, period_code: str,
    client: GDFLClient, rejected_symbols: dict[str, list[str]], *, use_local_file: bool = True,
) -> tuple[int, int, str | None]:
    """Resolves one (symbol, nature, statement, year, period) combo from a local file first
    (unless use_local_file=False, e.g. for a deliberate fresh-from-API pull), GDFL's live API
    otherwise. Returns (headline_written, detailed_written, skip_reason)."""
    if use_local_file:
        path = _resolve_csv_path(nature, stmt_type, year, period_code, symbol)
        if path:
            items = _csv_items(path)
            if items:
                h, d = _store_items(db, symbol_id, symbol, nature, stmt_type, year, period_code, items, rejected_symbols)
                if h or d:
                    return h, d, None

    try:
        raw_text = client.get_financial_results(
            exchange=DEFAULT_EXCHANGE,
            instrument_identifier=symbol,
            year=year,
            nature_of_report=nature,
            type=stmt_type,
            period=period_code,
            format="Csv",
        )
    except GDFLAPIError as exc:
        return 0, 0, f"GDFLAPIError: {exc}"

    if not isinstance(raw_text, str) or not raw_text.strip():
        return 0, 0, "empty response"

    items = list(csv.DictReader(io.StringIO(raw_text)))
    if not items:
        return 0, 0, "empty Value"

    h, d = _store_items(db, symbol_id, symbol, nature, stmt_type, year, period_code, items, rejected_symbols)
    if h or d:
        # Raw file is written only once we know the filing actually has usable
        # data -- a GDFL "nothing on file" response is as uninformative saved
        # to disk as it is for extraction.
        _write_raw_csv(nature, symbol, year, period_code, stmt_type, raw_text)
        return h, d, None
    return 0, 0, "no mappable metrics/date in API response"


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
    args = parser.parse_args()

    configure_logging("backfill_missing_metrics_from_report")
    load_metric_mappings()  # fail fast if the xlsx is missing/malformed

    symbols_filter = {s.strip() for s in args.symbols.split(",") if s.strip()} if args.symbols else None
    targets = load_targets(symbols_filter)
    all_items = sorted(targets.items())
    total_all = len(all_items)
    total_combos = sum(len(combos) for entry in targets.values() for combos in entry.values())
    print(f"Symbols with >=1 missing metric slot: {total_all}")
    print(f"Total (symbol, nature, statement, year, period) combos to resolve: {total_combos}")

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
        combos_here = sum(len(c) for _, entry in items for c in entry.values())
        print(f"Starting at index {start_index}: {len(items)} symbol(s), {combos_here} combo(s)")

    if args.plan_only:
        for symbol, entry in items[:30]:
            print(f"  {symbol}: Consolidated={len(entry['Consolidated'])} Standalone={len(entry['Standalone'])}")
        return

    db = SessionLocal()
    client = GDFLClient()
    rejected_symbols: dict[str, list[str]] = {}
    summary = {"combos": 0, "headline_written": 0, "detailed_written": 0, "skipped": 0}
    skip_reasons: dict[str, int] = {}
    try:
        db_symbols = {
            s.symbol: s.id
            for s in db.query(Symbol).filter(Symbol.symbol.in_([sym for sym, _ in items])).all()
        }

        total = len(items)
        for offset, (symbol, entry) in enumerate(items):
            idx = start_index + offset
            symbol_id = db_symbols.get(symbol)
            if symbol_id is None:
                logger.warning("[%s/%s] %s: not found in symbols table, skipped", idx, total_all, symbol)
                save_progress(idx, total_all, symbol)
                continue

            n_combos = sum(len(c) for c in entry.values())
            logger.info("[%s/%s] %s: %s combo(s)", idx, total_all, symbol, n_combos)

            symbol_headline = 0
            symbol_detailed = 0
            for nature, combos in entry.items():
                for stmt_type, year, period_code in sorted(combos):
                    h, d, skip_reason = process_combo(
                        db, symbol_id, symbol, nature, stmt_type, year, period_code, client, rejected_symbols
                    )
                    summary["combos"] += 1
                    summary["headline_written"] += h
                    summary["detailed_written"] += d
                    symbol_headline += h
                    symbol_detailed += d
                    if skip_reason:
                        summary["skipped"] += 1
                        skip_reasons[skip_reason] = skip_reasons.get(skip_reason, 0) + 1
            db.commit()
            save_progress(idx, total_all, symbol)

            if symbol_headline or symbol_detailed:
                logger.info("stored/updated %s headline row(s), %s detailed row(s)", symbol_headline, symbol_detailed)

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
    finally:
        db.close()


if __name__ == "__main__":
    main()
