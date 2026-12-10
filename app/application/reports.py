"""Economic-period reports with separately visible recognition and date precision."""

from datetime import timedelta

from sqlalchemy import and_, or_, select

from app.application.errors import AppError
from app.infra.db.models import FinancialEntry, Order, ProviderAccount, User


async def report_rows(session, actor, *, start=None, end=None):
    current = await session.get(User, actor.id, populate_existing=True)
    if not current or not current.active or current.role != "ADMIN":
        raise AppError("Выгрузки доступны только администратору.")
    if (
        (start and start.tzinfo is None)
        or (end and end.tzinfo is None)
        or (start and end and start >= end)
    ):
        raise AppError("Укажите корректный период с часовым поясом.")
    query = (
        select(FinancialEntry, Order, User, ProviderAccount)
        .outerjoin(Order, FinancialEntry.order_id == Order.id)
        .outerjoin(User, FinancialEntry.user_id == User.id)
        .outerjoin(ProviderAccount, Order.account_id == ProviderAccount.id)
        .order_by(FinancialEntry.economic_month, FinancialEntry.created_at, FinancialEntry.id)
    )
    exact = [FinancialEntry.economic_at.is_not(None)]
    monthly = [FinancialEntry.economic_at.is_(None), FinancialEntry.economic_month.is_not(None)]
    pending = [FinancialEntry.economic_month.is_(None)]
    if start:
        exact.append(FinancialEntry.economic_at >= start)
        monthly.append(FinancialEntry.economic_month >= start.strftime("%Y-%m"))
        pending.append(FinancialEntry.created_at >= start)
    if end:
        exact.append(FinancialEntry.economic_at < end)
        monthly.append(
            FinancialEntry.economic_month <= (end - timedelta(microseconds=1)).strftime("%Y-%m")
        )
        pending.append(FinancialEntry.created_at < end)
    if start or end:
        query = query.where(or_(and_(*exact), and_(*monthly), and_(*pending)))
    result = []
    for entry, order, user, account in (await session.execute(query)).all():
        result.append(
            {
                "date": entry.economic_at.isoformat()
                if entry.economic_at
                else entry.economic_month or "",
                "recognized_at": entry.created_at.isoformat(),
                "date_precision": "timestamp"
                if entry.economic_at
                else "month"
                if entry.economic_month
                else "unallocated",
                "employee_id": user.id if user else "",
                "panel_id": account.id if account else "",
                "service_id": order.service_id if order else "",
                "kind": entry.kind,
                "employee": user.display_name if user else "",
                "panel": account.display_name if account else "",
                "service": order.snapshot.get("name", "") if order else "",
                "order": order.public_number if order else "",
                "currency": entry.currency,
                "amount": str(entry.amount),
                "economic_month": entry.economic_month or "",
                "allocation_state": entry.allocation_state,
                "origin": order.origin if order else "ADJUSTMENT",
            }
        )
    return result
