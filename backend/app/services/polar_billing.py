"""The Polar calls behind routers/billing.py.

Polar (polar.sh) is a merchant of record: it sells the subscription in its
own name, handles tax, and pays the seller out -- which is how a seller in
a country Stripe doesn't serve (Armenia) can take card payments.

Same shape as services/stripe_billing.py: checkout sessions and
subscriptions come back as plain dicts in the form billing.py works with,
errors are raised as BillingError (404 if Polar doesn't have it), and
webhook events are translated into the few events billing.py acts on.

Polar products have a fixed price, so each plan (tier x interval) is one
product, created in the Polar dashboard; their IDs are given in config.
The plan travels as checkout metadata, which Polar copies onto the
subscription. A subscription whose product doesn't match the plan in its
metadata is treated as unknown, so nothing bought some other way can
unlock a plan.
"""

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime

import requests

from .stripe_billing import BillingError

_BASE = {
    "production": "https://api.polar.sh",
    "sandbox": "https://sandbox-api.polar.sh",
}
# Polar states in which a subscription grants its plan and earns keys.
_ACTIVE = ("active", "trialing")
# States that mean it's over (no plan, no more keys).
_ENDED = ("canceled", "unpaid", "incomplete_expired", "revoked")
# Webhooks older (or newer) than this are refused, so a captured one can't be replayed.
_WEBHOOK_TOLERANCE = 5 * 60
_TIMEOUT = 20


def _epoch(value) -> int | None:
    """Polar's ISO 8601 timestamps (2026-01-01T00:00:00.000000Z) as epoch seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())


class PolarBilling:
    def __init__(self, access_token: str, server: str = "production", products: dict | None = None):
        self.access_token = access_token
        self.base = _BASE["sandbox" if server == "sandbox" else "production"]
        # {(tier, interval): product id}
        self.products = {k: v for k, v in (products or {}).items() if v}

    @property
    def live(self) -> bool:
        return self.base == _BASE["production"]

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            response = requests.request(
                method,
                f"{self.base}{path}",
                json=body,
                headers={"Authorization": f"Bearer {self.access_token}", "Accept": "application/json"},
                timeout=_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise BillingError(502, f"Polar unreachable: {exc}") from exc
        if response.status_code in (404, 410):
            raise BillingError(404, "Not found")
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text[:300]
            raise BillingError(400 if response.status_code < 500 else 502, f"Polar {response.status_code}: {detail}")
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    # --- Plans ---

    def _product_for(self, metadata: dict) -> str:
        product = self.products.get((metadata.get("tier"), metadata.get("interval")))
        if not product:
            raise BillingError(400, "No Polar product is set up for this plan (POLAR_PRODUCT_* settings).")
        return product

    def _plan_matches(self, subscription: dict) -> bool:
        metadata = subscription.get("metadata") or {}
        expected = self.products.get((metadata.get("tier"), metadata.get("interval")))
        return bool(expected) and subscription.get("product_id") == expected

    # --- Checkout and subscriptions ---

    def create_checkout(
        self,
        *,
        amount: int,
        description: str,
        success_url: str,
        cancel_url: str,
        currency: str = "USD",
        mode: str = "subscription",
        interval: str | None = None,
        customer_email: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> dict:
        """Same arguments as StripeBilling.create_checkout. The price is the
        Polar product's own; amount, currency and description are only
        there for the common interface."""
        if mode != "subscription":
            raise BillingError(400, "Only monthly or yearly subscriptions are sold through Polar.")
        metadata = {k: str(v) for k, v in (metadata or {}).items()}
        body = {
            "products": [self._product_for(metadata)],
            # billing.py writes Stripe's placeholder; Polar's is {CHECKOUT_ID}.
            "success_url": success_url.replace("{CHECKOUT_SESSION_ID}", "{CHECKOUT_ID}"),
            "return_url": cancel_url,
            "metadata": metadata,
        }
        if customer_email:
            body["customer_email"] = customer_email
        checkout = self._req("POST", "/v1/checkouts/", body)
        return {"id": checkout["id"], "url": checkout["url"]}

    def get_checkout(self, checkout_id: str) -> dict:
        checkout = self._req("GET", f"/v1/checkouts/{checkout_id}")
        paid = checkout.get("status") == "succeeded"
        return {
            "id": checkout["id"],
            "mode": "subscription",
            "status": "complete" if paid else checkout.get("status"),
            "subscription_id": checkout.get("subscription_id"),
            "customer_email": checkout.get("customer_email"),
        }

    def subscription_view(self, subscription: dict) -> dict:
        """A Polar subscription in the shape billing.py uses."""
        status = subscription.get("status")
        if subscription.get("ended_at") and status not in _ENDED:
            status = "canceled"
        customer = subscription.get("customer") or {}
        metadata = {k: str(v) for k, v in (subscription.get("metadata") or {}).items()}
        if not self._plan_matches(subscription):
            # Not bought through our checkout for this plan: no tier, so no plan.
            metadata.pop("tier", None)
            metadata.pop("interval", None)
        return {
            "id": subscription["id"],
            "object": "subscription",
            "status": "active" if status in _ACTIVE else status,
            "customer_email": customer.get("email") if isinstance(customer, dict) else None,
            "metadata": metadata,
            "current_period_end": _epoch(subscription.get("current_period_end")),
            "cancel_at_period_end": bool(subscription.get("cancel_at_period_end")),
        }

    def get_subscription(self, sub_id: str) -> dict:
        return self.subscription_view(self._req("GET", f"/v1/subscriptions/{sub_id}"))

    def cancel_subscription(self, sub_id: str, at_period_end: bool = True) -> dict:
        subscription = self._req("GET", f"/v1/subscriptions/{sub_id}")
        if subscription.get("status") not in _ENDED and not subscription.get("ended_at"):
            if not at_period_end:
                subscription = self._req("DELETE", f"/v1/subscriptions/{sub_id}") or {**subscription, "status": "canceled"}
            elif not subscription.get("cancel_at_period_end"):
                subscription = self._req("PATCH", f"/v1/subscriptions/{sub_id}", {"cancel_at_period_end": True})
        return self.subscription_view(subscription)

    # --- Webhooks ---

    @staticmethod
    def parse_webhook(payload: bytes, headers: dict, secret: str, now: float | None = None) -> dict:
        """The verified Polar event; raises ValueError if it's forged, stale or malformed.

        Polar signs webhooks with the Standard Webhooks scheme: HMAC-SHA256
        over "<webhook-id>.<webhook-timestamp>.<body>". Secrets created
        since September 2026 are standard ones (the part after whsec_ is the
        base64 key); older ones use the whole whsec_... string as the key.
        Both are tried.
        """
        headers = {k.lower(): v for k, v in headers.items()}
        msg_id = headers.get("webhook-id")
        timestamp = headers.get("webhook-timestamp")
        signatures = headers.get("webhook-signature")
        if not (msg_id and timestamp and signatures and secret):
            raise ValueError("Missing webhook headers or secret.")
        try:
            sent = int(timestamp)
        except ValueError as exc:
            raise ValueError("Bad webhook timestamp.") from exc
        now = time.time() if now is None else now
        if abs(now - sent) > _WEBHOOK_TOLERANCE:
            raise ValueError("Webhook timestamp outside the allowed window.")

        keys = [secret.encode()]
        raw = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
        try:
            keys.insert(0, base64.b64decode(raw, validate=True))
        except ValueError:
            pass
        signed = f"{msg_id}.{timestamp}.".encode() + payload
        expected = {base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode() for key in keys}
        given = [part.split(",", 1)[1] for part in signatures.split() if part.startswith("v1,")]
        if not any(hmac.compare_digest(sig, exp) for sig in given for exp in expected):
            raise ValueError("Invalid webhook signature.")
        return json.loads(payload)

    def translate_event(self, event: dict) -> dict | None:
        """A Polar event as the event routers/billing.py handles
        (payment.succeeded, subscription.updated, subscription.canceled), or
        None if it needs no action."""
        kind = event.get("type")
        obj = event.get("data") or {}

        if kind in ("subscription.revoked",):
            return {"type": "subscription.canceled", "data": {"object": self.subscription_view(obj)}}
        if kind in ("subscription.canceled", "subscription.uncanceled", "subscription.updated", "subscription.past_due"):
            view = self.subscription_view(obj)
            ended = obj.get("status") in _ENDED or bool(obj.get("ended_at"))
            return {"type": "subscription.canceled" if ended else "subscription.updated", "data": {"object": view}}

        if kind == "order.paid":
            sub_id = obj.get("subscription_id")
        elif kind == "subscription.active":
            sub_id = obj.get("id")
        else:
            return None
        if not sub_id:
            return None
        # Re-read the subscription so its period reflects the payment just made.
        subscription = self.get_subscription(sub_id)
        return {"type": "payment.succeeded", "data": {"object": {"subscription_id": sub_id, "subscription": subscription}}}
