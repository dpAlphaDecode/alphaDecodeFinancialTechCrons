from sqlalchemy import Column, Integer, Date, Numeric, DateTime, String, UniqueConstraint, func
from db.base import Base


class IndexValuation(Base):
    """Daily P/E, P/B and Dividend Yield for an exchange index (BSE or NSE),
    from each exchange's own EOD CSV (allindices / Daily_Snapshot)."""

    __tablename__ = "index_valuations"
    __table_args__ = (
        UniqueConstraint("exchange", "index_code", "date", name="uq_index_valuations_exchange_index_code_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    exchange = Column(String(8), nullable=False, index=True)  # "BSE" | "NSE"
    index_code = Column(String(64), nullable=False, index=True)
    index_name = Column(String(128), nullable=False)
    date = Column(Date, nullable=False, index=True)

    close_price = Column(Numeric, nullable=True)
    pe = Column(Numeric, nullable=True)
    pb = Column(Numeric, nullable=True)
    div_yield = Column(Numeric, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
