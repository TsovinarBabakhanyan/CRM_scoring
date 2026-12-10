"""Stripe subscriptions and license delivery for the seller storefront.

Starter is free (no plan). Pro and Advanced each bill monthly or annually.
Checkout happens on Stripe's hosted page: POST /checkout creates a checkout
session for the chosen plan and returns its URL; after paying, the buyer is
sent back -- to the app (/?checkout=<session id>) or the website's
thank-you.html -- which calls GET /session/<id> to confirm the payment and
get the license key. Card details never touch our servers. A fresh key is
issued for every paid billing period (via the webhook), each one valid a
little past the next billing date -- so a cancelled subscription simply
stops getting fresh keys.

The Stripe calls themselves live in services/stripe_billing.py, which hands
back plain checkout-session and subscription dicts; its webhook events are
translated into the few events _handle_event acts on.
"""

import json
import re
import secrets
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as PathParam
from loguru import logger
from pydantic import BaseModel, EmailStr
from starlette.concurrency import run_in_threadpool

from .. import config as _config
from .. import storage
from ..auth import get_current_tenant, get_optional_tenant
from ..config import (
    APP_BASE_URL,
    ARCA_GATEWAY_URL,
    ARCA_MODE,
    ARCA_PASSWORD,
    ARCA_USERNAME,
    BILLING_CURRENCY,
    HOSTED_MODE,
    LICENSE_PRIVATE_KEY,
    LICENSE_VALIDITY_DAYS_ANNUAL,
    LICENSE_VALIDITY_DAYS_MONTHLY,
    PRICE_ADVANCED_ANNUAL,
    PRICE_ADVANCED_MONTHLY,
    PRICE_PRO_ANNUAL,
    POLAR_ACCESS_TOKEN,
    POLAR_PRODUCT_ADVANCED_ANNUAL,
    POLAR_PRODUCT_ADVANCED_MONTHLY,
    POLAR_PRODUCT_PRO_ANNUAL,
    POLAR_PRODUCT_PRO_MONTHLY,
    POLAR_SERVER,
    POLAR_WEBHOOK_SECRET,
    PRICE_PRO_MONTHLY,
    RATE_LIMIT_AUTH,
    STOREFRONT_URL,
    STRIPE_SECRET_KEY,
    STRIPE_WEBHOOK_SECRET,
)
from ..middleware import limiter
from ..services import telegram_bot
from ..services.license_email import send_license_email
from ..i18n import request_lang
from ..services.arca_billing import ArcaBilling, order_created_at
from ..services.polar_billing import PolarBilling
from ..services.stripe_billing import BillingError, StripeBilling

_LICENSING_DIR = Path(__file__).resolve().parents[3] / "licensing"
sys.path.insert(0, str(_LICENSING_DIR))
from issue_license import issue_license  # noqa: E402

router = APIRouter(prefix="/api/billing", tags=["billing"])
_ISSUED_LICENSES_LOG = _LICENSING_DIR / "issued_licenses.jsonl"
# The buyer's return from checkout and the webhooks can both try to fulfil
# the same billing period at nearly the same moment -- serialise the
# check-then-issue so one payment never produces two keys.
_fulfil_lock = threading.Lock()

Tier = Literal["pro", "advanced"]
Interval = Literal["monthly", "annual"]
_PRODUCT_NAMES = {"pro": "CRM Scoring Pro", "advanced": "CRM Scoring Advanced"}
_INTERVALS = {"monthly": "month", "annual": "year"}


def _polar_configured() -> bool:
    return bool(POLAR_ACCESS_TOKEN)


def _configured() -> bool:
    return _polar_configured() or bool(STRIPE_SECRET_KEY)


def _polar() -> PolarBilling:
    return PolarBilling(
        POLAR_ACCESS_TOKEN,
        POLAR_SERVER,
        {
            ("pro", "monthly"): POLAR_PRODUCT_PRO_MONTHLY,
            ("pro", "annual"): POLAR_PRODUCT_PRO_ANNUAL,
            ("advanced", "monthly"): POLAR_PRODUCT_ADVANCED_MONTHLY,
            ("advanced", "annual"): POLAR_PRODUCT_ADVANCED_ANNUAL,
        },
    )


def _api() -> StripeBilling | PolarBilling:
    """The card checkout provider: Polar when it's set up, else Stripe."""
    if not _configured():
        raise HTTPException(status_code=503, detail="Checkout isn't configured on this deployment.")
    return _polar() if _polar_configured() else StripeBilling(STRIPE_SECRET_KEY)


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _is_polar_id(object_id: str) -> bool:
    # Polar ids are UUIDs; Stripe's start with sub_ / cs_.
    return bool(_UUID.match(object_id or ""))


def _api_for(object_id: str) -> StripeBilling | PolarBilling:
    """The provider that owns this subscription or checkout, so Stripe
    subscriptions started before Polar was switched on still cancel there."""
    if _is_polar_id(object_id):
        if not _polar_configured():
            raise HTTPException(status_code=503, detail="Checkout isn't configured on this deployment.")
        return _polar()
    if not _polar_configured():
        return _api()
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Checkout isn't configured on this deployment.")
    return StripeBilling(STRIPE_SECRET_KEY)


def _environment() -> str:
    if _polar_configured():
        return "live" if POLAR_SERVER != "sandbox" else "test"
    return "live" if STRIPE_SECRET_KEY.startswith(("sk_live_", "rk_live_")) else "test"


def _bank_configured() -> bool:
    return bool(ARCA_USERNAME and ARCA_PASSWORD)


def _bank() -> ArcaBilling:
    if not _bank_configured():
        raise HTTPException(status_code=503, detail="Card payments aren't configured on this deployment.")
    return ArcaBilling(ARCA_USERNAME, ARCA_PASSWORD, ARCA_MODE, ARCA_GATEWAY_URL)


def _is_legacy_paypal(subscription_id: str) -> bool:
    # PayPal is no longer offered, but subscriptions started through it
    # before (ids like I-ABC123...; Stripe's start with sub_) may remain.
    return subscription_id.startswith("I-")


def _call(what: str, fn, *args, **kwargs):
    """Runs a Stripe or bank gateway call, turning its errors into HTTP ones: 404 stays 404,
    anything else is a 502 so callers never carry on as if it had worked."""
    try:
        return fn(*args, **kwargs)
    except BillingError as exc:
        if exc.status == 404:
            raise HTTPException(status_code=404, detail=f"{what.capitalize()} not found.")
        logger.warning("Billing: couldn't {}: {}", what, exc)
        raise HTTPException(status_code=502, detail="Couldn't connect to the payment service.")


def _prices() -> dict[tuple[str, str], str]:
    return {
        ("pro", "monthly"): PRICE_PRO_MONTHLY,
        ("pro", "annual"): PRICE_PRO_ANNUAL,
        ("advanced", "monthly"): PRICE_ADVANCED_MONTHLY,
        ("advanced", "annual"): PRICE_ADVANCED_ANNUAL,
    }


def _amount_cents(tier: str, interval: str) -> int:
    return int(Decimal(_prices()[(tier, interval)]) * 100)


def _validity_days(interval: str) -> int:
    return LICENSE_VALIDITY_DAYS_ANNUAL if interval == "annual" else LICENSE_VALIDITY_DAYS_MONTHLY


def _issued_record(transaction_id: str) -> dict | None:
    if not _ISSUED_LICENSES_LOG.exists():
        return None
    with _ISSUED_LICENSES_LOG.open() as log:
        for line in log:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("transaction_id") == transaction_id:
                return record
    return None


def _issue_and_deliver(email: str, interval: str, tier: str, transaction_id: str) -> str:
    if not LICENSE_PRIVATE_KEY:
        logger.error("Payment received for {} but LICENSE_PRIVATE_KEY isn't set.", email)
        raise HTTPException(status_code=500, detail="License signing key not configured on this deployment.")

    license_key = issue_license(
        email,
        plan=interval,
        private_key_b64=LICENSE_PRIVATE_KEY,
        days=_validity_days(interval),
        tier=tier,
    )
    _ISSUED_LICENSES_LOG.parent.mkdir(parents=True, exist_ok=True)
    with _ISSUED_LICENSES_LOG.open("a") as log:
        log.write(
            json.dumps(
                {
                    "email": email,
                    "license_key": license_key,
                    "issued_at": time.time(),
                    "transaction_id": transaction_id,
                }
            )
            + "\n"
        )
    emailed = "@" in email and send_license_email(email, license_key, interval)
    telegram_bot.license_issued(email, tier, interval, transaction_id, license_key)
    logger.info(
        "Issued license for {} ({}){}",
        email,
        interval,
        "" if emailed else " — not emailed, see licensing/issued_licenses.jsonl",
    )
    return license_key


def _plan_of(subscription: dict) -> tuple[str, str] | None:
    """(tier, interval) of one of our subscriptions; None if it isn't ours."""
    metadata = subscription.get("metadata") or {}
    plan = (metadata.get("tier"), metadata.get("interval"))
    return plan if plan in _prices() else None


def _licensee(subscription: dict) -> str:
    """Who the key is issued to: the buyer's email, else the subscription id."""
    return subscription.get("customer_email") or f"Subscription {subscription['id']}"


def _fulfil(subscription: dict) -> dict:
    """Issue a key for the subscription's current billing period, at most once.

    A period is identified by (subscription id, period end): the buyer's
    return from checkout and the first payment.succeeded webhook share one,
    and each renewal moves the period end forward, so it gets a fresh key. A
    period that already has one comes back as "duplicate", with that key.
    """
    if subscription.get("status") != "active":
        raise HTTPException(status_code=409, detail="Subscription isn't active.")

    plan = _plan_of(subscription)
    if plan is None:
        logger.error("Subscription {} isn't for a CRM Scoring plan.", subscription.get("id"))
        raise HTTPException(status_code=400, detail="Subscription is for an unknown plan.")
    tier, interval = plan

    licensee = _licensee(subscription)
    transaction_id = f"{subscription['id']}@{subscription['current_period_end']}"
    with _fulfil_lock:
        record = _issued_record(transaction_id)
        if record is not None:
            status, license_key = "duplicate", record.get("license_key")
        else:
            status, license_key = "ok", _issue_and_deliver(licensee, interval, tier, transaction_id)
    return {"status": status, "email": licensee, "tier": tier, "plan": interval, "license_key": license_key}


def _activate_workspace(subscription: dict) -> bool:
    """Hosted deployment: puts the workspace that started this checkout on
    the plan it paid for. True if this subscription belongs to a workspace."""
    tenant_id = (subscription.get("metadata") or {}).get("tenant_id")
    plan = _plan_of(subscription)
    if not (HOSTED_MODE and tenant_id and plan):
        return False
    # Never re-upgrade a workspace whose subscription was since cancelled
    # (e.g. the buyer reloads the page they returned to).
    if subscription.get("status") == "active" and not subscription.get("cancel_at_period_end"):
        if storage.get_tenant_subscription_id(tenant_id) != subscription["id"]:
            storage.set_tenant_subscription(tenant_id, plan[0], subscription["id"])
            logger.info("Workspace {} upgraded to {} ({})", tenant_id, plan[0], subscription["id"])
    return True


class CheckoutRequest(BaseModel):
    interval: Interval
    tier: Tier = "pro"
    # Where the buyer started: the app (returns there) or the website (its thank-you page).
    source: Literal["app", "site"] = "app"


class BankCheckoutRequest(CheckoutRequest):
    # Where the license key is emailed; the bank's card page doesn't ask.
    email: EmailStr | None = None
    # Save the card and charge it automatically every period until cancelled.
    renew: bool = False


def _wallets_available() -> dict:
    from .wallets import amount_amd, available

    wallets = available()
    return {
        "idram_available": wallets["idram"],
        "telcell_available": wallets["telcell"],
        "prices_amd": {f"{t}_{i}": amount_amd(t, i) for t, i in _prices()} if any(wallets.values()) else None,
    }


@router.get("/config")
def billing_config():
    return {
        "checkout_available": _configured(),
        "bank_card_available": _bank_configured(),
        "bank_transfer_available": bool(_config.BANK_TRANSFER_DETAILS),
        **_wallets_available(),
        "currency": BILLING_CURRENCY,
        "environment": _environment(),
        "price_monthly": PRICE_PRO_MONTHLY or None,
        "price_annual": PRICE_PRO_ANNUAL or None,
        "price_advanced_monthly": PRICE_ADVANCED_MONTHLY or None,
        "price_advanced_annual": PRICE_ADVANCED_ANNUAL or None,
    }


@router.post("/checkout")
@limiter.limit(RATE_LIMIT_AUTH)
def checkout(
    request: Request,
    payload: CheckoutRequest,
    tenant: storage.Tenant | None = Depends(get_optional_tenant),
):
    """Starts a checkout for the plan; returns the payment page URL.

    On the hosted deployment, subscribing from inside a workspace also
    upgrades that workspace once paid (until the subscription ends -- see
    the webhook).
    """
    metadata = {"tier": payload.tier, "interval": payload.interval}
    workspace = HOSTED_MODE and tenant is not None and tenant.id != storage.DEFAULT_TENANT_ID
    if workspace:
        metadata["tenant_id"] = tenant.id

    if payload.source == "site":
        success_url = f"{STOREFRONT_URL.rstrip('/')}/thank-you.html?session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{STOREFRONT_URL.rstrip('/')}/#pricing"
    else:
        success_url = f"{APP_BASE_URL.rstrip('/')}/?checkout={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{APP_BASE_URL.rstrip('/')}/#plans"

    session = _call(
        "start checkout",
        _api().create_checkout,
        amount=_amount_cents(payload.tier, payload.interval),
        currency=BILLING_CURRENCY,
        description=f"{_PRODUCT_NAMES[payload.tier]} ({payload.interval})",
        mode="subscription",
        interval=_INTERVALS[payload.interval],
        customer_email=tenant.email if workspace and tenant.email else None,
        metadata=metadata,
        success_url=success_url,
        cancel_url=cancel_url,
    )
    return {"url": session["url"], "session_id": session["id"]}


@router.get("/session/{session_id}")
@limiter.limit(RATE_LIMIT_AUTH)
def checkout_session(
    request: Request,
    session_id: str = PathParam(max_length=255, pattern=r"^(cs_[A-Za-z0-9_]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"),
):
    """Confirms a finished checkout and returns its license key.

    Called by the page the buyer is sent back to. Only the buyer has the
    session id, so a reload shows the same key again instead of a new one.
    Stripe session ids start with cs_; Polar checkout ids are UUIDs.
    """
    api = _api_for(session_id)
    session = _call("look up the checkout session", api.get_checkout, session_id)
    if session.get("mode") != "subscription" or session.get("status") != "complete" or not session.get("subscription_id"):
        raise HTTPException(status_code=409, detail="This payment isn't complete yet.")

    subscription = _call("look up the subscription", api.get_subscription, session["subscription_id"])
    upgraded = _activate_workspace(subscription)
    result = _fulfil(subscription)
    if result["status"] == "duplicate" and result["license_key"]:
        result["status"] = "ok"
    return {**result, "workspace_upgraded": upgraded}


def cancel_subscription(subscription_id: str, *, immediately: bool = False) -> dict | None:
    """Stops future charges on a subscription -- at the end of the paid
    period, or right away (e.g. the account is being deleted). Returns the
    subscription (None if Stripe no longer has it); raises 502 if it couldn't
    be cancelled, so callers never go on as if billing had stopped when it hasn't."""
    if subscription_id.startswith("bank-sub:"):
        return cancel_bank_subscription(subscription_id, immediately=immediately)
    if _is_legacy_paypal(subscription_id):
        # PayPal was removed: it can only be cancelled in the PayPal account.
        logger.warning(
            "Subscription {} was paid through PayPal, which is no longer connected -- "
            "cancel it in the PayPal dashboard (Pay & Get Paid -> Subscriptions).",
            subscription_id,
        )
        return None
    try:
        return _api_for(subscription_id).cancel_subscription(subscription_id, at_period_end=not immediately)
    except BillingError as exc:
        if exc.status == 404:
            return None
        logger.warning("Couldn't cancel {}: {}", subscription_id, exc)
        raise HTTPException(status_code=502, detail="Couldn't connect to the payment service.")


@router.post("/subscription/cancel")
def cancel_workspace_subscription(tenant: storage.Tenant = Depends(get_current_tenant)):
    """Self-serve cancel for a hosted workspace. Stops future charges; the
    workspace keeps its plan until the end of the period already paid for."""
    subscription_id = storage.get_tenant_subscription_id(tenant.id)
    if not subscription_id:
        raise HTTPException(status_code=404, detail="This workspace has no active subscription.")
    subscription = cancel_subscription(subscription_id)

    access_until = subscription["current_period_end"] if subscription is not None else None
    storage.end_tenant_subscription(subscription_id, access_until)
    logger.info("Workspace {} cancelled {} (access until {})", tenant.id, subscription_id, access_until)
    return {"status": "cancelled", "access_until": access_until}


@router.post("/bank/checkout")
@limiter.limit(RATE_LIMIT_AUTH)
def bank_checkout(
    request: Request,
    payload: BankCheckoutRequest,
    tenant: storage.Tenant | None = Depends(get_optional_tenant),
):
    """Starts a card payment through the bank's ArCa gateway for one month
    or one year of the plan; returns the bank's card page URL. The gateway
    sends the buyer back with ?orderId=..., and the page they land on
    confirms it through /bank/order/<id>."""
    metadata = {"tier": payload.tier, "interval": payload.interval}
    workspace = HOSTED_MODE and tenant is not None and tenant.id != storage.DEFAULT_TENANT_ID
    if workspace:
        metadata["tenant_id"] = tenant.id
    if payload.source == "site":
        return_url = f"{STOREFRONT_URL.rstrip('/')}/thank-you.html?bank=1"
        fail_url = f"{STOREFRONT_URL.rstrip('/')}/?payment=failed#pricing"
    else:
        return_url = f"{APP_BASE_URL.rstrip('/')}/?bank=1"
        fail_url = f"{APP_BASE_URL.rstrip('/')}/?payment=failed#plans"
    email = str(payload.email) if payload.email else (tenant.email if workspace and tenant.email else None)
    client_id = None
    if payload.renew:
        # The gateway saves the card under this id, for the renewals.
        client_id = f"crm-{secrets.token_hex(12)}"
        metadata["renew"] = "1"
    started = _call(
        "start card payment",
        _bank().create_order,
        amount=_amount_cents(payload.tier, payload.interval),
        currency=BILLING_CURRENCY,
        description=f"{_PRODUCT_NAMES[payload.tier]} ({payload.interval})",
        metadata=metadata,
        return_url=return_url,
        fail_url=fail_url,
        email=email,
        lang=request_lang(request),
        client_id=client_id,
    )
    return {"url": started["url"], "order_id": started["id"]}


def _fulfil_one_off(order_id: str, paid: bool, amount: int | None, started: int | None,
                    metadata: dict, email: str | None, renewing_id: str | None = None) -> dict:
    """A one-off bank card payment for one
    period of a plan: returns its license key, or upgrades the workspace
    until the paid period ends. Nothing renews, so there's nothing to
    cancel. A reload shows the same key again."""
    if not paid:
        raise HTTPException(status_code=409, detail="This payment isn't complete yet.")
    interval = metadata.get("interval")
    if started is None or interval not in _INTERVALS:
        raise HTTPException(status_code=400, detail="This order isn't for a CRM Scoring plan.")
    subscription = {
        "id": order_id,
        "status": "active",
        "customer_email": email or None,
        "metadata": {k: v for k, v in metadata.items() if k in ("tier", "interval", "tenant_id")},
        "current_period_end": started + _validity_days(interval) * 86400,
        "cancel_at_period_end": True,
    }
    # Check the amount too, so an order made some other way for less can't
    # unlock a plan.
    plan = _plan_of(subscription)
    if plan is None or amount != _amount_cents(*plan):
        logger.error("Order {} doesn't match a CRM Scoring price.", order_id)
        raise HTTPException(status_code=400, detail="This order isn't for a CRM Scoring plan.")

    tenant_id = subscription["metadata"].get("tenant_id")
    upgraded = bool(HOSTED_MODE and tenant_id)
    if upgraded and renewing_id:
        # Renews automatically: the workspace keeps the plan, and the
        # subscription stays on it so it can be cancelled from the app.
        storage.set_tenant_subscription(tenant_id, plan[0], renewing_id)
    elif upgraded:
        # The workspace gets the plan until the paid period ends, with no
        # subscription left on it to cancel. Re-running this (a reload)
        # just sets the same end date again.
        storage.set_tenant_subscription(tenant_id, plan[0], subscription["id"])
        storage.end_tenant_subscription(subscription["id"], subscription["current_period_end"])
    result = _fulfil(subscription)
    if result["status"] == "duplicate" and result["license_key"]:
        result["status"] = "ok"
    return {**result, "workspace_upgraded": upgraded}


@router.get("/bank/order/{order_id}")
@limiter.limit(RATE_LIMIT_AUTH)
def bank_order(request: Request, order_id: str = PathParam(max_length=64, pattern=r"^[A-Za-z0-9-]+$")):
    """Confirms a bank card payment and returns its license key (or that
    the workspace was upgraded). If the buyer chose automatic renewal and
    the bank saved the card, this also starts the renewals; the response
    then carries the subscription id, which is what cancels them."""
    order = _call("look up the card payment", _bank().get_order, order_id)
    metadata = order["metadata"]
    started = order_created_at(order["order_number"])
    renewing = None
    if order["paid"] and metadata.get("renew") and started is not None and metadata.get("interval") in _INTERVALS:
        if order.get("binding_id") and order.get("client_id"):
            renewing = storage.create_bank_subscription(
                first_order_id=order["id"],
                tenant_id=metadata.get("tenant_id") if HOSTED_MODE else None,
                email=metadata.get("email") or None,
                tier=metadata.get("tier") or "pro",
                interval=metadata["interval"],
                client_id=order["client_id"],
                binding_id=order["binding_id"],
                period_end=started + _period_days(metadata["interval"]) * 86400,
            )
        else:
            logger.warning(
                "Order {} asked for automatic renewal but the bank didn't save the card -- "
                "ask the bank to switch on bindings (recurring payments). Treated as a one-off payment.",
                order_id,
            )
    result = _fulfil_one_off(
        f"bank:{order['id']}", order["paid"], order.get("amount"),
        started, metadata, metadata.get("email"),
        renewing_id=renewing["id"] if renewing and renewing["status"] == "active" else None,
    )
    if renewing:
        result = {**result, "renews": renewing["status"] == "active", "subscription_id": renewing["id"],
                  "renews_at": renewing["period_end"]}
    return result


def _period_days(interval: str) -> int:
    """Length of a paid period (the key itself stays valid a little longer)."""
    return 365 if interval == "annual" else 30


def cancel_bank_subscription(sub_id: str, *, immediately: bool = False) -> dict | None:
    """Stops renewals of a bank card subscription and deletes the saved
    card. Access runs to the end of the paid period (or ends now)."""
    sub = storage.get_bank_subscription(sub_id)
    if sub is None:
        return None
    if sub["status"] == "active":
        try:
            _bank().unbind(sub["binding_id"])
        except (BillingError, HTTPException) as exc:
            # Never keep charging: renewals stop either way (status below).
            logger.warning("Couldn't delete the saved card of {}: {}", sub_id, exc)
    status = "ended" if immediately else "cancelled"
    if sub["status"] != "ended":
        storage.update_bank_subscription(sub_id, status=status)
    logger.info("Bank subscription {} {} (paid until {})", sub_id, status, sub["period_end"])
    return {"id": sub_id, "status": status, "current_period_end": sub["period_end"],
            "cancel_at_period_end": True}


@router.post("/bank/subscription/{sub_id}/cancel")
@limiter.limit(RATE_LIMIT_AUTH)
def cancel_bank_subscription_by_link(
    request: Request, sub_id: str = PathParam(max_length=64, pattern=r"^bank-sub:[A-Za-z0-9_-]+$"),
):
    """Self-serve cancel for a license-key buyer. The subscription id is a
    long random secret only the buyer was given (thank-you page), so it
    works like a private cancel link. A hosted workspace that it upgraded
    keeps its plan until the paid period ends."""
    sub = storage.get_bank_subscription(sub_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    cancelled = cancel_bank_subscription(sub_id)
    if sub["tenant_id"]:
        storage.end_tenant_subscription(sub_id, sub["period_end"])
    return {"status": "cancelled", "access_until": cancelled["current_period_end"]}


# A failed renewal is retried once a day; after this many it ends.
_RENEWAL_ATTEMPTS = 3


def renew_due_bank_subscriptions(now: float | None = None) -> dict:
    """Charges the saved card of every bank subscription whose period has
    ended (run every hour by app.main). Paid: the next period starts, a
    fresh license key is issued (and emailed) or the workspace keeps its
    plan. Declined: retried daily; after the last try the plan ends.
    Cancelled subscriptions just end when their period is over."""
    if not _bank_configured():
        return {"renewed": 0, "failed": 0, "ended": 0}
    now = time.time() if now is None else now
    counts = {"renewed": 0, "failed": 0, "ended": 0}
    for sub in storage.due_bank_subscriptions(now):
        if not storage.claim_bank_subscription(sub["id"], now, now + 3600):
            continue
        if sub["status"] == "cancelled":
            storage.update_bank_subscription(sub["id"], status="ended")
            if sub["tenant_id"]:
                storage.end_tenant_subscription(sub["id"], None)
            counts["ended"] += 1
            continue
        try:
            outcome = _renew_one(sub, now)
        except Exception as exc:  # noqa: BLE001 - one bad subscription mustn't stop the rest
            logger.exception("Renewal of {} crashed: {}", sub["id"], exc)
            outcome = "failed"
        counts[outcome] += 1
    if any(counts.values()):
        logger.info("Bank renewals: {}", counts)
    return counts


def _renew_one(sub: dict, now: float) -> str:
    tier, interval = sub["tier"], sub["billing_interval"]
    metadata = {"tier": tier, "interval": interval, "renewal_of": sub["id"]}
    try:
        order = _bank().charge_binding(
            binding_id=sub["binding_id"],
            client_id=sub["client_id"],
            amount=_amount_cents(tier, interval),
            currency=BILLING_CURRENCY,
            description=f"{_PRODUCT_NAMES[tier]} ({interval}, renewal)",
            metadata=metadata,
            return_url=f"{APP_BASE_URL.rstrip('/')}/",
        )
        paid = bool(order.get("paid"))
        reason = order.get("error") or ""
    except BillingError as exc:
        paid, reason = False, str(exc)

    if not paid:
        failures = sub["failures"] + 1
        if failures >= _RENEWAL_ATTEMPTS:
            logger.warning("Renewal of {} declined {} times ({}); ending it.", sub["id"], failures, reason)
            storage.update_bank_subscription(sub["id"], status="ended", failures=failures)
            if sub["tenant_id"]:
                storage.end_tenant_subscription(sub["id"], None)
            try:
                _bank().unbind(sub["binding_id"])
            except BillingError:
                pass
            return "ended"
        logger.warning("Renewal of {} declined ({}); retrying tomorrow.", sub["id"], reason)
        storage.update_bank_subscription(sub["id"], failures=failures, next_attempt=now + 86400)
        return "failed"

    period_end = max(sub["period_end"], now) + _period_days(interval) * 86400
    storage.update_bank_subscription(sub["id"], period_end=period_end, next_attempt=period_end, failures=0)
    _fulfil({
        "id": sub["id"],
        "status": "active",
        "customer_email": sub["email"],
        "metadata": {"tier": tier, "interval": interval},
        "current_period_end": int(period_end),
    })
    if sub["tenant_id"]:
        storage.set_tenant_subscription(sub["tenant_id"], tier, sub["id"])
    logger.info("Renewed {} until {}", sub["id"], int(period_end))
    return "renewed"


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Renewals and cancellations, plus a fallback if the buyer never made it
    back from checkout. In the Stripe Dashboard (Developers -> Webhooks)
    add https://<backend>/api/billing/stripe/webhook for
    checkout.session.completed, invoice.paid, customer.subscription.updated
    and customer.subscription.deleted, and set its signing secret as
    STRIPE_WEBHOOK_SECRET.
    """
    payload = await request.body()
    signature = request.headers.get("stripe-signature")
    if not signature:
        raise HTTPException(status_code=400, detail="Missing webhook signature.")
    # Re-reading the subscription is a blocking Stripe call -- keep it off the event loop.
    return await run_in_threadpool(_handle_stripe_webhook, payload, signature)


def _parse_stripe_webhook(payload: bytes, signature: str):
    if not (STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET):
        raise HTTPException(status_code=503, detail="Webhooks aren't configured on this deployment.")
    try:
        return StripeBilling.parse_webhook(payload, signature, STRIPE_WEBHOOK_SECRET)
    except Exception:  # ValueError or stripe.SignatureVerificationError
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")


def _handle_stripe_webhook(payload: bytes, signature: str) -> dict:
    event = _parse_stripe_webhook(payload, signature)
    translated = _call("handle the webhook", _translate, event)
    if translated is None:
        logger.info("Stripe {} ignored", event["type"])
        return {"status": "ignored"}
    return _handle_event(translated)


def _translate(event) -> dict | None:
    return StripeBilling(STRIPE_SECRET_KEY).translate_event(event)


@router.post("/polar/webhook")
async def polar_webhook(request: Request):
    """Polar's equivalent of the Stripe webhook: first payments (a fallback
    if the buyer never made it back from checkout), renewals and
    cancellations. In Polar (Settings -> Webhooks) add
    https://<backend>/api/billing/polar/webhook, format Raw, with the events
    order.paid, subscription.active, subscription.updated,
    subscription.canceled, subscription.uncanceled and subscription.revoked,
    and set its secret as POLAR_WEBHOOK_SECRET.
    """
    payload = await request.body()
    if not request.headers.get("webhook-signature"):
        raise HTTPException(status_code=400, detail="Missing webhook signature.")
    headers = dict(request.headers)
    # Re-reading the subscription is a blocking Polar call -- keep it off the event loop.
    return await run_in_threadpool(_handle_polar_webhook, payload, headers)


def _parse_polar_webhook(payload: bytes, headers: dict) -> dict:
    if not (POLAR_ACCESS_TOKEN and POLAR_WEBHOOK_SECRET):
        raise HTTPException(status_code=503, detail="Webhooks aren't configured on this deployment.")
    try:
        return PolarBilling.parse_webhook(payload, headers, POLAR_WEBHOOK_SECRET)
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid webhook signature.")


def _handle_polar_webhook(payload: bytes, headers: dict) -> dict:
    event = _parse_polar_webhook(payload, headers)
    translated = _call("handle the webhook", _polar().translate_event, event)
    if translated is None:
        logger.info("Polar {} ignored", event.get("type"))
        return {"status": "ignored"}
    return _handle_event(translated)


def _handle_event(event: dict) -> dict:
    """A verified Stripe or Polar event, translated by services/stripe_billing.py
    or services/polar_billing.py."""
    kind = event["type"]
    obj = event["data"]["object"]

    if kind == "subscription.canceled":
        storage.end_tenant_subscription(obj["id"], None)
        logger.info("Subscription {} ended", obj["id"])
        return {"status": "ok"}
    if kind == "subscription.updated":
        # A hosted workspace keeps its plan until the paid period ends if it
        # was cancelled early, then drops to Starter; a self-hosted buyer's
        # last key just runs out, since no renewal will issue a new one.
        if obj.get("cancel_at_period_end"):
            storage.end_tenant_subscription(obj["id"], obj["current_period_end"])
        return {"status": "ok"}
    if kind != "payment.succeeded" or not obj.get("subscription"):
        # Failed payments, one-off payments etc.: nothing to do.
        logger.info("Billing event {} ignored", kind)
        return {"status": "ignored"}

    # The first payment and every renewal: a fresh key for the new period.
    subscription = obj["subscription"]
    _activate_workspace(subscription)
    try:
        result = _fulfil(subscription)
    except HTTPException as exc:
        # 4xx here means the subscription itself is unusable -- acknowledge
        # it so Stripe stops retrying. 5xx propagate and it retries.
        if exc.status_code < 500:
            logger.warning("Billing event {} for {} not fulfilled: {}", kind, subscription.get("id"), exc.detail)
            return {"status": "rejected"}
        raise
    return {"status": result["status"]}
