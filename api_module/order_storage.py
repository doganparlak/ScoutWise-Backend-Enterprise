"""Resolve the order table during the staged Enterprise rename."""
from sqlalchemy import text
from sqlalchemy.orm import Session


def order_table(db: Session) -> str:
    # Only fixed identifiers enter SQL. The legacy name remains a view after cutover.
    if db.scalar(text("SELECT to_regclass('public.enterprise_orders') IS NOT NULL")):
        return "public.enterprise_orders"
    return "public.enterprise_iyzico_sandbox_orders"
