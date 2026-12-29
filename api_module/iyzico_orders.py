"""Enterprise web order history and staff refund reconciliation."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from api_module.order_storage import order_table
from api_module.database import get_db
from api_module.enterprise_usage import is_enterprise_admin
from api_module.iyzico_refunds import order_usage, reconcile_refund, refund_order
from api_module.iyzico_sandbox import individual_email, sandbox_grants_enabled
from api_module.utilities import require_auth

router = APIRouter(prefix="/payments/iyzico")
PAGE_SIZE = 25


def require_payment_admin(user_id: str = Depends(require_auth), db: Session = Depends(get_db)) -> None:
    if not is_enterprise_admin(db, user_id):
        raise HTTPException(403, "Enterprise payment administrator required.")


def sandbox_orders_available(db: Session) -> bool:
    return bool(db.execute(text(f"SELECT to_regclass('{order_table(db)}') IS NOT NULL")).scalar_one())


def list_orders(db: Session, page: int, *, user_id: str | None = None) -> dict:
    if not sandbox_orders_available(db):
        return {"orders": [], "hasMore": False}
    where = "WHERE checkout.user_id = :uid" if user_id else ""
    orders = db.execute(text(f"""
        SELECT checkout.id, checkout.state, checkout.quantity, checkout.currency,
               checkout.amount_minor, checkout.created_at, checkout.refunded_at,
               checkout.refunded_amount_minor, checkout.revoked_uses, checkout.payment_provider, account.email FROM {order_table(db)} AS checkout
        JOIN public.enterprise_users AS account ON account.id = checkout.user_id
        {where}
        ORDER BY checkout.created_at DESC, checkout.id DESC
        LIMIT :limit OFFSET :offset
    """), {"uid": user_id, "limit": PAGE_SIZE + 1, "offset": (page - 1) * PAGE_SIZE}).mappings().all()
    results = []
    for order in orders[:PAGE_SIZE]:
        results.append({
            "id": order["id"], "status": order["state"], "quantity": order["quantity"],
            "currency": order["currency"], "amountMinor": order["amount_minor"], "createdAt": order["created_at"],
            "refundedAt": order.get("refunded_at"), "refundedAmountMinor": order.get("refunded_amount_minor"),
            "revokedUses": order.get("revoked_uses"),
            "provider": order["payment_provider"],
            **({"email": order["email"]} if user_id is None else {}),
        })
    return {"orders": results, "hasMore": len(orders) > PAGE_SIZE}


@router.get("/orders")
def customer_orders(page: int = Query(1, ge=1), user_id: str = Depends(require_auth), db: Session = Depends(get_db)):
    individual_email(db, user_id)
    return list_orders(db, page, user_id=user_id)


@router.get("/admin/orders", dependencies=[Depends(require_payment_admin)])
def admin_orders(page: int = Query(1, ge=1), db: Session = Depends(get_db)):
    return list_orders(db, page)


@router.get("/admin/orders/{order_id}", dependencies=[Depends(require_payment_admin)])
def admin_order(order_id: UUID, db: Session = Depends(get_db)):
    if not sandbox_orders_available(db):
        raise HTTPException(404, "Checkout order not found.")
    order = refund_order(db, order_id)
    # Only staff requesting a single order receive billing details.
    tax_id = order["billing_tax_id"]
    billing = None
    if order["billing_type"]:
        billing = {
            "type": order["billing_type"],
            "buyer": f"{order['buyer_first_name']} {order['buyer_last_name']}",
            "email": order["buyer_email"], "phone": order["buyer_phone"],
            "company": order["billing_company_name"], "office": order["billing_tax_office"],
            "tax_suffix": "••••" + tax_id[-4:] if tax_id and len(tax_id) > 4 else ("••••" if tax_id else None),
            "address": ", ".join(filter(None, (
                order["billing_address"], order["billing_city"], order["billing_postal_code"], order["country"]
            ))),
        }
    from api_module.paytr_refunds import enabled
    history = None
    ready = enabled(order["payment_provider"]) and bool(db.scalar(text(
        "SELECT to_regclass('public.enterprise_paytr_refunds') IS NOT NULL")))
    if ready:
        history = db.execute(text("""
            SELECT reference_no,state,amount_minor,updated_at FROM public.enterprise_paytr_refunds
            WHERE order_id=:id ORDER BY created_at DESC LIMIT 1
        """), {"id": order_id}).mappings().one_or_none()
    legacy = order["payment_provider"] == "iyzico-sandbox"
    return {
        **order_usage(order), "provider": order["payment_provider"],
        "payment_reference": order["merchant_oid"] or order["payment_id"],
        "provider_total_minor": order["provider_total_minor"], "failure_code": order["failure_code"],
        "quantity": order["quantity"], "created_at": order["created_at"],
        "refunded_at": order["refunded_at"], "billing": billing,
        "account_email": order["account_email"], "country": order["country"],
        "paytr_refunds_enabled": ready,
        "last_refund": dict(history) if history else None,
        "can_reconcile": legacy and order["state"] == "success" and sandbox_grants_enabled(db),
    }


class RefundReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revokedUses: int | None = Field(default=None, ge=0, strict=True)
    refundedAmountMinor: int | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def require_partial_refund_amount(self):
        if (self.revokedUses is None) != (self.refundedAmountMinor is None):
            raise ValueError("Partial refund amount and number of uses must be supplied together.")
        return self


@router.post("/admin/orders/{order_id}/refund", dependencies=[Depends(require_payment_admin)])
def admin_reconcile_refund(order_id: UUID, review: RefundReview, db: Session = Depends(get_db)):
    return reconcile_refund(db, order_id, partial_revoked_uses=review.revokedUses,
                            expected_refunded_amount_minor=review.refundedAmountMinor)
