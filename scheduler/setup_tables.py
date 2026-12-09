"""
One-time (idempotent, safe to re-run) setup for the scheduler:
  - creates `scheduled_jobs` and `job_run_log` if they don't already exist
  - adds `fetched_at`/`fetch_status` to `financial_calendar` if missing
  - seeds/updates the five default job rows (upserted by job_key)

There's no migration tool in this repo (tables are created directly against
the shared Postgres DB), so this plays that role for the scheduler's own
tables.

Usage:
    python -m scheduler.setup_tables
"""
from __future__ import annotations

import datetime as _dt
import logging

from dotenv import load_dotenv
from sqlalchemy import text

from db.base import Base
from db.models.job_run_log import JobRunLog
from db.models.scheduled_job import ScheduledJob
from db.session import SessionLocal, engine
from logging_setup import configure_logging

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_JOBS = [
    dict(
        job_key="update_symbols",
        description="Upsert `symbols` from GDFL GetInstruments.",
        run_time=_dt.time(16, 15),
        depends_on_job_key=None,
        notify_on_success=False,
    ),
    dict(
        job_key="update_financial_calendar",
        description="Upsert `financial_calendar` from GDFL GetResultsCalendar.",
        run_time=_dt.time(16, 20),
        depends_on_job_key="update_symbols",
        notify_on_success=False,
    ),
    dict(
        job_key="update_ohlcv",
        description="Fetch daily EOD OHLCV into `price_snapshots`.",
        run_time=_dt.time(17, 0),
        depends_on_job_key="update_financial_calendar",
        notify_on_success=False,
    ),
    dict(
        job_key="update_index_valuations",
        description="Fetch daily P/E, P/B, Div Yield for BSE+NSE indices into `index_valuations`.",
        run_time=_dt.time(17, 45),
        depends_on_job_key=None,
        notify_on_success=False,
    ),
    dict(
        job_key="fetch_financials_same_day",
        description="Fetch financial statements due today per `financial_calendar`.",
        run_time=_dt.time(22, 0),
        depends_on_job_key=None,
        notify_on_success=False,
    ),
    dict(
        job_key="fetch_financials_retry",
        description="Retry yesterday's financial_calendar combos not yet fetched.",
        run_time=_dt.time(8, 30),
        depends_on_job_key=None,
        notify_on_success=False,
    ),
    # update_ratings_and_history is NOT seeded here: it runs on
    # alphadecode_backend's own instance/crontab (a separate Lightsail
    # instance with no shared filesystem with this project) via
    # app/rating/nightly_job.py, which seeds and updates its own row in
    # this same `scheduled_jobs` table (shared Postgres DB) and sends the
    # one daily summary email itself. notify_on_success=False above on
    # every job in this list is what keeps this instance quiet so that
    # email is the only one that goes out.
]


def create_tables() -> None:
    Base.metadata.create_all(bind=engine, tables=[ScheduledJob.__table__, JobRunLog.__table__])


def add_financial_calendar_columns() -> None:
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE financial_calendar ADD COLUMN IF NOT EXISTS fetched_at TIMESTAMPTZ"))
        conn.execute(text("ALTER TABLE financial_calendar ADD COLUMN IF NOT EXISTS fetch_status VARCHAR"))
        conn.execute(text(
            "ALTER TABLE financial_calendar ADD COLUMN IF NOT EXISTS is_data_complete "
            "BOOLEAN NOT NULL DEFAULT FALSE"
        ))


def seed_jobs() -> None:
    db = SessionLocal()
    try:
        for defaults in DEFAULT_JOBS:
            row = db.query(ScheduledJob).filter_by(job_key=defaults["job_key"]).first()
            if row is None:
                db.add(ScheduledJob(**defaults))
                logger.info("inserted %s", defaults["job_key"])
            else:
                row.run_time = defaults["run_time"]
                row.depends_on_job_key = defaults["depends_on_job_key"]
                row.description = defaults["description"]
                row.notify_on_success = defaults["notify_on_success"]
                logger.info("updated %s", defaults["job_key"])
        db.commit()
    finally:
        db.close()


def main():
    configure_logging("setup_tables")
    logger.info("Creating scheduled_jobs / job_run_log tables (if not already present)...")
    create_tables()
    logger.info("Adding fetched_at/fetch_status columns to financial_calendar (if not already present)...")
    add_financial_calendar_columns()
    logger.info("Seeding/updating default job rows...")
    seed_jobs()
    logger.info("Done.")


if __name__ == "__main__":
    main()
