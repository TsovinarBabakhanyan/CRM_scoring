"""Polar billing (services/polar_billing.py behind routers/billing.py)."""

import base64
import hashlib
import hmac
import json
import time

import pytest
import requests

from app.routers import billing
from app.services import polar_billing
from app.services.polar_billing import PolarBilling
from app.services.stripe_billing import BillingError

SUB_ID = "11111111-2222-3333-4444-555555555555"
CHECKOUT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PRO_MONTHLY = "afd8b46c-3ca6-46b4-8eb9-b1cd57dfa029"
PRO_ANNUAL = "25f426c3-5a3c-4fe9-9667-4138c0b77bb9"
ADV_MONTHLY = "2675651d-1ce7-4859-9944-cf8593b62f1e"
ADV_ANNUAL = "38b69279-c1f8-4e11-8ff8-50fdec9bbe7c"
PRODUCTS = {
    ("pro", "monthly"): PRO_MONTHLY,
    ("pro", "annual"): PRO_ANNUAL,
    ("advanced", "monthly"): ADV_MONTHLY,
    ("advanced", "annual"): ADV_ANNUAL,
}
PERIOD_END_ISO = "2026-08-21T12:00:00.000000Z"
PERIOD_END = 1_787_313_600


def _polar_subscription(sub_id=SUB_ID, status="active", tier="pro", interval="monthly", product=PRO_MONTHLY,
                        period_end=PERIOD_END_ISO, **extra):
    return {
        "id": sub_id,
        "status": status,
        "current_period_end": period_end,
        "cancel_at_period_end": False,
        "ended_at": None,
        "customer": {"id": "c1", "email": "buyer@example.com"},
        "metadata": {"tier": tier, "interval": interval},
        "product_id": product,
        **extra,
    }


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        return self._body


class FakePolarAPI:
    """Stands in for Polar's REST API (requests.request)."""

    def __init__(self):
        self.calls = []
        self.checkouts = {}
        self.subscriptions = {}

    def install(self, monkeypatch):
        monkeypatch.setattr(polar_billing.requests, "request", self.request)

    def request(self, method, url, json=None, headers=None, timeout=None):
        path = url.split("polar.sh", 1)[1]
        self.calls.append((method, url, json, headers))
        if method == "POST" and path == "/v1/checkouts/":
            return FakeResponse(201, {"id": CHECKOUT_ID, "url": f"https://buy.polar.sh/{CHECKOUT_ID}", "status": "open"})
        if path.startswith("/v1/checkouts/"):
            found = self.checkouts.get(path.rsplit("/", 1)[1])
            return FakeResponse(200, found) if found else FakeResponse(404, {"detail": "Not found"})
        if path.startswith("/v1/subscriptions/"):
            sub_id = path.rsplit("/", 1)[1]
            sub = self.subscriptions.get(sub_id)
            if sub is None:
                return FakeResponse(404, {"detail": "Not found"})
            if method == "PATCH":
                sub = self.subscriptions[sub_id] = {**sub, **json}
            elif method == "DELETE":
                sub = self.subscriptions[sub_id] = {**sub, "status": "canceled", "ended_at": PERIOD_END_ISO}
            return FakeResponse(200, sub)
        return FakeResponse(500, {"detail": "unexpected"})


@pytest.fixture
def polar_api(monkeypatch):
    api = FakePolarAPI()
    api.install(monkeypatch)
    return api


def _service():
    return PolarBilling("polar_oat_test", "production", PRODUCTS)


# --- services/polar_billing.py ---


def test_checkout_uses_the_plans_product_and_polars_placeholder(polar_api):
    result = _service().create_checkout(
        amount=2000, description="CRM Scoring Pro (monthly)",
        success_url="https://app/?checkout={CHECKOUT_SESSION_ID}", cancel_url="https://app/#plans",
        interval="month", customer_email="me@example.com",
        metadata={"tier": "pro", "interval": "monthly", "tenant_id": "t1"},
    )
    assert result == {"id": CHECKOUT_ID, "url": f"https://buy.polar.sh/{CHECKOUT_ID}"}
    method, url, body, headers = polar_api.calls[0]
    assert (method, url) == ("POST", "https://api.polar.sh/v1/checkouts/")
    assert body["products"] == [PRO_MONTHLY]
    assert body["success_url"] == "https://app/?checkout={CHECKOUT_ID}"
    assert body["return_url"] == "https://app/#plans"
    assert body["customer_email"] == "me@example.com"
    assert body["metadata"] == {"tier": "pro", "interval": "monthly", "tenant_id": "t1"}
    assert headers["Authorization"] == "Bearer polar_oat_test"


def test_checkout_without_a_product_for_the_plan(polar_api):
    service = PolarBilling("tok", "production", {("pro", "monthly"): PRO_MONTHLY})
    with pytest.raises(BillingError) as exc:
        service.create_checkout(amount=4000, description="x", success_url="s", cancel_url="c",
                                interval="month", metadata={"tier": "advanced", "interval": "monthly"})
    assert exc.value.status == 400
    assert polar_api.calls == []


def test_sandbox_uses_the_sandbox_api(polar_api):
    service = PolarBilling("tok", "sandbox", PRODUCTS)
    service.create_checkout(amount=2000, description="x", success_url="s", cancel_url="c",
                            interval="month", metadata={"tier": "pro", "interval": "monthly"})
    assert polar_api.calls[0][1] == "https://sandbox-api.polar.sh/v1/checkouts/"
    assert not service.live


def test_get_checkout_is_complete_only_when_it_succeeded(polar_api):
    polar_api.checkouts[CHECKOUT_ID] = {"id": CHECKOUT_ID, "status": "confirmed", "subscription_id": None}
    assert _service().get_checkout(CHECKOUT_ID)["status"] == "confirmed"
    polar_api.checkouts[CHECKOUT_ID] = {"id": CHECKOUT_ID, "status": "succeeded", "subscription_id": SUB_ID,
                                        "customer_email": "buyer@example.com"}
    assert _service().get_checkout(CHECKOUT_ID) == {
        "id": CHECKOUT_ID, "mode": "subscription", "status": "complete",
        "subscription_id": SUB_ID, "customer_email": "buyer@example.com",
    }


def test_subscription_view(polar_api):
    polar_api.subscriptions[SUB_ID] = _polar_subscription()
    assert _service().get_subscription(SUB_ID) == {
        "id": SUB_ID, "object": "subscription", "status": "active",
        "customer_email": "buyer@example.com", "metadata": {"tier": "pro", "interval": "monthly"},
        "current_period_end": PERIOD_END, "cancel_at_period_end": False,
    }


def test_subscription_for_another_product_has_no_plan(polar_api):
    # Metadata says Advanced, but the product bought was Pro monthly.
    polar_api.subscriptions[SUB_ID] = _polar_subscription(tier="advanced", product=PRO_MONTHLY)
    view = _service().get_subscription(SUB_ID)
    assert "tier" not in view["metadata"]
    assert billing._plan_of(view) is None


def test_missing_subscription_is_a_404(polar_api):
    with pytest.raises(BillingError) as exc:
        _service().get_subscription(SUB_ID)
    assert exc.value.status == 404


def test_polar_down_is_a_502(monkeypatch):
    def down(*args, **kwargs):
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(polar_billing.requests, "request", down)
    with pytest.raises(BillingError) as exc:
        _service().get_subscription(SUB_ID)
    assert exc.value.status == 502


def test_cancel_at_period_end_and_immediately(polar_api):
    polar_api.subscriptions[SUB_ID] = _polar_subscription()
    view = _service().cancel_subscription(SUB_ID, at_period_end=True)
    assert view["cancel_at_period_end"] is True
    assert ("PATCH", f"https://api.polar.sh/v1/subscriptions/{SUB_ID}", {"cancel_at_period_end": True}) in [c[:3] for c in polar_api.calls]
    view = _service().cancel_subscription(SUB_ID, at_period_end=False)
    assert view["status"] == "canceled"
    assert polar_api.calls[-1][0] == "DELETE"


def test_cancel_an_ended_subscription_does_nothing(polar_api):
    polar_api.subscriptions[SUB_ID] = _polar_subscription(status="canceled", ended_at=PERIOD_END_ISO)
    _service().cancel_subscription(SUB_ID)
    assert [c[0] for c in polar_api.calls] == ["GET"]


# --- Webhook signatures (Standard Webhooks) ---

STANDARD_SECRET = "whsec_" + base64.b64encode(b"a-32-byte-secret-for-the-tests!!").decode()


def _sign(payload: bytes, key: bytes, msg_id="msg_1", timestamp=None):
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    signature = base64.b64encode(hmac.new(key, f"{msg_id}.{timestamp}.".encode() + payload, hashlib.sha256).digest()).decode()
    return {"webhook-id": msg_id, "webhook-timestamp": timestamp, "webhook-signature": f"v1,{signature}"}


def test_webhook_with_a_standard_secret():
    payload = json.dumps({"type": "order.paid", "data": {}}).encode()
    headers = _sign(payload, base64.b64decode(STANDARD_SECRET[len("whsec_"):]))
    assert PolarBilling.parse_webhook(payload, headers, STANDARD_SECRET)["type"] == "order.paid"


def test_webhook_with_a_legacy_secret():
    # Secrets from before September 2026: the whole whsec_... string is the key.
    secret = "whsec_legacy-not-base64!"
    payload = b'{"type": "subscription.active", "data": {}}'
    headers = _sign(payload, secret.encode())
    assert PolarBilling.parse_webhook(payload, headers, secret)["type"] == "subscription.active"


def test_webhook_signature_must_match():
    payload = b'{"type": "order.paid"}'
    headers = _sign(payload, b"some other key")
    with pytest.raises(ValueError):
        PolarBilling.parse_webhook(payload, headers, STANDARD_SECRET)
    good = _sign(payload, base64.b64decode(STANDARD_SECRET[len("whsec_"):]))
    with pytest.raises(ValueError):
        PolarBilling.parse_webhook(b'{"type": "order.paid", "x": 1}', good, STANDARD_SECRET)


def test_old_webhooks_are_refused():
    payload = b'{"type": "order.paid"}'
    headers = _sign(payload, base64.b64decode(STANDARD_SECRET[len("whsec_"):]), timestamp=int(time.time()) - 3600)
    with pytest.raises(ValueError):
        PolarBilling.parse_webhook(payload, headers, STANDARD_SECRET)


# --- Translating events ---


def test_order_paid_becomes_payment_succeeded(polar_api):
    polar_api.subscriptions[SUB_ID] = _polar_subscription()
    event = _service().translate_event({"type": "order.paid", "data": {"id": "o1", "subscription_id": SUB_ID}})
    assert event["type"] == "payment.succeeded"
    assert event["data"]["object"]["subscription"]["current_period_end"] == PERIOD_END


def test_one_off_orders_and_other_events_are_ignored(polar_api):
    assert _service().translate_event({"type": "order.paid", "data": {"id": "o1", "subscription_id": None}}) is None
    assert _service().translate_event({"type": "checkout.created", "data": {}}) is None


def test_cancel_and_revoke_events():
    service = _service()
    cancelling = service.translate_event({"type": "subscription.canceled",
                                          "data": _polar_subscription(cancel_at_period_end=True)})
    assert cancelling["type"] == "subscription.updated"
    assert cancelling["data"]["object"]["cancel_at_period_end"] is True
    revoked = service.translate_event({"type": "subscription.revoked",
                                       "data": _polar_subscription(status="canceled", ended_at=PERIOD_END_ISO)})
    assert revoked["type"] == "subscription.canceled"


# --- routers/billing.py with Polar switched on ---


@pytest.fixture
def polar_on(monkeypatch, tmp_path, polar_api):
    issued = []
    monkeypatch.setattr(billing, "_ISSUED_LICENSES_LOG", tmp_path / "issued.jsonl")
    monkeypatch.setattr(billing, "POLAR_ACCESS_TOKEN", "polar_oat_test")
    monkeypatch.setattr(billing, "POLAR_WEBHOOK_SECRET", STANDARD_SECRET)
    monkeypatch.setattr(billing, "POLAR_SERVER", "production")
    monkeypatch.setattr(billing, "STRIPE_SECRET_KEY", "")
    for (tier, interval), product in PRODUCTS.items():
        name = f"POLAR_PRODUCT_{tier.upper()}_{'ANNUAL' if interval == 'annual' else 'MONTHLY'}"
        monkeypatch.setattr(billing, name, product)
    billing.limiter.reset()

    def fake_issue(email, interval, tier, transaction_id):
        issued.append((transaction_id, tier, interval, email))
        with billing._ISSUED_LICENSES_LOG.open("a") as log:
            log.write(json.dumps({"transaction_id": transaction_id, "license_key": f"key-{len(issued)}"}) + "\n")
        return f"key-{len(issued)}"

    monkeypatch.setattr(billing, "_issue_and_deliver", fake_issue)
    polar_api.issued = issued
    return polar_api


def test_config_offers_card_checkout_in_live_mode(client, polar_on):
    body = client.get("/api/billing/config").json()
    assert body["checkout_available"] is True
    assert body["environment"] == "live"
    assert "polar_oat_test" not in json.dumps(body)


def test_sandbox_is_test_mode(client, polar_on, monkeypatch):
    monkeypatch.setattr(billing, "POLAR_SERVER", "sandbox")
    assert client.get("/api/billing/config").json()["environment"] == "test"


def test_site_checkout_opens_polar(client, polar_on, monkeypatch):
    monkeypatch.setattr(billing, "STOREFRONT_URL", "https://crmscoring.com")
    response = client.post("/api/billing/checkout", json={"tier": "advanced", "interval": "annual", "source": "site"})
    assert response.status_code == 200
    assert response.json()["url"] == f"https://buy.polar.sh/{CHECKOUT_ID}"
    body = polar_on.calls[0][2]
    assert body["products"] == [ADV_ANNUAL]
    assert body["success_url"] == "https://crmscoring.com/thank-you.html?session_id={CHECKOUT_ID}"


def test_return_from_polar_issues_one_key(client, polar_on):
    polar_on.checkouts[CHECKOUT_ID] = {"id": CHECKOUT_ID, "status": "succeeded", "subscription_id": SUB_ID}
    polar_on.subscriptions[SUB_ID] = _polar_subscription()
    first = client.get(f"/api/billing/session/{CHECKOUT_ID}")
    again = client.get(f"/api/billing/session/{CHECKOUT_ID}")
    assert first.status_code == 200, first.text
    assert first.json()["license_key"] == again.json()["license_key"] == "key-1"
    assert polar_on.issued == [(f"{SUB_ID}@{PERIOD_END}", "pro", "monthly", "buyer@example.com")]


def test_return_before_polar_confirms_the_payment(client, polar_on):
    polar_on.checkouts[CHECKOUT_ID] = {"id": CHECKOUT_ID, "status": "confirmed", "subscription_id": None}
    assert client.get(f"/api/billing/session/{CHECKOUT_ID}").status_code == 409


def _post_webhook(client, event):
    payload = json.dumps(event).encode()
    headers = _sign(payload, base64.b64decode(STANDARD_SECRET[len("whsec_"):]))
    return client.post("/api/billing/polar/webhook", content=payload, headers=headers)


def test_webhook_first_payment_and_renewal(client, polar_on):
    polar_on.subscriptions[SUB_ID] = _polar_subscription()
    assert _post_webhook(client, {"type": "order.paid", "data": {"subscription_id": SUB_ID}}).json() == {"status": "ok"}
    # The buyer's return after the webhook gets the same key.
    polar_on.checkouts[CHECKOUT_ID] = {"id": CHECKOUT_ID, "status": "succeeded", "subscription_id": SUB_ID}
    assert client.get(f"/api/billing/session/{CHECKOUT_ID}").json()["license_key"] == "key-1"
    # A renewal moves the period on: a fresh key.
    polar_on.subscriptions[SUB_ID] = _polar_subscription(period_end="2026-09-21T12:00:00.000000Z")
    assert _post_webhook(client, {"type": "order.paid", "data": {"subscription_id": SUB_ID}}).json() == {"status": "ok"}
    assert len(polar_on.issued) == 2


def test_webhook_with_a_bad_signature_is_refused(client, polar_on):
    response = client.post("/api/billing/polar/webhook", content=b"{}",
                           headers={"webhook-id": "m", "webhook-timestamp": str(int(time.time())), "webhook-signature": "v1,AAAA"})
    assert response.status_code == 403
    assert client.post("/api/billing/polar/webhook", content=b"{}").status_code == 400


def test_webhook_for_another_product_issues_nothing(client, polar_on):
    polar_on.subscriptions[SUB_ID] = _polar_subscription(tier="advanced", product=PRO_MONTHLY)
    assert _post_webhook(client, {"type": "order.paid", "data": {"subscription_id": SUB_ID}}).json() == {"status": "rejected"}
    assert polar_on.issued == []


def test_cancelling_a_polar_subscription(polar_on):
    polar_on.subscriptions[SUB_ID] = _polar_subscription()
    view = billing.cancel_subscription(SUB_ID)
    assert view["cancel_at_period_end"] is True
    assert view["current_period_end"] == PERIOD_END


def test_stripe_subscriptions_still_cancel_through_stripe(polar_on, monkeypatch):
    seen = []

    class FakeStripeBilling:
        def __init__(self, key):
            seen.append(key)

        def cancel_subscription(self, sub_id, at_period_end=True):
            return {"id": sub_id, "current_period_end": 1}

    monkeypatch.setattr(billing, "STRIPE_SECRET_KEY", "sk_live_x")
    monkeypatch.setattr(billing, "StripeBilling", FakeStripeBilling)
    assert billing.cancel_subscription("sub_old")["id"] == "sub_old"
    assert seen == ["sk_live_x"]
