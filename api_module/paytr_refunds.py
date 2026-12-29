"""Admin-only PayTR refunds. An ambiguous response must never trigger an automatic retry."""
from decimal import Decimal, InvalidOperation
import os
from uuid import UUID

import requests
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from api_module.database import get_db
from api_module.iyzico_orders import require_payment_admin
from api_module.iyzico_refunds import refund_order, order_usage
from api_module.paytr import credentials, sign
from api_module.utilities import require_auth

router = APIRouter(prefix="/payments/paytr")


class Refund(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requestId: UUID
    amountMinor: int = Field(strict=True, gt=0, le=3999900)
    previousMinor: int = Field(strict=True, ge=0, le=3999900)
    revokeCount: int = Field(strict=True, gt=0, le=10000)


def enabled(provider):
    return ((provider == "paytr-test" and os.getenv("PAYTR_TEST_ENABLED") == "true")
            or (provider == "paytr" and os.getenv("PAYTR_LIVE_REFUNDS_ENABLED") == "true"))


def lock_order(db, oid):
    uid = db.scalar(text("SELECT user_id FROM public.enterprise_orders WHERE id=:id FOR UPDATE"), {"id": oid})
    if not uid:
        raise HTTPException(404)
    db.execute(text("SELECT id FROM public.enterprise_users WHERE id=:id FOR UPDATE"), {"id": uid})
    return refund_order(db, oid)


def validate(o, req):
    if (not enabled(o["payment_provider"]) or o["state"] != "success" or not o["verified_at"]
            or not o["merchant_oid"] or o["merchant_oid"] != o["payment_id"] or o["currency"] != "TRY"
            or o["provider_total_minor"] != o["amount_minor"] or o["refunded_at"]
            or (o["refunded_amount_minor"] or 0) != req.previousMinor):
        raise HTTPException(409, "Order not refundable or changed")
    total = req.previousMinor + req.amountMinor
    if total > o["amount_minor"] or o["in_progress"]:
        raise HTTPException(409, "Invalid total or analysis in progress")
    if o["payment_provider"] == "paytr" and (not o["grant_id"] or o["granted"] != o["credited_uses"]):
        raise HTTPException(409, "Purchase reconciliation required")
    test = o["payment_provider"] == "paytr-test"
    quantity = o["quantity"] if test else o["granted"]
    price = o["amount_minor"]
    if quantity <= 0 or price <= 0:
        raise HTTPException(409, "Invalid package")
    # Test purchases never have grants. Recover simulated units from cumulative cents.
    prior = ((req.previousMinor * quantity + price // 2) // price if test else (o["revoked_uses"] or 0))
    available = quantity - prior if test else order_usage(o)["remaining"]
    if req.revokeCount > available or prior + req.revokeCount > quantity:
        raise HTTPException(409, "Refresh remaining uses")
    # Round the cumulative total once so split refunds cannot create rounding drift.
    expected = ((prior + req.revokeCount) * price + quantity // 2) // quantity
    if total != expected:
        raise HTTPException(409, "Refund does not match selected uses")
    full = total == price
    return total, full


def submit(mid, key, salt, order, req):
    amount = f"{req.amountMinor // 100}.{req.amountMinor % 100:02}"
    merchant_oid = order["merchant_oid"]
    ref = req.requestId.hex
    try:
        response = requests.post("https://www.paytr.com/odeme/iade", data={
            "merchant_id": mid, "merchant_oid": merchant_oid, "return_amount": amount,
            "reference_no": ref, "paytr_token": sign(key, mid + merchant_oid + amount + salt),
        }, timeout=(3, 10), allow_redirects=False)
        if response.status_code != 200:
            return "review"
        data = response.json()
        if not isinstance(data, dict):
            return "review"
        if data.get("status") == "failed":
            return "rejected"
        if (data.get("status") == "success" and data.get("merchant_oid") == merchant_oid
                and data.get("reference_no") == ref
                and Decimal(str(data.get("return_amount"))) == Decimal(amount)
                and str(data.get("is_test", 0)) == ("1" if order["payment_provider"] == "paytr-test" else "0")):
            return "confirmed"
    except (requests.RequestException, InvalidOperation, ValueError):
        pass
    return "review"


@router.post("/admin/orders/{order_id}/refund", dependencies=[Depends(require_payment_admin)])
def issue_refund(order_id: UUID, req: Refund, db: Session = Depends(get_db), admin: str = Depends(require_auth)):
    auth = credentials()
    order = lock_order(db, order_id)
    ref = req.requestId.hex
    existing = db.execute(text("""
        SELECT * FROM public.enterprise_paytr_refunds WHERE reference_no=:ref
    """), {"ref": ref}).mappings().one_or_none()
    if existing:
        if (existing["order_id"] == order_id and existing["state"] == "confirmed"
                and existing["amount_minor"] == req.amountMinor and existing["previous_minor"] == req.previousMinor
                and existing["revoke_count"] == req.revokeCount):
            return order_usage(order)
        raise HTTPException(409, "Check refund history")
    validate(order, req)
    inserted = db.scalar(text("""
        INSERT INTO public.enterprise_paytr_refunds
        (reference_no,order_id,admin_id,amount_minor,previous_minor,revoke_count)
        VALUES (:ref,:oid,:admin,:amount,:previous,:revoke)
        ON CONFLICT DO NOTHING RETURNING reference_no
    """), dict(ref=ref, oid=order_id, admin=admin, amount=req.amountMinor,
               previous=req.previousMinor, revoke=req.revokeCount))
    if not inserted:
        raise HTTPException(409, "Refund pending review")
    db.commit()  # Persist intent before any external request, including process crashes.
    order = lock_order(db, order_id)
    try:
        total, full = validate(order, req)
    except HTTPException:
        db.execute(text("UPDATE public.enterprise_paytr_refunds SET state='rejected',updated_at=now() WHERE reference_no=:ref"), {"ref": ref})
        db.commit()
        raise
    outcome = submit(*auth, order, req)
    db.execute(text("""
        UPDATE public.enterprise_paytr_refunds SET state=:state,updated_at=clock_timestamp()
        WHERE reference_no=:ref
    """), dict(state=outcome, ref=ref))
    if outcome != "confirmed":
        db.commit()
        raise HTTPException(502, outcome)
    test = order["payment_provider"] == "paytr-test"
    if not test and order["grant_id"]:
        if full or req.revokeCount == order["usable_quantity"]:
            db.execute(text("UPDATE public.enterprise_usage_grants SET expires_at=clock_timestamp() WHERE id=:id"),
                       dict(id=order["grant_id"]))
        elif req.revokeCount:
            db.execute(text("UPDATE public.enterprise_usage_grants SET quantity=quantity-:n WHERE id=:id"),
                       dict(id=order["grant_id"], n=req.revokeCount))
    db.execute(text("""
        UPDATE public.enterprise_orders SET refunded_amount_minor=:total,
          revoked_uses=coalesce(revoked_uses,0)+:n,
          refunded_at=CASE WHEN :full THEN clock_timestamp() ELSE NULL END WHERE id=:oid
    """), dict(total=total, n=0 if test else req.revokeCount, full=full, oid=order_id))
    updated = refund_order(db, order_id)
    db.commit()
    return {**order_usage(updated), "refunded_at": updated["refunded_at"]}
