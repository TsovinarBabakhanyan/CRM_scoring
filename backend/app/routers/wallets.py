"""Pay with Idram or Telcell Wallet, the Armenian e-wallets -- in AMD, one
payment for one period of the plan (nothing renews by itself).

POST /wallet/checkout records the order and returns the wallet's payment
form; the website posts it, so the buyer pays on the wallet's own page. The
wallet then calls /wallet/<idram|telcell>/result (signed; see
services/wallets.py), which marks the order paid and issues the license key
-- emailed, and shown on thank-you.html via GET /wallet/order/<id>.
"""

import math
import time
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import PlainTextResponse
from loguru import logger
from pydantic import BaseModel, EmailStr

from .. import config, storage
from ..config import RATE_LIMIT_AUTH
from ..i18n import request_lang
from ..middleware import limiter
from ..services import wallets
from . import billing

router = APIRouter(prefix="/api/billing/wallet", tags=["billing"])

Provider = Literal["idram", "telcell"]
_ORDER_ID = r"^W[0-9A-F]{20}$"


def available() -> dict[str, bool]:
    return {
        "idram": bool(config.IDRAM_ACCOUNT and config.IDRAM_SECRET_KEY) and _amd_price_ok(),
        "telcell": bool(config.TELCELL_SHOP_ID and config.TELCELL_SHOP_KEY) and _amd_price_ok(),
    }


def _amd_price_ok() -> bool:
    try:
        return amount_amd("pro", "monthly") > 0
    except Exception:  # noqa: BLE001 - a bad AMD_PER_USD just switches wallets off
        return False


def amount_amd(tier: str, interval: str) -> int:
    """The plan's price in dram: as is if billing is in AMD, else converted
    at AMD_PER_USD and rounded up to the next 100 AMD."""
    price = Decimal(billing._prices()[(tier, interval)])
    if config.BILLING_CURRENCY.upper() == "AMD":
        return int(price)
    return int(math.ceil(price * Decimal(config.AMD_PER_USD) / 100) * 100)


class WalletCheckoutRequest(BaseModel):
    provider: Provider
    interval: billing.Interval
    tier: billing.Tier = "pro"
    email: EmailStr


@router.post("/checkout")
@limiter.limit(RATE_LIMIT_AUTH)
def wallet_checkout(request: Request, payload: WalletCheckoutRequest):
    """Records the order; returns the form the website posts to the wallet."""
    if not available()[payload.provider]:
        raise HTTPException(status_code=503, detail=f"{payload.provider.capitalize()} isn't set up on this deployment.")
    amount = amount_amd(payload.tier, payload.interval)
    order = storage.create_wallet_order(
        provider=payload.provider, email=str(payload.email), tier=payload.tier,
        interval=payload.interval, amount_amd=amount,
    )
    form = _payment_form(order, request_lang(request))
    return {"order_id": order["id"], "amount_amd": amount, **form}


def _payment_form(order: dict, lang: str) -> dict:
    description = f"{billing._PRODUCT_NAMES[order['tier']]} ({order['billing_interval']})"
    if order["provider"] == "idram":
        return wallets.idram_form(
            account=config.IDRAM_ACCOUNT, url=config.IDRAM_PAYMENT_URL, bill_no=order["id"],
            amount_amd=order["amount_amd"], description=description, email=order["email"], lang=lang,
        )
    return wallets.telcell_form(
        shop_id=config.TELCELL_SHOP_ID, shop_key=config.TELCELL_SHOP_KEY, url=config.TELCELL_PAYMENT_URL,
        order_id=order["id"], amount_amd=order["amount_amd"], description=description, lang=lang,
    )


@router.get("/order/{order_id}/form")
@limiter.limit("30/minute")
def wallet_order_form(request: Request, order_id: str = PathParam(pattern=_ORDER_ID)):
    """The payment form for an order started elsewhere (the Telegram bot's
    link opens pay.html, which posts this)."""
    order = storage.get_wallet_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    if order["status"] != "pending":
        raise HTTPException(status_code=409, detail="This order is already paid.")
    if not available()[order["provider"]]:
        raise HTTPException(status_code=503, detail=f"{order['provider'].capitalize()} isn't set up on this deployment.")
    return {"order_id": order["id"], "amount_amd": order["amount_amd"], **_payment_form(order, request_lang(request))}


def _fulfil(order: dict) -> dict:
    return billing._fulfil({
        "id": f"wallet:{order['id']}",
        "status": "active",
        "customer_email": order["email"],
        "metadata": {"tier": order["tier"], "interval": order["billing_interval"]},
        "current_period_end": int(order["paid_at"]) + billing._validity_days(order["billing_interval"]) * 86400,
    })


def _settle(order_id: str | None, provider: str, amount: float | None, provider_tx: str) -> bool:
    """Marks a pending order paid if it's this provider's and the amount is
    right, then issues and emails the key. True if the order is (now) paid."""
    order = storage.get_wallet_order(order_id) if order_id else None
    if order is None or order["provider"] != provider:
        logger.warning("{} result for unknown order {}", provider, order_id)
        return False
    if order["status"] == "paid":
        return True  # the wallet repeated its callback
    if amount is None or abs(amount - order["amount_amd"]) > 0.001:
        logger.error("{} paid {} for order {}, expected {} AMD", provider, amount, order_id, order["amount_amd"])
        return False
    if storage.mark_wallet_order_paid(order["id"], provider_tx):
        _fulfil(storage.get_wallet_order(order["id"]))
        logger.info("{} payment {} for order {} ({})", provider, provider_tx, order_id, order["email"])
    return True


def _ok(ok: bool) -> PlainTextResponse:
    return PlainTextResponse("OK" if ok else "ERROR", status_code=200 if ok else 400)


@router.post("/idram/result")
async def idram_result(request: Request):
    """Idram calls this twice: a pre-check (EDP_PRECHECK=YES -- may we take
    this payment?) and then the signed payment confirmation."""
    if not available()["idram"]:
        return _ok(False)
    form = {k: str(v) for k, v in (await request.form()).items()}
    if form.get("EDP_REC_ACCOUNT") != config.IDRAM_ACCOUNT:
        return _ok(False)
    if form.get("EDP_PRECHECK") == "YES":
        order = storage.get_wallet_order(form.get("EDP_BILL_NO", ""))
        amount = wallets.idram_amount(form)
        return _ok(bool(order and order["provider"] == "idram" and order["status"] == "pending"
                        and amount is not None and abs(amount - order["amount_amd"]) < 0.001))
    if not wallets.idram_checksum_ok(form, account=config.IDRAM_ACCOUNT, secret_key=config.IDRAM_SECRET_KEY):
        logger.warning("Idram result with a bad checksum for bill {}", form.get("EDP_BILL_NO"))
        return _ok(False)
    return _ok(_settle(form.get("EDP_BILL_NO"), "idram", wallets.idram_amount(form), form.get("EDP_TRANS_ID", "")))


@router.post("/telcell/result")
async def telcell_result(request: Request):
    """Telcell's signed notice that an invoice was paid."""
    if not available()["telcell"]:
        return _ok(False)
    form = {k: str(v) for k, v in (await request.form()).items()}
    if not wallets.telcell_checksum_ok(form, shop_key=config.TELCELL_SHOP_KEY):
        logger.warning("Telcell result with a bad checksum for invoice {}", form.get("invoice"))
        return _ok(False)
    if form.get("status", "").upper() != "PAID":
        return _ok(True)  # acknowledged; nothing to fulfil
    try:
        amount = float(form.get("sum", ""))
    except ValueError:
        amount = None
    return _ok(_settle(wallets.telcell_order_id(form), "telcell", amount, form.get("payment_id", "")))


@router.get("/order/{order_id}")
@limiter.limit("30/minute")
def wallet_order(request: Request, order_id: str = PathParam(pattern=_ORDER_ID)):
    """For thank-you.html: pending until the wallet's callback arrives, then the key."""
    order = storage.get_wallet_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    if order["status"] != "paid":
        return {"status": "pending", "provider": order["provider"]}
    result = _fulfil(order)
    return {**result, "status": "ok", "provider": order["provider"], "paid_at": order["paid_at"]}
