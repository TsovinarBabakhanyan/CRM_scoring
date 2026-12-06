"""Pay by bank transfer, for buyers (usually companies) who'd rather pay an
invoice than use a card.

The website's "Pay by bank transfer" asks for the company and an email and
calls POST /api/billing/transfer/invoice, which records an invoice with a
reference number (CRM-XXXX-XXXX) and returns it together with the seller's
bank details (BANK_TRANSFER_DETAILS); docs/invoice.html shows it, ready to
print. The buyer pays from their own bank, quoting the reference.

Nothing tells us automatically that a transfer has arrived, so the seller
confirms it: docs/admin.html lists the invoices (behind ADMIN_TOKEN) and
"Mark as paid" issues the license key for one period of the plan and emails
it to the buyer -- the same key a card payment would get. Nothing renews by
itself; a new period is a new invoice.
"""

import hmac
import time
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi import Path as PathParam
from loguru import logger
from pydantic import BaseModel, EmailStr, Field

from .. import config, storage
from ..config import BILLING_CURRENCY, RATE_LIMIT_AUTH, STOREFRONT_URL
from ..middleware import limiter
from ..services import telegram_bot
from ..services.license_email import send_plain_email
from . import billing

router = APIRouter(prefix="/api/billing", tags=["billing"])

_REF = r"^CRM-[A-Z0-9]{4}-[A-Z0-9]{4}$"
# Short enough to refresh the admin page freely, far too slow to guess a token.
_ADMIN_RATE = "30/minute"


def _available() -> bool:
    return bool(config.BANK_TRANSFER_DETAILS)


def _invoice_url(transfer_id: str) -> str:
    return f"{STOREFRONT_URL.rstrip('/')}/invoice.html?ref={transfer_id}"


def _public(transfer: dict) -> dict:
    """What the buyer's invoice page shows."""
    return {
        "reference": transfer["id"],
        "company": transfer["company"],
        "email": transfer["email"],
        "tier": transfer["tier"],
        "interval": transfer["billing_interval"],
        "product": f"{billing._PRODUCT_NAMES[transfer['tier']]} ({transfer['billing_interval']})",
        "amount": transfer["amount"],
        "currency": transfer["currency"],
        "status": transfer["status"],
        "created_at": transfer["created_at"],
        "due_at": transfer["due_at"],
        "paid_at": transfer["paid_at"],
        "bank_details": config.BANK_TRANSFER_DETAILS,
        "seller": config.BANK_TRANSFER_SELLER,
        "invoice_url": _invoice_url(transfer["id"]),
    }


class InvoiceRequest(BaseModel):
    interval: billing.Interval
    tier: billing.Tier = "pro"
    company: str = Field(min_length=1, max_length=200)
    email: EmailStr


def issue_invoice(*, company: str, email: str, tier: str, interval: str) -> dict:
    """Records an invoice for one period of the plan and emails it to the buyer."""
    if not _available():
        raise HTTPException(status_code=503, detail="Bank transfer isn't offered on this deployment.")
    company = " ".join(company.split())
    if not company:
        raise HTTPException(status_code=422, detail="Enter the company name.")
    transfer = storage.create_bank_transfer(
        company=company,
        email=email,
        tier=tier,
        interval=interval,
        amount=billing._prices()[(tier, interval)],
        currency=BILLING_CURRENCY,
        due_at=time.time() + config.BANK_TRANSFER_DUE_DAYS * 86400,
    )
    invoice = _public(transfer)
    send_plain_email(
        invoice["email"],
        f"Invoice {invoice['reference']} — CRM Scoring",
        (
            f"Thanks for choosing {invoice['product']}.\n\n"
            f"Amount: {invoice['amount']} {invoice['currency']}\n"
            f"Reference (write it in the payment details): {invoice['reference']}\n\n"
            f"Pay to:\n{invoice['bank_details']}\n\n"
            f"Invoice: {invoice['invoice_url']}\n\n"
            "Your license key is emailed as soon as the transfer arrives."
        ),
    )
    logger.info("Bank transfer invoice {} for {} ({})", transfer["id"], company, invoice["product"])
    telegram_bot.invoice_created(invoice)
    return invoice


@router.post("/transfer/invoice")
@limiter.limit(RATE_LIMIT_AUTH)
def create_invoice(request: Request, payload: InvoiceRequest):
    """Issues an invoice for one period of the plan, to be paid by bank transfer."""
    return issue_invoice(company=payload.company, email=str(payload.email), tier=payload.tier, interval=payload.interval)


@router.get("/transfer/invoice/{transfer_id}")
@limiter.limit(_ADMIN_RATE)
def get_invoice(request: Request, transfer_id: str = PathParam(pattern=_REF)):
    transfer = storage.get_bank_transfer(transfer_id)
    if transfer is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    return _public(transfer)


def require_admin(x_admin_token: str = Header(default="")) -> None:
    expected = config.ADMIN_TOKEN
    if len(expected) < 20:
        raise HTTPException(status_code=503, detail="Set ADMIN_TOKEN (20+ characters) to use the admin page.")
    if not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Wrong admin password.")


@router.get("/admin/transfers", dependencies=[Depends(require_admin)])
@limiter.limit(_ADMIN_RATE)
def list_transfers(request: Request):
    return {"transfers": [_public(t) for t in storage.list_bank_transfers()]}


def confirm_transfer(transfer_id: str) -> dict:
    """The money has arrived: issue the license key and email it to the buyer.
    Confirming again shows the same key."""
    transfer = storage.get_bank_transfer(transfer_id)
    if transfer is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    if transfer["status"] == "cancelled":
        raise HTTPException(status_code=409, detail="This invoice was cancelled.")
    if transfer["status"] == "pending":
        storage.set_bank_transfer_status(transfer_id, "paid")
        transfer = storage.get_bank_transfer(transfer_id)
    # _fulfil issues at most one key per id, so pressing twice shows the same key.
    result = billing._fulfil({
        "id": f"transfer:{transfer_id}",
        "status": "active",
        "customer_email": transfer["email"],
        "metadata": {"tier": transfer["tier"], "interval": transfer["billing_interval"]},
        "current_period_end": int(transfer["paid_at"]) + billing._validity_days(transfer["billing_interval"]) * 86400,
    })
    logger.info("Bank transfer {} marked paid; key sent to {}", transfer_id, transfer["email"])
    return {**_public(transfer), "license_key": result["license_key"]}


def cancel_transfer(transfer_id: str) -> dict:
    if not storage.set_bank_transfer_status(transfer_id, "cancelled"):
        transfer = storage.get_bank_transfer(transfer_id)
        if transfer is None:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        raise HTTPException(status_code=409, detail=f"This invoice is already {transfer['status']}.")
    return _public(storage.get_bank_transfer(transfer_id))


@router.post("/admin/transfers/{transfer_id}/paid", dependencies=[Depends(require_admin)])
@limiter.limit(_ADMIN_RATE)
def mark_paid(request: Request, transfer_id: str = PathParam(pattern=_REF)):
    return confirm_transfer(transfer_id)


@router.post("/admin/transfers/{transfer_id}/cancel", dependencies=[Depends(require_admin)])
@limiter.limit(_ADMIN_RATE)
def cancel_invoice(request: Request, transfer_id: str = PathParam(pattern=_REF)):
    """An invoice that will never be paid (the buyer changed their mind)."""
    return cancel_transfer(transfer_id)
