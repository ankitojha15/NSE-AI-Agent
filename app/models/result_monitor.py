from sqlalchemy import Column, DateTime, Integer

from app.database.models import Base


class ResultMonitor(Base):
    """One persistent activation time per installation, in NSE local time."""

    __tablename__ = "result_monitor"
    id = Column(Integer, primary_key=True, autoincrement=False)
    activated_ist = Column(DateTime, nullable=False)
