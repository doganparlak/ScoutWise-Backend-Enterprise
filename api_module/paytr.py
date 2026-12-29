"""PayTR iFrame checkout with distinct test and live orders."""
import base64
import hmac
import ipaddress
import json
import os
import re
from typing import Literal
from urllib.parse import parse_qsl
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from api_module.database import get_db
from api_module.iyzico_sandbox import SandboxOrderIn, PACKAGE_AMOUNTS_MINOR, individual_email
from api_module.utilities import require_auth

router = APIRouter(prefix="/payments/paytr")


class Invoice(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    office: str = Field(default="", max_length=100)
    taxId: str = Field(default="", max_length=50)


class Order(SandboxOrderIn):
    paymentMode: Literal["test", "live"] = "test"
    invoice: Invoice | None = None
    identityNumber: str = Field(default="", max_length=0)
    city: str = Field(min_length=1, max_length=400)
    address: str = Field(min_length=1, max_length=400)
    postalCode: str = Field(default="", max_length=400)


def credentials():
    mid, key, salt = [os.getenv("PAYTR_MERCHANT_" + k, "").strip() for k in ("ID", "KEY", "SALT")]
    if not re.fullmatch("[0-9]+", mid) or not key or not salt:
        raise HTTPException(503, "PayTR test credentials unavailable")
    return mid, key, salt


def checkout_mode():
    test = os.getenv("PAYTR_TEST_ENABLED") == "true"
    live = os.getenv("PAYTR_LIVE_ENABLED") == "true"
    if test == live:
        raise HTTPException(503, "Select exactly one payment mode")
    return "test" if test else "live"


def config():
    origin = os.getenv("PAYTR_RETURN_ORIGIN", "").rstrip("/")
    if (checkout_mode() == "live" and not origin.startswith("https://")) or origin not in (
        "https://scoutwise.ai", "https://www.scoutwise.ai", "http://localhost:3000", "http://127.0.0.1:3000"
    ):
        raise HTTPException(503, "Test payments disabled")
    return (*credentials(), origin)


def sign(key, message):
    return base64.b64encode(hmac.digest(key.encode(), message.encode(), "sha256")).decode()


@router.get("/availability")
def available():
    try:
        config()
    except HTTPException:
        return {"enabled": False}
    return {"enabled": True, "mode": checkout_mode()}


@router.post("/initialize")
def initialize(order: Order, request: Request, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    mid, key, salt, origin = config()
    if order.paymentMode != checkout_mode():
        raise HTTPException(409, "Checkout mode changed")
    test = order.paymentMode == "test"
    email = individual_email(db, user_id)
    amount = PACKAGE_AMOUNTS_MINOR[order.quantity]
    if amount != order.displayedAmountMinor:
        raise HTTPException(409, "Price changed")
    name = f"{order.firstName} {order.lastName}"
    address = ", ".join(filter(None, [order.address, order.city, order.postalCode]))
    inv = order.invoice
    if len(name) > 60 or len(address) > 400 or len(email) > 100 or (inv and (
        (order.country == "TR" and (not inv.office or not re.fullmatch("[0-9]{10,11}", inv.taxId)))
        or (order.country != "TR" and inv.office)
    )):
        raise HTTPException(422, "Invalid invoice")
    try:
        # Test checkout metadata only. Never use this header for authorization.
        if origin.startswith("https://"):
            ip = ipaddress.ip_address(request.headers.get("x-paytr-buyer-ip", ""))
        else:
            ip = ipaddress.ip_address(request.client.host)
        if ip.is_loopback and origin.startswith("http://"):
            ip = ipaddress.ip_address(os.getenv("PAYTR_TEST_PUBLIC_IP", ""))
        if not ip.is_global:
            raise ValueError
    except (ValueError, AttributeError):
        raise HTTPException(503, "Public buyer IP required") from None
    oid = uuid4()
    basket = base64.b64encode(json.dumps([[f"ScoutWise {order.quantity} analyses", f"{amount//100}.{amount%100:02}", 1]]).encode()).decode()
    data = dict(merchant_id=mid, user_ip=str(ip), merchant_oid=oid.hex, email=email,
                payment_amount=str(amount), user_basket=basket, no_installment="1",
                max_installment="0", currency="TL", test_mode="1" if test else "0")
    signature_fields = ("merchant_id", "user_ip", "merchant_oid", "email", "payment_amount",
                        "user_basket", "no_installment", "max_installment", "currency", "test_mode")
    token = sign(key, "".join(data[k] for k in signature_fields) + salt)
    url = f"{origin}/enterprise/usage/result?order={oid}&provider=paytr"
    data.update(paytr_token=token, user_name=name, user_address=address, user_phone=order.phone,
                merchant_ok_url=url, merchant_fail_url=url, lang=order.locale, timeout_limit="30")
    db.rollback()  # Release the read transaction during the network call.
    try:
        response = requests.post("https://www.paytr.com/odeme/api/get-token", data=data,
                                 timeout=(4, 15), allow_redirects=False)
        result = response.json()
        if response.status_code != 200 or not isinstance(result, dict) or result.get("status") != "success" or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", str(result.get("token") or "")):
            raise ValueError
    except (requests.RequestException, ValueError):
        raise HTTPException(502, "PayTR test checkout unavailable") from None
    db.execute(text("""
        INSERT INTO public.enterprise_orders
        (id,user_id,country,currency,amount_minor,quantity,locale,package_checkout,payment_provider,merchant_oid,
         buyer_first_name,buyer_last_name,buyer_email,buyer_phone,billing_type,billing_address,billing_city,
         billing_postal_code,billing_company_name,billing_tax_office,billing_tax_id)
        VALUES (:id,:uid,:country,'TRY',:amount,:quantity,:locale,true,:provider,:oid,
                :first,:last,:email,:phone,:kind,:address,:city,:postal,:company,:office,:tax)
    """), dict(provider="paytr-test" if test else "paytr", id=str(oid), uid=user_id, country=order.country, amount=amount, quantity=order.quantity,
               locale=order.locale, oid=oid.hex, first=order.firstName, last=order.lastName, email=email,
               phone=order.phone, kind="business" if inv else "individual", address=order.address,
               city=order.city, postal=order.postalCode or None, company=inv.name if inv else None,
               office=inv.office or None if inv else None, tax=inv.taxId or None if inv else None))
    db.commit()
    return {"token": result["token"], "order": str(oid)}


def credit_test_order(db, order_id):
    # Keep simulated credits out of the paid purchases ledger.
    order = db.execute(text("""
        SELECT user_id, quantity FROM public.enterprise_orders
        WHERE id=:id AND payment_provider='paytr-test' AND state='success'
          AND verified_at IS NOT NULL AND test_grant_id IS NULL AND refunded_at IS NULL
          AND coalesce(refunded_amount_minor,0)=0
          AND NOT EXISTS (SELECT 1 FROM public.enterprise_paytr_refunds r
                          WHERE r.order_id=:id AND r.state IN ('pending','review','confirmed'))
        FOR UPDATE
    """), {"id":order_id}).mappings().one_or_none()
    if not order:
        return
    db.execute(text("SELECT id FROM public.enterprise_users WHERE id=:uid FOR UPDATE"), {"uid":order["user_id"]})
    grant = db.execute(text("""
        INSERT INTO public.enterprise_usage_grants (user_id,source,quantity,created_at)
        VALUES (:uid,'purchase',:qty,clock_timestamp()) RETURNING id
    """), dict(uid=order["user_id"],qty=order["quantity"])).scalar_one()
    db.execute(text("UPDATE public.enterprise_orders SET test_grant_id=:grant WHERE id=:id"),
               dict(grant=grant,id=order_id))


def settle(fields, db):
    _, key, salt = credentials()
    oid, status, total, signature = [fields.get(k, "") for k in ("merchant_oid", "status", "total_amount", "hash")]
    if not re.fullmatch("[a-f0-9]{32}", oid) or status not in ("success", "failed") or not re.fullmatch("[0-9]{1,15}", total):
        raise HTTPException(400, "Invalid callback")
    if not hmac.compare_digest(sign(key, oid + salt + status + total).encode(), signature.encode()):
        raise HTTPException(403, "Invalid signature")
    row = db.execute(text("""
        SELECT id,user_id,state,amount_minor,payment_provider,quantity,currency FROM public.enterprise_orders
        WHERE merchant_oid=:oid AND payment_provider IN ('paytr-test','paytr') FOR UPDATE
    """), {"oid": oid}).mappings().one_or_none()
    if not row:
        raise HTTPException(404, "Unknown order")
    success = status == "success"
    test = row["payment_provider"] == "paytr-test"
    if fields.get("test_mode", "0") != ("1" if test else "0") or (success and (
        int(total) != row["amount_minor"] or fields.get("payment_amount") != str(row["amount_minor"])
        or fields.get("currency") not in ("TL", "TRY")
    )):
        raise HTTPException(409, "Payment mismatch")
    if row["state"] == "pending":
        code = fields.get("failed_reason_code", "")
        db.execute(text("""
            UPDATE public.enterprise_orders SET state=:state, verified_at=now(),
              payment_id=:pid, provider_total_minor=:total, failure_code=:code
            WHERE merchant_oid=:oid AND payment_provider IN ('paytr-test','paytr') AND state='pending'
        """), dict(state="success" if success else "failure", pid=oid if success else None,
                   total=int(total) or None, oid=oid, code=code if not success and re.fullmatch("[0-9]{1,64}", code) else None))
        if success and test:
            credit_test_order(db, row["id"])
        if success and not test:
            uses = db.execute(text("""
                SELECT quantity + bonus_quantity FROM public.record_enterprise_usage_purchase(
                    :uid, :payment, :qty, :amount, :currency, :order_id)
            """), dict(uid=row["user_id"], payment="paytr:" + oid, qty=row["quantity"],
                       amount=row["amount_minor"], currency=row["currency"], order_id=row["id"])).scalar_one()
            if uses != row["quantity"]:
                raise HTTPException(409, "Unexpected grant")
            db.execute(text("UPDATE public.enterprise_orders SET credited_uses=:uses WHERE id=:id"),
                       dict(uses=uses, id=row["id"]))
    db.commit()
    return PlainTextResponse("OK")


@router.post("/callback")
async def callback(request: Request, db: Session = Depends(get_db)):
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
        raise HTTPException(415)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 16384:
            raise HTTPException(413)
        raw.extend(chunk)
    try:
        pairs = parse_qsl(raw.decode(), keep_blank_values=True, max_num_fields=64)
        if len(dict(pairs)) != len(pairs):
            raise ValueError
    except ValueError:
        raise HTTPException(400) from None
    return await run_in_threadpool(settle, dict(pairs), db)


@router.get("/orders/{order_id}")
def result(order_id: UUID, user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    row = db.execute(text("""
        SELECT state AS status, payment_provider, CASE WHEN test_grant_id IS NOT NULL THEN quantity ELSE credited_uses END AS "creditedUses", quantity, locale, currency, country, amount_minor AS "amountMinor",
               refunded_at AS "refundedAt", refunded_amount_minor AS "refundedAmountMinor",
               revoked_uses AS "revokedUses"
        FROM public.enterprise_orders WHERE id=:id AND user_id=:uid AND payment_provider IN ('paytr-test','paytr')
    """), dict(id=str(order_id), uid=user_id)).mappings().one_or_none()
    if not row:
        raise HTTPException(404)
    return {**row, "testGrantsEnabled": False, "simulation": row["payment_provider"] == "paytr-test"}
