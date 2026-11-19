"""
One-off backfill: fetches/stores ProfitLoss/BalanceSheet/CashFlow
(QJ/QS/QD/QM/M12 periods only) for every `financial_calendar` row landing
on specific past result_date(s) that the daily
fetch_todays_financials_and_stock_details job never picked up (fetch_status
still NULL/"failed").

Reuses that job's own fetch/store logic unchanged
(store_financials_for_symbol / store_detailed_financials_for_symbol /
_mark_calendar_fetched) -- the one difference: every financials/
pnl_financials/balance_sheet_financials/cashflow_financials row this run
touches has its created_at/updated_at explicitly stamped to that calendar
row's own result_date at 23:30:05.340000 (11:30:05.34pm), overriding the
usual now()-at-write default, so the stored timestamp reflects when the
result actually landed rather than when this backfill ran.

--push-server additionally inserts the exact same (symbol-remapped) rows
into SERVER_DATABASE_URL afterwards, carrying over the same stamped
timestamps -- reusing migrate_local_to_server.py's migrate_symbols() for
the id remap and its never-overwrite skip rule.

Usage:
    python fetch_missing_calendar_financials.py --dates 2026-10-12,2026-10-13
    python fetch_missing_calendar_financials.py --dates 2026-10-12,2026-10-13 --push-server
"""
from __future__ import annotations

import argparse
import datetime as _dt
import logging
import time

from dotenv import load_dotenv
from sqlalchemy import event

from db.models.balance_sheet_financials import BalanceSheetFinancial
from db.models.cashflow_financials import CashflowFinancial
from db.models.financials import Financial
from db.models.pnl_financials import PnlFinancial
from db.session import SessionLocal
from fetch_historical_financials import DEFAULT_EXCHANGE, store_financials_for_symbol
from fetch_historical_financial_stock_details import load_metric_mappings, store_detailed_financials_for_symbol
from fetch_todays_financials import fetch_due_calendar_targets, fetch_due_financials
from fetch_todays_financials_and_stock_details import _mark_calendar_fetched
from gdfl import GDFLClient
from logging_setup import configure_logging
from migrate_local_to_server import make_server_session, migrate_symbols

load_dotenv()

logger = logging.getLogger(__name__)

RESULT_TIME = _dt.time(23, 30, 5, 340000)  # 11:30:05.34pm
TOUCHED_MODELS = (Financial, PnlFinancial, BalanceSheetFinancial, CashflowFinancial)

# Matches migrate_local_to_server.py's matching keys for these same 4 tables.
KEY_FIELDS = {
    Financial: ("metric_name", "date", "frequency", "period"),
    PnlFinancial: ("statement_type", "frequency", "date", "metric_name"),
    BalanceSheetFinancial: ("statement_type", "frequency", "date", "metric_name"),
    CashflowFinancial: ("statement_type", "frequency", "date", "metric_name"),
}


def _snapshot(row) -> dict:
    return {
        "model": type(row),
        "symbol_id": row.symbol_id,
        "metric_name": row.metric_name,
        "metric_value": row.metric_value,
        "date": row.date,
        "frequency": row.frequency,
        "period": row.period,
        "year": row.year,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "statement_type": getattr(row, "statement_type", None),
        "report_type": getattr(row, "report_type", None),
    }


def backfill_date(
    db,
    run_date: _dt.date,
    exchange: str,
    client: GDFLClient,
    symbols_filter: set[str] | None,
    sleep: float,
) -> list[dict]:
    targets, _ = fetch_due_calendar_targets(db, run_date, symbols_filter, only_unfetched=True)
    logger.info("%s: %s symbol(s) due with unfetched calendar rows.", run_date, len(targets))
    if not targets:
        return []

    ts = _dt.datetime.combine(run_date, RESULT_TIME)
    snapshots: list[dict] = []
    rejected_symbols: dict[str, list[str]] = {}
    total = len(targets)

    # store_financials()/upsert_detailed_metric() each call db.flush() per
    # metric (session is autoflush=False), which moves new/modified
    # TOUCHED_MODELS rows out of session.new/session.dirty immediately --
    # checking those collections after the fact (post-flush) always finds
    # them empty. Capture rows via before_flush instead, while they're still
    # pending, so the result_date stamping and --push-server snapshots
    # actually see what was written.
    pending: list = []

    def _capture(session, flush_context, instances):
        for obj in list(session.new) + list(session.dirty):
            if isinstance(obj, TOUCHED_MODELS) and obj not in pending:
                pending.append(obj)

    event.listen(db, "before_flush", _capture)
    try:
        for idx, (symbol_id, entry) in enumerate(targets.items(), start=1):
            symbol = entry["symbol"]
            combos = entry["combos"]
            logger.info("[%s/%s] %s: fetching %s combo(s)...", idx, total, symbol, len(combos))

            data = fetch_due_financials(symbol, exchange, combos, client)
            store_financials_for_symbol(db, symbol_id, symbol, data, rejected_symbols)
            store_detailed_financials_for_symbol(db, symbol_id, symbol, data, rejected_symbols)
            _mark_calendar_fetched(db, symbol_id, run_date, data)
            db.flush()

            for row in pending:
                row.created_at = ts
                row.updated_at = ts
                snapshots.append(_snapshot(row))

            db.commit()
            logger.info("%s: stamped %s row(s) created_at/updated_at=%s", symbol, len(pending), ts)
            pending.clear()

            if sleep and idx < total:
                time.sleep(sleep)
    finally:
        event.remove(db, "before_flush", _capture)

    if rejected_symbols:
        for symbol, reasons in rejected_symbols.items():
            for reason in reasons:
                logger.warning("%s: %s", symbol, reason)
    return snapshots


def push_to_server(local_db, snapshots: list[dict]) -> None:
    if not snapshots:
        logger.info("nothing to push to server.")
        return

    server_db = make_server_session()
    try:
        symbol_id_map, _ = migrate_symbols(local_db, server_db, dry_run=False)

        by_model: dict[type, list[dict]] = {}
        for snap in snapshots:
            by_model.setdefault(snap["model"], []).append(snap)

        for model, rows in by_model.items():
            key_fields = KEY_FIELDS[model]
            server_symbol_ids = {symbol_id_map[r["symbol_id"]] for r in rows}
            existing = {
                tuple(row_tuple)
                for row_tuple in server_db.query(
                    model.symbol_id, *[getattr(model, f) for f in key_fields]
                ).filter(model.symbol_id.in_(server_symbol_ids)).all()
            }
            inserted = 0
            for snap in rows:
                server_symbol_id = symbol_id_map[snap["symbol_id"]]
                key = (server_symbol_id,) + tuple(snap[f] for f in key_fields)
                if key in existing:
                    continue
                existing.add(key)
                new_row = model(symbol_id=server_symbol_id, **{f: snap[f] for f in key_fields})
                new_row.metric_value = snap["metric_value"]
                new_row.year = snap["year"]
                new_row.period = snap["period"]
                if hasattr(new_row, "report_type") and snap["report_type"] is not None:
                    new_row.report_type = snap["report_type"]
                new_row.created_at = snap["created_at"]
                new_row.updated_at = snap["updated_at"]
                server_db.add(new_row)
                inserted += 1
            server_db.commit()
            logger.info("server %s: inserted %s new row(s)", model.__tablename__, inserted)
    finally:
        server_db.close()


def main():
    parser = argparse.ArgumentParser(
        description="Backfill financials/pnl_financials/balance_sheet_financials/cashflow_financials "
        "for financial_calendar rows on specific past dates that were never fetched, stamping "
        "created_at/updated_at to that result_date at 23:30:05.34pm."
    )
    parser.add_argument("--dates", required=True, help="Comma-separated result_date(s) (YYYY-MM-DD).")
    parser.add_argument("--exchange", default=DEFAULT_EXCHANGE)
    parser.add_argument("--symbols", help="Comma-separated symbol list to restrict to (for testing).")
    parser.add_argument("--sleep", type=float, default=0.0, help="Seconds to sleep between symbols (rate limiting).")
    parser.add_argument(
        "--push-server", action="store_true",
        help="Also insert the newly fetched rows into SERVER_DATABASE_URL (same stamped timestamps).",
    )
    args = parser.parse_args()

    configure_logging("fetch_missing_calendar_financials")
    load_metric_mappings()  # fail fast if Detailed_page_keys.xlsx is missing/malformed

    dates = [_dt.datetime.strptime(d.strip(), "%Y-%m-%d").date() for d in args.dates.split(",") if d.strip()]
    symbols_filter = {s.strip() for s in args.symbols.split(",") if s.strip()} if args.symbols else None

    db = SessionLocal()
    try:
        client = GDFLClient()
        all_snapshots: list[dict] = []
        for run_date in dates:
            all_snapshots.extend(
                backfill_date(db, run_date, args.exchange, client, symbols_filter, args.sleep)
            )

        logger.info("local backfill done: %s row(s) stamped across %s date(s).", len(all_snapshots), len(dates))

        if args.push_server:
            push_to_server(db, all_snapshots)
    finally:
        db.close()


if __name__ == "__main__":
    main()
