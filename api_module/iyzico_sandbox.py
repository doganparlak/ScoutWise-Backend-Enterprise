"""Hosted iyzico Checkout Form for Enterprise sandbox payments."""
import base64
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hmac
import json
import logging
import os
import re
import secrets
from typing import Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api_module.order_storage import order_table
from api_module.database import get_db
from api_module.enterprise_usage import enterprise_account_access
from api_module.utilities import require_auth

router = APIRouter(prefix="/payments/iyzico")
logger = logging.getLogger(__name__)
API_URL = "https://sandbox-api.iyzipay.com"
CHECKOUT_HOST = "sandbox-cpp.iyzipay.com"
INITIALIZE = "/payment/iyzipos/checkoutform/initialize/auth/ecom"
RETRIEVE = "/payment/iyzipos/checkoutform/auth/ecom/detail"
CALLBACK_PATH = "/api/enterprise/payments/iyzico/callback"
PACKAGE_AMOUNTS_MINOR = {
    25: 37475, 100: 129900, 250: 299750, 500: 499500,
    1000: 750000, 2000: 1199900, 5000: 2499900, 10000: 3999900,
}


@dataclass(frozen=True)
class SandboxSettings:
    key: str
    secret: str
    callback_url: str
    return_origin: str


def sandbox_settings() -> SandboxSettings | None:
    key = os.getenv("IYZICO_SANDBOX_API_KEY", "").strip()
    secret = os.getenv("IYZICO_SANDBOX_SECRET_KEY", "").strip()
    callback = os.getenv("IYZICO_SANDBOX_CALLBACK_URL", "").strip()
    origin = os.getenv("IYZICO_SANDBOX_RETURN_ORIGIN", "http://localhost:3000").strip().rstrip("/")
    try:
        callback_url, return_url = urlsplit(callback), urlsplit(origin)
        valid = (
            key.startswith("sandbox-") and secret.startswith("sandbox-")
            and callback_url.scheme == "https" and bool(callback_url.hostname)
            and callback_url.path == CALLBACK_PATH
            and (return_url.scheme == "https" or
                 (return_url.scheme == "http" and return_url.hostname in ("localhost", "127.0.0.1")))
            and bool(return_url.hostname) and not return_url.path
            and not any(url.username or url.password or url.query or url.fragment for url in (callback_url, return_url))
        )
    except ValueError:
        return None
    return SandboxSettings(key, secret, callback, origin) if valid else None


def ready_settings(db: Session, *, for_new_order: bool = False) -> SandboxSettings | None:
    # Keep existing checkout callbacks, order lookups and refunds available.
    if for_new_order and os.getenv("ENTERPRISE_ALLOW_NEW_SANDBOX_ORDERS") != "true":
        return None
    settings = sandbox_settings()
    if settings and db.execute(text(f"""
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_attribute
            WHERE attrelid = to_regclass('{order_table(db)}')
              AND attname = :column AND NOT attisdropped
        )
    """), {"column": "package_checkout" if for_new_order else "checkout_token"}).scalar_one():
        return settings
    return None


def require_ready(db: Session, *, for_new_order: bool = False) -> SandboxSettings:
    settings = ready_settings(db, for_new_order=for_new_order)
    if settings is None:
        raise HTTPException(503, "Sandbox checkout is not configured.")
    return settings


class SandboxOrderIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    country: str = Field(pattern=r"^[A-Z]{2}$")
    quantity: int = Field(strict=True)
    displayedAmountMinor: int = Field(gt=0, strict=True)
    currency: Literal["TRY"]
    locale: Literal["tr", "en"]
    firstName: str = Field(min_length=1, max_length=100)
    lastName: str = Field(min_length=1, max_length=100)
    phone: str = Field(pattern=r"^\+[1-9][0-9]{5,14}$")
    identityNumber: str = Field(default="", max_length=50)
    address: str = Field(min_length=1, max_length=250)
    city: str = Field(min_length=1, max_length=100)
    postalCode: str = Field(default="", max_length=20)
    readInformation: Literal[True]
    acceptedAgreement: Literal[True]

    @field_validator("quantity")
    @classmethod
    def validate_package_quantity(cls, quantity: int) -> int:
        if quantity not in PACKAGE_AMOUNTS_MINOR:
            raise ValueError("Select a valid Enterprise package.")
        return quantity


class CheckoutCallback(BaseModel):
    token: str = Field(min_length=1, max_length=255)


class CheckoutNotification(BaseModel):
    iyziEventType: str = Field(min_length=1, max_length=60)
    iyziPaymentId: int | str = Field(validation_alias=AliasChoices("iyziPaymentId", "paymentId"))
    token: str = Field(min_length=1, max_length=255)
    paymentConversationId: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=60)


def iyzico_call(settings: SandboxSettings, path: str, payload: dict, *, get: bool = False) -> dict:
    body = b"" if get else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    random_key = secrets.token_hex(16)
    secret = settings.secret.encode()
    signature = hmac.digest(secret, (random_key + path).encode() + body, "sha256").hex()
    auth = base64.b64encode(f"apiKey:{settings.key}&randomKey:{random_key}&signature:{signature}".encode()).decode()
    try:
        headers = {"Content-Type": "application/json", "Authorization": "IYZWSv2 " + auth, "x-iyzi-rnd": random_key}
        url = API_URL + path
        if get:
            response = requests.get(url, params=payload, timeout=(5, 15), allow_redirects=False, headers=headers)
        else:
            response = requests.post(url, data=body, timeout=(5, 15), allow_redirects=False, headers=headers)
        if not 200 <= response.status_code < 300:
            raise HTTPException(502, "iyzico Sandbox is temporarily unavailable.")
        result = response.json(parse_float=Decimal)
    except (requests.RequestException, ValueError) as exc:
        raise HTTPException(502, "iyzico Sandbox is temporarily unavailable.") from exc
    if not isinstance(result, dict):
        raise HTTPException(502, "Unexpected iyzico response.")
    return result


def iyzico_money(raw) -> str:
    amount = Decimal(str(raw))
    if not amount.is_finite() or abs(amount) > 100_000_000_000 or amount.as_tuple().exponent < -12:
        raise InvalidOperation()
    value = format(amount, "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


def valid_signature(settings: SandboxSettings, result: dict, fields: tuple[str, ...]) -> bool:
    signature = result.get("signature")
    if signature is None:
        # Some sandbox responses omit this optional field. Retrieval still uses
        # the authenticated API over TLS, and all payment identifiers are compared.
        return True
    if not isinstance(signature, str) or not signature.isascii():
        return False
    try:
        data = ":".join(iyzico_money(result[key]) if key in ("price", "paidPrice") else str(result[key]) for key in fields)
    except (KeyError, InvalidOperation):
        return False
    expected = hmac.digest(settings.secret.encode(), data.encode(), "sha256").hex()
    return hmac.compare_digest(expected, signature)


def individual_email(db: Session, user_id: str) -> str:
    email = db.execute(text("""
        SELECT email FROM public.enterprise_users WHERE id = :id AND is_email_verified
    """), {"id": user_id}).scalar_one_or_none()
    if not email or enterprise_account_access(db, user_id) != "individual":
        raise HTTPException(403, "A verified individual Enterprise account is required.")
    return email


@router.get("/availability")
def checkout_availability(db: Session = Depends(get_db)):
    return {"enabled": ready_settings(db, for_new_order=True) is not None}


@router.post("/initialize")
def initialize_checkout(
    order: SandboxOrderIn, user_id: str = Depends(require_auth), db: Session = Depends(get_db)
):
    settings = require_ready(db, for_new_order=True)
    email = individual_email(db, user_id)
    currency = order.currency
    amount_minor = PACKAGE_AMOUNTS_MINOR[order.quantity]
    if amount_minor != order.displayedAmountMinor:
        raise HTTPException(409, "The quoted price changed. Please reopen the package.")
    if order.country == "TR" and len(order.identityNumber) < 5:
        raise HTTPException(422, "A sample identity number is required for Turkish billing.")
    order_id = str(uuid4())
    amount = f"{Decimal(amount_minor) / 100:.2f}"
    contact = f"{order.firstName} {order.lastName}"
    address = {"contactName": contact, "city": order.city, "country": order.country, "address": order.address}
    postal = {"zipCode": order.postalCode} if order.postalCode else {}
    # Do not keep database connections open during provider requests.
    db.rollback()
    result = iyzico_call(settings, INITIALIZE, {
        "locale": order.locale, "conversationId": order_id, "basketId": order_id,
        "price": amount, "paidPrice": amount, "currency": currency,
        "paymentGroup": "PRODUCT", "callbackUrl": settings.callback_url, "enabledInstallments": [1],
        "buyer": {"id": user_id, "name": order.firstName, "surname": order.lastName,
                  "email": email, "gsmNumber": order.phone,
                  "identityNumber": order.identityNumber if order.country == "TR" else "11111111111",
                  "registrationAddress": order.address, "city": order.city, "country": order.country, **postal},
        "billingAddress": {**address, **postal},
        "basketItems": [{"id": f"enterprise-analysis-pack-{order.quantity}",
                         "name": f"ScoutWise Enterprise Analysis Pack ({order.quantity} uses)",
                         "category1": "Software", "itemType": "VIRTUAL", "price": amount}],
    })
    token, link = result.get("token"), result.get("paymentPageUrl")
    try:
        parsed = urlsplit(link) if isinstance(link, str) else None
        hosted_url = (parsed and parsed.scheme == "https" and parsed.netloc == CHECKOUT_HOST
                      and parse_qs(parsed.query).get("token") == [token])
    except ValueError:
        hosted_url = False
    if (
        result.get("status") != "success" or result.get("conversationId") != order_id
        or not isinstance(token, str) or not 0 < len(token) <= 255 or not hosted_url
        or not valid_signature(settings, result, ("conversationId", "token"))
    ):
        code = result.get("errorCode")
        safe_code = code if isinstance(code, str) and code.isascii() and code.isalnum() and len(code) <= 24 else None
        logger.warning("iyzico sandbox checkout initialization rejected order=%s code=%s", order_id, safe_code)
        raise HTTPException(502, "iyzico Sandbox could not open the hosted payment page.")
    db.execute(text(f"""
        INSERT INTO {order_table(db)}
          (id, user_id, checkout_token, country, currency, amount_minor, quantity, locale, package_checkout)
        VALUES (:id, :uid, :token, :country, :currency, :amount, :quantity, :locale, TRUE)
    """), {"id": order_id, "uid": user_id, "token": token, "country": order.country,
            "currency": currency, "amount": amount_minor, "quantity": order.quantity, "locale": order.locale})
    db.commit()
    return {"paymentPageUrl": link}


RESULT_SIGNED_FIELDS = ("paymentStatus", "paymentId", "currency", "basketId", "conversationId", "paidPrice", "price", "token")


def verify_checkout(db: Session, settings: SandboxSettings, order: dict, *, notified_payment_id: str | None = None) -> dict:
    if order["payment_provider"] != "iyzico-sandbox":
        raise HTTPException(409, "This order does not support sandbox verification.")
    if order["state"] == "success" or (order["state"] == "failure" and notified_payment_id is None):
        return order
    db.rollback()
    result = iyzico_call(settings, RETRIEVE, {
        "locale": order["locale"], "conversationId": str(order["id"]), "token": order["checkout_token"],
    })
    state = result.get("paymentStatus")
    fraud = result.get("fraudStatus")
    if result.get("conversationId") != str(order["id"]) or result.get("token") != order["checkout_token"]:
        return order
    if notified_payment_id is not None and (state != "SUCCESS" or str(result.get("paymentId")) != notified_payment_id):
        return order
    if state == "FAILURE" or (state == "SUCCESS" and fraud == -1):
        if not valid_signature(settings, result, RESULT_SIGNED_FIELDS):
            return order
        new_state, payment_id = "failure", None
    elif result.get("status") == "success" and state == "SUCCESS" and fraud == 1:
        try:
            expected = Decimal(order["amount_minor"]) / 100
            valid = (
                result.get("currency") == order["currency"] and result.get("basketId") == str(order["id"])
                and Decimal(iyzico_money(result.get("price"))) == expected
                and Decimal(iyzico_money(result.get("paidPrice"))) == expected
                and valid_signature(settings, result, RESULT_SIGNED_FIELDS)
            )
        except InvalidOperation:
            valid = False
        payment_id = result.get("paymentId")
        if not valid or not isinstance(payment_id, (int, str)) or not 0 < len(str(payment_id)) <= 128:
            return order
        new_state, payment_id = "success", str(payment_id)
    else:
        return order

    # A verified success notification can supersede a failure from an earlier attempt.
    updated = db.execute(text(f"""
        UPDATE {order_table(db)}
        SET state = :state, payment_id = :payment, verified_at = now()
        WHERE id = :id AND (state = 'pending' OR (state = 'failure' AND :replace_failure))
        RETURNING *
    """), {"id": order["id"], "state": new_state, "payment": payment_id,
            "replace_failure": new_state == "success" and notified_payment_id is not None}).mappings().one_or_none()
    if updated is None:
        updated = db.execute(text(f"""
            SELECT * FROM {order_table(db)} WHERE id = :id
        """), {"id": order["id"]}).mappings().one()
    db.commit()
    return dict(updated)


def sandbox_grants_enabled(db: Session) -> bool:
    return (os.getenv("IYZICO_SANDBOX_GRANT_TEST_USES") == "true"
            and db.get_bind().url.host in ("localhost", "127.0.0.1", "::1"))


def grant_sandbox_purchase(db: Session, order_id: UUID) -> None:
    order = db.execute(text(f"""
        SELECT * FROM {order_table(db)} WHERE id = :id FOR UPDATE
    """), {"id": order_id}).mappings().one()
    if order["credited_uses"] is None and order.get("refunded_at") is None:
        credited_uses = db.execute(text("""
            SELECT quantity + bonus_quantity
            FROM public.record_enterprise_usage_purchase(:uid, :payment, :quantity, :amount, :currency, :order_id)
        """), {"uid": order["user_id"], "payment": f"iyzico-sandbox:{order['payment_id']}",
                "quantity": order["quantity"], "amount": order["amount_minor"],
                "currency": order["currency"], "order_id": order_id}).scalar_one()
        db.execute(text(f"""
            UPDATE {order_table(db)} SET credited_uses = :uses WHERE id = :id
        """), {"id": order_id, "uses": credited_uses})
    db.commit()


@router.post("/webhook")
def checkout_webhook(
    data: CheckoutNotification, signature: str = Header(default="", alias="X-IYZ-SIGNATURE-V3"),
    db: Session = Depends(get_db),
):
    settings = require_ready(db)
    payment_id = str(data.iyziPaymentId)
    if not re.fullmatch(r"[0-9]{1,20}", payment_id):
        raise HTTPException(422, "Invalid payment identifier.")
    signed = settings.secret + data.iyziEventType + payment_id + data.token + data.paymentConversationId + data.status
    expected = hmac.digest(settings.secret.encode(), signed.encode(), "sha256").hex()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", signature) or not hmac.compare_digest(expected, signature.lower()):
        raise HTTPException(401, "Invalid iyzico webhook signature.")
    if data.iyziEventType not in ("CHECKOUT_FORM_AUTH", "CHECKOUTFORM_AUTH") or data.status != "SUCCESS":
        return {"received": True}
    try:
        order_id = UUID(data.paymentConversationId)
    except ValueError as exc:
        raise HTTPException(400, "Invalid order reference.") from exc
    order = db.execute(text(f"""
        SELECT * FROM {order_table(db)} WHERE id = :id AND checkout_token = :token
    """), {"id": order_id, "token": data.token}).mappings().one_or_none()
    if order is None:
        raise HTTPException(404, "Checkout session not found.")
    try:
        verified = verify_checkout(db, settings, dict(order), notified_payment_id=payment_id)
        if verified["state"] != "success" or verified["payment_id"] != payment_id:
            raise HTTPException(503, "Payment is awaiting verification.")
        if sandbox_grants_enabled(db):
            grant_sandbox_purchase(db, order_id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("iyzico sandbox notification could not be recorded order=%s", order_id)
        raise HTTPException(503, "Payment processing is temporarily unavailable.") from exc
    return {"received": True}


@router.post("/callback")
def checkout_callback(data: CheckoutCallback, db: Session = Depends(get_db)):
    settings = require_ready(db)
    order = db.execute(text(f"""
        SELECT * FROM {order_table(db)} WHERE checkout_token = :token
    """), {"token": data.token}).mappings().one_or_none()
    if order is None:
        raise HTTPException(404, "Checkout session not found.")
    try:
        verify_checkout(db, settings, dict(order))
    except HTTPException as exc:
        if exc.status_code != 502:
            raise
        # Return the browser to ScoutWise. The order can be checked again there.
    return {"orderId": str(order["id"]), "returnOrigin": settings.return_origin}


@router.get("/orders/{order_id}")
def checkout_result(
    order_id: UUID, user_id: str = Depends(require_auth), db: Session = Depends(get_db)
):
    settings = require_ready(db)
    order = db.execute(text(f"""
        SELECT * FROM {order_table(db)} WHERE id = :id AND user_id = :uid
    """), {"id": order_id, "uid": user_id}).mappings().one_or_none()
    if order is None:
        raise HTTPException(404, "Checkout session not found.")
    try:
        result = verify_checkout(db, settings, dict(order))
    except HTTPException as exc:
        if exc.status_code != 502:
            raise
        result = order
    return {"status": result["state"], "quantity": result["quantity"],
            "creditedUses": result.get("credited_uses"), "testGrantsEnabled": sandbox_grants_enabled(db),
            "refundedAt": result.get("refunded_at"), "revokedUses": result.get("revoked_uses"),
            "refundedAmountMinor": result.get("refunded_amount_minor"),
            "country": result["country"], "currency": result["currency"], "amountMinor": result["amount_minor"], "locale": result["locale"]}
