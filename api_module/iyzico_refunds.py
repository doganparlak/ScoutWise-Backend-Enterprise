"""Inspect a sandbox order or reconcile a refund already issued in iyzico."""

import argparse
from decimal import Decimal, InvalidOperation
import json
import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from api_module.order_storage import order_table
from api_module.database import SessionLocal
from api_module.iyzico_sandbox import iyzico_call, iyzico_money, require_ready, sandbox_grants_enabled

REPORTING_DETAILS = "/v2/reporting/payment/details"


def refund_order(db: Session, order_id: UUID) -> dict:
    order = db.execute(text(f"""
        SELECT checkout.*, account.email AS account_email, grant_row.id AS grant_id,
               CASE WHEN checkout.test_grant_id IS NOT NULL THEN checkout.quantity ELSE COALESCE(purchase.quantity + purchase.bonus_quantity, 0) END AS granted,
               COALESCE(grant_row.quantity, 0) AS usable_quantity,
               usage.used, usage.in_progress
        FROM {order_table(db)} AS checkout
        JOIN public.enterprise_users account ON account.id = checkout.user_id
        LEFT JOIN public.enterprise_usage_purchases AS purchase
          ON purchase.order_id = checkout.id
         AND purchase.user_id = checkout.user_id
        LEFT JOIN public.enterprise_usage_grants AS grant_row
          ON grant_row.id = COALESCE(checkout.test_grant_id, purchase.grant_id) AND grant_row.user_id = checkout.user_id
        LEFT JOIN LATERAL (
            SELECT COUNT(*) FILTER (WHERE event.reserved_until IS NULL) AS used,
                   COUNT(*) FILTER (WHERE event.reserved_until > now()) AS in_progress
            FROM public.enterprise_usage_events AS event
            WHERE event.grant_id = grant_row.id AND event.user_id = grant_row.user_id
        ) AS usage ON TRUE
        WHERE checkout.id = :id
    """), {"id": order_id}).mappings().one_or_none()
    if order is None:
        raise HTTPException(404, "Checkout order not found.")
    return dict(order)


def order_usage(order: dict) -> dict:
    refunded = order["refunded_at"] is not None
    return {
        "order_id": str(order["id"]), "iyzico_payment_id": order["payment_id"],
        "state": order["state"], "currency": order["currency"], "amount_minor": order["amount_minor"],
        "granted": order["granted"], "used": order["used"], "in_progress": order["in_progress"],
        "remaining": 0 if refunded else order["usable_quantity"] - order["used"] - order["in_progress"],
        "refunded": refunded, "refunded_amount_minor": order["refunded_amount_minor"],
        "revoked": order["revoked_uses"],
    }


def verified_refund(report: dict, order: dict) -> tuple[int, bool]:
    payments = report.get("payments")
    if report.get("status") != "success" or not isinstance(payments, list):
        raise HTTPException(502, "iyzico refund details could not be retrieved.")
    matching = [payment for payment in payments if isinstance(payment, dict)
                and str(payment.get("paymentId")) == order["payment_id"]]
    if len(matching) != 1:
        raise HTTPException(502, "The iyzico report could not be matched to the order.")
    payment = matching[0]
    try:
        matches_order = (
            payment.get("paymentConversationId") == str(order["id"])
            and payment.get("currency") == order["currency"]
            and Decimal(iyzico_money(payment.get("paidPrice"))) == Decimal(order["amount_minor"]) / 100
        )
    except InvalidOperation:
        matches_order = False
    if not matches_order:
        raise HTTPException(502, "The iyzico report could not be matched to the order.")
    status = payment.get("paymentRefundStatus")
    if status not in ("TOTALLY_REFUNDED", "PARTIALLY_REFUNDED"):
        raise HTTPException(409, "iyzico has not confirmed a refund.")
    full = status == "TOTALLY_REFUNDED"
    entries = list(payment.get("cancels") or [])
    for item in payment.get("itemTransactions") or []:
        entries.extend(item.get("refunds") or [])

    total = Decimal(0)
    for entry in entries:
        if entry.get("refundStatus") != 1:
            continue
        if entry.get("currencyCode") != order["currency"]:
            raise HTTPException(502, "The iyzico refund currency did not match the order.")
        try:
            amount = Decimal(iyzico_money(entry.get("refundPrice"))) * 100
            if amount <= 0 or amount != amount.to_integral_value():
                raise InvalidOperation()
        except InvalidOperation as exc:
            raise HTTPException(502, "The iyzico refund amount could not be verified.") from exc
        total += amount
    if not 0 < total <= order["amount_minor"] or full != (total == order["amount_minor"]):
        raise HTTPException(502, "The iyzico refund amount did not match the reported refund status.")
    return int(total), full


def reconcile_refund(
    db: Session, order_id: UUID, *, partial_revoked_uses: int | None = None,
    expected_refunded_amount_minor: int | None = None,
) -> dict:
    if not sandbox_grants_enabled(db):
        raise HTTPException(503, "Refund reconciliation requires the isolated sandbox database.")
    order = refund_order(db, order_id)
    if order["payment_provider"] != "iyzico-sandbox":
        raise HTTPException(409, "This order does not support sandbox refunds.")
    if order["refunded_at"] is not None and order["refunded_amount_minor"] is not None:
        if partial_revoked_uses is not None:
            raise HTTPException(409, "The order is already fully refunded.")
        return order_usage(order)
    if order["state"] != "success" or not order["payment_id"]:
        raise HTTPException(409, "The order has no verified payment.")
    settings = require_ready(db)
    db.rollback()
    report = iyzico_call(settings, REPORTING_DETAILS, {"paymentId": order["payment_id"]}, get=True)
    amount_minor, full = verified_refund(report, order)
    if partial_revoked_uses is not None and (full or expected_refunded_amount_minor != amount_minor):
        raise HTTPException(409, "The supplied amount did not match an iyzico partial refund.")

    # Follow checkout fulfillment's lock order and serialize with usage reservations.
    db.execute(text(f"SELECT id FROM {order_table(db)} WHERE id = :id FOR UPDATE"),
               {"id": order_id}).scalar_one()
    db.execute(text("SELECT id FROM public.enterprise_users WHERE id = :uid FOR UPDATE"),
               {"uid": order["user_id"]}).scalar_one()
    order = refund_order(db, order_id)
    revoked = order["revoked_uses"] or 0
    remaining = order_usage(order)["remaining"]
    change = 0
    if partial_revoked_uses is not None:
        change = partial_revoked_uses - revoked
        if (order["refunded_at"] is not None
                or amount_minor < (order["refunded_amount_minor"] or 0)
                or not 0 <= change <= remaining):
            raise HTTPException(409, "The requested total is inconsistent with the refund or the unused rights.")
    if full and order["refunded_at"] is None:
        if order["grant_id"] is not None:
            db.execute(text("""
                UPDATE public.enterprise_usage_grants SET expires_at = LEAST(expires_at, clock_timestamp())
                WHERE id = :grant_id AND user_id = :uid
            """), {"grant_id": order["grant_id"], "uid": order["user_id"]})
        db.execute(text(f"""
            UPDATE {order_table(db)}
            SET refunded_at = clock_timestamp(), revoked_uses = :revoked, refunded_amount_minor = :amount
            WHERE id = :id
        """), {"id": order_id, "revoked": revoked + remaining, "amount": amount_minor})
    else:
        db.execute(text(f"""
            UPDATE {order_table(db)}
            SET refunded_amount_minor = :amount
            WHERE id = :id AND (refunded_at IS NULL OR :full)
              AND (refunded_amount_minor IS NULL OR refunded_amount_minor < :amount)
        """), {"id": order_id, "amount": amount_minor, "full": full})
    if change:
        db.execute(text("""
            UPDATE public.enterprise_usage_grants SET quantity = quantity - :change
            WHERE id = :grant_id AND user_id = :uid
        """), {"grant_id": order["grant_id"], "uid": order["user_id"], "change": change})
        db.execute(text(f"""
            UPDATE {order_table(db)} SET revoked_uses = :revoked WHERE id = :id
        """), {"id": order_id, "revoked": partial_revoked_uses})
    order = refund_order(db, order_id)
    db.commit()
    return order_usage(order)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("order_id", type=UUID)
    parser.add_argument("--reconcile", action="store_true", help="Verify the refund with iyzico and remove unused rights after a full refund.")
    parser.add_argument("--revoke-uses", type=int, help="Cumulative number of unused rights to remove for a partial refund.")
    parser.add_argument("--refunded-amount-minor", type=int, help="Expected cumulative partial refund amount in cents or kuruş.")
    args = parser.parse_args()
    if (args.revoke_uses is not None or args.refunded_amount_minor is not None) and (
        not args.reconcile or args.revoke_uses is None or args.revoke_uses < 0
        or args.refunded_amount_minor is None or args.refunded_amount_minor <= 0
    ):
        parser.error("Partial rights removal requires --reconcile, --revoke-uses and --refunded-amount-minor.")
    database_url = os.getenv("IYZICO_SANDBOX_DATABASE_URL")
    with (Session(bind=create_engine(database_url)) if database_url else SessionLocal()) as db:
        if not sandbox_grants_enabled(db):
            parser.exit(1, "An isolated sandbox database is required.\n")
        try:
            if args.reconcile:
                result = reconcile_refund(db, args.order_id, partial_revoked_uses=args.revoke_uses,
                                          expected_refunded_amount_minor=args.refunded_amount_minor)
            else:
                result = order_usage(refund_order(db, args.order_id))
        except HTTPException as exc:
            parser.exit(1, f"{exc.detail}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
