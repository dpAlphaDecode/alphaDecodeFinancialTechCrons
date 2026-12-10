"""
Maps each `scheduled_jobs.job_key` to the function scheduler/runner.py should
call. Each function takes the job's own DB session and returns
(status, summary_dict), where status is "success" / "failed" / "no_data_due".
Exceptions are left to propagate -- the runner catches them per-job.
"""
from __future__ import annotations

import datetime as _dt
import os

from sqlalchemy.orm import Session

import fetch_bhavcopy_symbols
import fetch_index_valuations
import fetch_latest_price_snapshots
import fetch_results_calendar
import fetch_todays_financials_and_stock_details as ftfasd
from fetch_historical_financials import DEFAULT_EXCHANGE
from fetch_historical_financials_and_stock_details import backfill_symbol
from fetch_results_calendar import IST
from gdfl import GDFLClient


def _today_ist() -> _dt.date:
    return _dt.datetime.now(IST).date()


def run_update_symbols(db: Session) -> tuple[str, dict]:
    """
    Upserts `symbols`, then -- for any brand-new symbol this run just
    inserted (stats["new_symbols"], set by fetch_bhavcopy_symbols.upsert_symbols())
    -- immediately backfills its historical financials/pnl/balance_sheet/
    cashflow (FY2021-22 through the currently active FY quarter, same range
    every other historical fetch uses) inline, in this same job/db session.
    """
    stats = fetch_bhavcopy_symbols.run(db=db)

    new_symbols = stats.get("new_symbols") or []
    if new_symbols:
        client = GDFLClient()
        rejected_symbols: dict[str, list[str]] = {}
        backfilled, financials_written, detailed_written = 0, 0, 0
        for symbol_id, symbol in new_symbols:
            written_financials, written_detailed, skipped = backfill_symbol(
                db, symbol_id, symbol, DEFAULT_EXCHANGE, client, rejected_symbols
            )
            if not skipped:
                backfilled += 1
                financials_written += written_financials
                detailed_written += written_detailed
        stats["new_symbols_backfilled"] = backfilled
        stats["backfill_financials_written"] = financials_written
        stats["backfill_detailed_written"] = detailed_written
        if rejected_symbols:
            stats["backfill_rejected"] = rejected_symbols

    return "success", stats


def run_update_financial_calendar(db: Session) -> tuple[str, dict]:
    stats = fetch_results_calendar.run(db=db)
    return "success", stats


def run_update_ohlcv(db: Session) -> tuple[str, dict]:
    """
    Incremental: fetches only each symbol's gap since its latest stored
    `price_snapshots` row (through today, IST -- including today's own EOD
    bar once GDFL has published it), instead of re-fetching a fixed trailing
    window for every symbol on every run -- see
    fetch_latest_price_snapshots.py's module docstring.
    """
    api_key = os.environ["GDFL_ACCESS_KEY"]
    stats = fetch_latest_price_snapshots.run_incremental_update(
        status="ACCEPTED",
        exchange=fetch_latest_price_snapshots.DEFAULT_EXCHANGE,
        limit=None,
        sleep=0.0,
        api_key=api_key,
        db=db,
    )
    status = "failed" if stats.get("error") else "success"
    return status, stats


def run_update_index_valuations(db: Session) -> tuple[str, dict]:
    """Fetches yesterday's P/E, P/B, Div Yield into `index_valuations` for
    both BSE and NSE indices (see fetch_index_valuations.py). A missing
    day (holiday) on one exchange doesn't block the other.
    """
    yesterday = _today_ist() - _dt.timedelta(days=1)
    stats = {}
    for exchange in ("BSE", "NSE"):
        stats[exchange] = fetch_index_valuations.run(db, exchange, yesterday, yesterday)
    return "success", stats


def run_fetch_financials_same_day(db: Session) -> tuple[str, dict]:
    summary = ftfasd.run(db, run_date=_today_ist())
    status = "success" if summary["symbols_processed"] else "no_data_due"
    return status, summary


def run_fetch_financials_retry(db: Session) -> tuple[str, dict]:
    yesterday = _today_ist() - _dt.timedelta(days=1)
    summary = ftfasd.run(db, run_date=yesterday, only_unfetched=True)
    status = "success" if summary["symbols_processed"] else "no_data_due"
    return status, summary


JOB_FUNCTIONS = {
    "update_symbols": run_update_symbols,
    "update_financial_calendar": run_update_financial_calendar,
    "update_ohlcv": run_update_ohlcv,
    "update_index_valuations": run_update_index_valuations,
    "fetch_financials_same_day": run_fetch_financials_same_day,
    "fetch_financials_retry": run_fetch_financials_retry,
}
