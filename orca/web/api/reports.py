"""Reports over the closed trade book."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from orca.db import db_session
from orca.schemas.api import PnlReportOut
from orca.services.reports import pnl_report

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("/pnl", response_model=PnlReportOut)
def pnl(
    start: date | None = Query(None, description="first IST exit date (default: no bound)"),
    end: date | None = Query(None, description="last IST exit date, inclusive"),
    account: str | None = Query(None, description="paper | kite (default: all)"),
    underlying: str | None = Query(None, description="NIFTY | SENSEX ... (default: all)"),
    session: Session = Depends(db_session),
) -> dict:
    """Trades closed in the period: totals, day by day, breakdowns and rows."""
    if start and end and end < start:
        raise HTTPException(400, "end is before start")
    return pnl_report(session, start, end, account, underlying)
