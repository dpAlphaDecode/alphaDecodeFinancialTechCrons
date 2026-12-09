"""
fetch_latest_price_snapshots_parallel.py
------------------------------------------
Parallelized version of fetch_latest_price_snapshots.py's incremental
OHLCV update: same per-symbol gap-fill logic and GetHistory endpoint
(fetch_history_range), but fetches symbols concurrently via a thread
pool instead of one at a time -- this is I/O-bound (waiting on the
vendor API), so threads work fine despite the GIL.

DB reads/writes stay on the main thread (SQLAlchemy Session isn't
thread-safe) immediately after each symbol's fetch future completes --
only the network call itself runs in the pool.

Usage:
    python fetch_latest_price_snapshots_parallel.py --workers 40
"""
from __future__ import annotations

import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

from dotenv import load_dotenv

from db.models.price_snapshots import PriceSnapshot
from db.models.symbol import Symbol
from db.session import SessionLocal
from fetch_price_snapshots import insert_price_snapshots
from fetch_latest_price_snapshots import (
    fetch_history_range,
    latest_dates_by_symbol,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_EXCHANGE,
)
from fetch_results_calendar import IST

load_dotenv()


def run_parallel_update(status: str, exchange: str, api_key: str, max_workers: int, limit: int | None = None) -> dict:
    db = SessionLocal()
    summary = {
        "symbols_found": 0,
        "symbols_up_to_date": 0,
        "symbols_processed": 0,
        "symbols_skipped_no_data": 0,
        "rows_inserted": 0,
        "rate_limited": 0,
    }
    try:
        query = db.query(Symbol)
        if status:
            query = query.filter(Symbol.final_status == status)
        query = query.order_by(Symbol.id.asc())
        if limit:
            query = query.limit(limit)
        symbols = query.all()
        summary["symbols_found"] = len(symbols)

        latest_by_symbol = latest_dates_by_symbol(db, PriceSnapshot)
        yesterday = (datetime.now(IST) - timedelta(days=1)).date()

        # Extract plain values up front -- worker threads must never touch
        # the ORM Symbol objects or the Session itself. SQLAlchemy sessions
        # expire all loaded objects after each commit() by default, so a
        # worker thread merely reading sym.symbol/sym.exchange after the
        # main thread has committed would trigger a lazy-reload query on
        # this same Session from a different thread -> "concurrent
        # operations are not permitted".
        to_fetch = []
        for sym in symbols:
            latest = latest_by_symbol.get(sym.id)
            from_date = latest + timedelta(days=1) if latest is not None else yesterday - timedelta(days=DEFAULT_LOOKBACK_DAYS)
            if from_date > yesterday:
                summary["symbols_up_to_date"] += 1
                continue
            to_fetch.append((sym.id, sym.symbol, from_date, sym.exchange or exchange))

        print(f"Fetching {len(to_fetch)} of {len(symbols)} symbols through {yesterday} with {max_workers} workers...")

        def fetch_one(symbol_id, symbol_code, from_date, sym_exchange):
            data = fetch_history_range(symbol_code, sym_exchange, from_date, yesterday, api_key)
            return symbol_id, data

        done = 0
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = [
                ex.submit(fetch_one, symbol_id, symbol_code, from_date, sym_exchange)
                for symbol_id, symbol_code, from_date, sym_exchange in to_fetch
            ]
            for fut in as_completed(futures):
                symbol_id, data = fut.result()
                done += 1
                if not data:
                    summary["symbols_skipped_no_data"] += 1
                else:
                    added = insert_price_snapshots(symbol_id, data, db)
                    db.commit()
                    summary["symbols_processed"] += 1
                    summary["rows_inserted"] += added
                if done % 250 == 0 or done == len(to_fetch):
                    elapsed = time.time() - t0
                    print(f"[{done}/{len(to_fetch)}] elapsed={elapsed:.1f}s rows_inserted={summary['rows_inserted']} skipped={summary['symbols_skipped_no_data']}")
    finally:
        db.close()
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", default="ACCEPTED")
    parser.add_argument("--exchange", default=DEFAULT_EXCHANGE)
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    api_key = os.environ["GDFL_ACCESS_KEY"]
    result = run_parallel_update(
        status=args.status or None,
        exchange=args.exchange,
        api_key=api_key,
        max_workers=args.workers,
        limit=args.limit,
    )
    print("RESULT_JSON:", result)
