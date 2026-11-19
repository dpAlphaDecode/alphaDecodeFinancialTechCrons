"""
Fetches GDFL PNL (ProfitLoss) data for FY2025-Q4 (GDFL period code "QM",
DateOfEndOfReportingPeriod 2026-03-31) -- both Consolidated and Standalone --
for every ACCEPTED symbol already listed by then.

FY2025-Q4 is past generate_financials_period_report.py's PNL_CEIL = (2025, 3),
so it's outside the range that script/fetch_standalone_missing_from_report.py
expect or backfill; this is a one-off fetch to pull it in now that the
quarter has actually closed and results have started filing.

Same approach as fetch_standalone_missing_from_report.py: one GetFinancialResults
call per (symbol, nature) combo, format="Csv", raw response written verbatim to
data/<nature>/2025/2025QM/<symbol>_ProfitLoss.csv, then parsed and upserted into
pnl_financials via the same extract_detailed_metrics()/upsert_detailed_metric()
pipeline fetch_historical_financial_stock_details.py uses. Already-present
(symbol, nature) combos are skipped so this is safe to re-run.

Usage:
    python fetch_fy2025_q4_pnl.py --plan-only
    python fetch_fy2025_q4_pnl.py --limit 5
    python fetch_fy2025_q4_pnl.py --symbols RELIANCE,TCS
    python fetch_fy2025_q4_pnl.py
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import os

from dotenv import load_dotenv

from db.models.pnl_financials import PnlFinancial
from db.models.symbol import Symbol
from db.session import SessionLocal
from fetch_historical_financial_stock_details import (
    extract_detailed_metrics,
    load_metric_mappings,
    resolve_sector,
    upsert_detailed_metric,
)
from fetch_historical_financials import DEFAULT_EXCHANGE
from financial_metrics import fy_year_and_quarter, resolve_period_date
from gdfl import GDFLAPIError, GDFLClient
from generate_financials_period_report import available_pnl_quarter_keys, fy_quarter
from logging_setup import configure_logging

load_dotenv()

logger = logging.getLogger(__name__)

DATA_ROOT = os.path.dirname(os.path.abspath(__file__))
YEAR = 2025
QUARTER = 4
PERIOD_CODE = "QM"
NATURES = ("Consolidated", "Standalone")


def load_targets(db, symbols_filter: set[str] | None = None) -> dict[int, dict]:
    """{symbol_id: {"symbol": str, "natures": [nature, ...]}} for every ACCEPTED
    symbol (listed by FY2025-Q4) missing at least one of Consolidated/Standalone."""
    pnl_keys = available_pnl_quarter_keys(db)

    query = db.query(Symbol).filter(Symbol.final_status == "ACCEPTED").order_by(Symbol.symbol.asc())
    if symbols_filter:
        query = query.filter(Symbol.symbol.in_(symbols_filter))

    out: dict[int, dict] = {}
    for symbol in query.all():
        if symbol.listed_date and fy_quarter(symbol.listed_date.date()) > (YEAR, QUARTER):
            continue
        natures = [
            nature for nature in NATURES
            if (symbol.id, YEAR) not in pnl_keys[nature.lower()][QUARTER]
        ]
        if natures:
            out[symbol.id] = {"symbol": symbol.symbol, "natures": natures}
    return out


def _write_raw_csv(symbol: str, nature: str, raw_text: str) -> None:
    folder = os.path.join(DATA_ROOT, "data", nature.lower(), str(YEAR), f"{YEAR}{PERIOD_CODE}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{symbol}_ProfitLoss.csv")
    with open(path, "w", newline="") as f:
        f.write(raw_text)


def process_combo(db, symbol_id: int, symbol: str, nature: str, client: GDFLClient) -> tuple[int, str | None]:
    """Fetches one (symbol, nature) FY2025-Q4 PNL combo. Returns (metrics_written, skip_reason)."""
    try:
        raw_text = client.get_financial_results(
            exchange=DEFAULT_EXCHANGE,
            instrument_identifier=symbol,
            year=YEAR,
            nature_of_report=nature,
            type="ProfitLoss",
            period=PERIOD_CODE,
            format="Csv",
        )
    except GDFLAPIError as exc:
        return 0, f"GDFLAPIError: {exc}"

    if not isinstance(raw_text, str) or not raw_text.strip():
        return 0, "empty response"

    items = list(csv.DictReader(io.StringIO(raw_text)))
    if not items:
        return 0, "empty Value"

    is_consolidated = nature == "Consolidated"
    consolidated_items = items if is_consolidated else None
    standalone_items = None if is_consolidated else items

    sector = resolve_sector(consolidated_items, standalone_items, symbol)
    if sector is None:
        return 0, "sector unresolved"

    mappings = load_metric_mappings()
    sector_mapping = mappings["ProfitLoss"].get(sector)
    if not sector_mapping:
        return 0, f"no ProfitLoss mapping for sector={sector}"

    metrics, _sources = extract_detailed_metrics(consolidated_items, standalone_items, sector_mapping)
    if not metrics:
        return 0, "no mappable metrics in filing"

    date = resolve_period_date(consolidated_items, standalone_items)
    if date is None:
        return 0, "no period-end date in filing"

    _write_raw_csv(symbol, nature, raw_text)

    fy_year, quarter = fy_year_and_quarter(date)
    for metric_name, value in metrics.items():
        upsert_detailed_metric(
            db, PnlFinancial,
            symbol_id=symbol_id, statement_type=nature.lower(), date=date,
            frequency="quarterly", period=quarter, metric_name=metric_name,
            metric_value=value, year=fy_year,
        )

    return len(metrics), None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", help="Comma-separated symbol list to restrict to (for testing).")
    parser.add_argument("--limit", type=int, help="Only process the first N symbols (for testing).")
    parser.add_argument("--plan-only", action="store_true", help="Print the call plan and exit, no network calls.")
    args = parser.parse_args()

    configure_logging("fetch_fy2025_q4_pnl")
    load_metric_mappings()

    symbols_filter = {s.strip() for s in args.symbols.split(",") if s.strip()} if args.symbols else None

    db = SessionLocal()
    try:
        targets = load_targets(db, symbols_filter)
        total_combos = sum(len(e["natures"]) for e in targets.values())
        print(f"Symbols with a FY{YEAR}-Q{QUARTER} PNL gap: {len(targets)}")
        print(f"Total (symbol, nature) combos to fetch: {total_combos}")

        items = list(targets.items())
        if args.limit:
            items = items[: args.limit]
        targets = dict(items)
        if args.limit:
            total_combos = sum(len(e["natures"]) for e in targets.values())
            print(f"Limited to first {args.limit} symbol(s): {total_combos} combos")

        if args.plan_only:
            return

        client = GDFLClient()
        summary = {"combos": 0, "metrics_written": 0, "skipped": 0}
        skip_reasons: dict[str, int] = {}

        total = len(targets)
        for idx, (symbol_id, entry) in enumerate(targets.items(), start=1):
            symbol = entry["symbol"]
            logger.info("[%s/%s] %s: %s combo(s)", idx, total, symbol, len(entry["natures"]))
            for nature in entry["natures"]:
                written, skip_reason = process_combo(db, symbol_id, symbol, nature, client)
                summary["combos"] += 1
                summary["metrics_written"] += written
                if skip_reason:
                    summary["skipped"] += 1
                    skip_reasons[skip_reason] = skip_reasons.get(skip_reason, 0) + 1
            db.commit()

        print(f"\nDone. Combos processed: {summary['combos']}, metric rows written: {summary['metrics_written']}, skipped: {summary['skipped']}")
        if skip_reasons:
            print("Skip reasons:")
            for reason, count in sorted(skip_reasons.items(), key=lambda kv: -kv[1]):
                print(f"  {count:6d}  {reason}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
