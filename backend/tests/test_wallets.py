"""Idram and Telcell Wallet payments (routers/wallets.py, services/wallets.py)."""

import base64
import hashlib
import json

import pytest

from app import config
from app.routers import billing


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


@pytest.fixture
def wallets_on(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "IDRAM_ACCOUNT", "110000601")
    monkeypatch.setattr(config, "IDRAM_SECRET_KEY", "idram-secret")
    monkeypatch.setattr(config, "TELCELL_SHOP_ID", "shop-7")
    monkeypatch.setattr(config, "TELCELL_SHOP_KEY", "telcell-key")
    monkeypatch.setattr(config, "AMD_PER_USD", "390")
    monkeypatch.setattr(billing, "_ISSUED_LICENSES_LOG", tmp_path / "issued.jsonl")
    issued = []

    def fake_issue(email, interval, tier, transaction_id):
        issued.append((transaction_id, email, tier, interval))
        with billing._ISSUED_LICENSES_LOG.open("a") as log:
            log.write(json.dumps({"transaction_id": transaction_id, "license_key": f"key-{len(issued)}"}) + "\n")
        return f"key-{len(issued)}"

    monkeypatch.setattr(billing, "_issue_and_deliver", fake_issue)
    return issued


def _checkout(client, provider, **kw):
    body = {"provider": provider, "tier": "pro", "interval": "monthly", "email": "buyer@example.am", **kw}
    return client.post("/api/billing/wallet/checkout", json=body)


def _idram_paid(order_id, amount="7800", **override):
    form = {"EDP_REC_ACCOUNT": "110000601", "EDP_AMOUNT": amount, "EDP_BILL_NO": order_id,
            "EDP_PAYER_ACCOUNT": "999", "EDP_TRANS_ID": "T-1", "EDP_TRANS_DATE": "06/12/2026"}
    form["EDP_CHECKSUM"] = md5(":".join([form["EDP_REC_ACCOUNT"], form["EDP_AMOUNT"], "idram-secret", form["EDP_BILL_NO"],
                                         form["EDP_PAYER_ACCOUNT"], form["EDP_TRANS_ID"], form["EDP_TRANS_DATE"]])).upper()
    form.update(override)
    return form


def _telcell_paid(order_id, total="7800", status="PAID", **override):
    form = {"invoice": "INV-5", "issuer_id": base64.b64encode(order_id.encode()).decode(), "payment_id": "P-9",
            "currency": "֏", "sum": total, "time": "2026-12-06 12:00:00", "status": status}
    form["checksum"] = md5("telcell-key" + "".join(form[k] for k in
                           ("invoice", "issuer_id", "payment_id", "currency", "sum", "time", "status")))
    form.update(override)
    return form


def test_config_lists_wallets_and_amd_prices(client, wallets_on):
    cfg = client.get("/api/billing/config").json()
    assert cfg["idram_available"] and cfg["telcell_available"]
    # $20 x 390 = 7800 AMD; $192 x 390 = 74880 -> 74900 (rounded up to 100).
    assert cfg["prices_amd"]["pro_monthly"] == 7800 and cfg["prices_amd"]["pro_annual"] == 74900


def test_wallets_off_without_credentials(client):
    cfg = client.get("/api/billing/config").json()
    assert not cfg["idram_available"] and not cfg["telcell_available"]
    assert _checkout(client, "idram").status_code == 503


def test_idram_form(client, wallets_on):
    res = _checkout(client, "idram").json()
    assert res["url"].startswith("https://banking.idram.am/")
    f = res["fields"]
    assert f["EDP_REC_ACCOUNT"] == "110000601" and f["EDP_AMOUNT"] == "7800" and f["EDP_BILL_NO"] == res["order_id"]


def test_idram_precheck_then_payment_issues_one_key(client, wallets_on):
    order_id = _checkout(client, "idram").json()["order_id"]
    url = "/api/billing/wallet/idram/result"
    pre = {"EDP_PRECHECK": "YES", "EDP_REC_ACCOUNT": "110000601", "EDP_BILL_NO": order_id, "EDP_AMOUNT": "7800"}
    assert client.post(url, data=pre).text == "OK"
    assert client.post(url, data={**pre, "EDP_AMOUNT": "100"}).text != "OK"
    assert client.get(f"/api/billing/wallet/order/{order_id}").json()["status"] == "pending"

    assert client.post(url, data=_idram_paid(order_id)).text == "OK"
    assert client.post(url, data=_idram_paid(order_id)).text == "OK"  # repeated callback
    status = client.get(f"/api/billing/wallet/order/{order_id}").json()
    assert status["status"] == "ok" and status["license_key"] == "key-1"
    assert len(wallets_on) == 1 and wallets_on[0][1:] == ("buyer@example.am", "pro", "monthly")
    # Pre-check for an order that's already paid is refused.
    assert client.post(url, data=pre).text != "OK"


def test_idram_bad_checksum_or_amount_is_refused(client, wallets_on):
    order_id = _checkout(client, "idram").json()["order_id"]
    url = "/api/billing/wallet/idram/result"
    assert client.post(url, data=_idram_paid(order_id, EDP_CHECKSUM="0" * 32)).status_code == 400
    assert client.post(url, data=_idram_paid(order_id, amount="100")).status_code == 400
    assert client.get(f"/api/billing/wallet/order/{order_id}").json()["status"] == "pending"
    assert wallets_on == []


def test_telcell_form_is_signed(client, wallets_on):
    res = _checkout(client, "telcell").json()
    f = res["fields"]
    assert f["action"] == "PostInvoice" and f["issuer"] == "shop-7" and f["price"] == "7800"
    assert base64.b64decode(f["issuer_id"]).decode() == res["order_id"]
    assert f["security_code"] == md5("telcell-key" + "shop-7" + "֏" + "7800" + f["product"] + f["issuer_id"] + "1")


def test_telcell_payment_issues_key(client, wallets_on):
    order_id = _checkout(client, "telcell").json()["order_id"]
    url = "/api/billing/wallet/telcell/result"
    assert client.post(url, data=_telcell_paid(order_id, checksum="bad")).status_code == 400
    assert client.post(url, data=_telcell_paid(order_id, total="1")).status_code == 400
    assert client.post(url, data=_telcell_paid(order_id, status="REJECTED")).text == "OK"
    assert client.get(f"/api/billing/wallet/order/{order_id}").json()["status"] == "pending"
    assert client.post(url, data=_telcell_paid(order_id)).text == "OK"
    assert client.get(f"/api/billing/wallet/order/{order_id}").json()["license_key"] == "key-1"


def test_order_paid_through_the_other_wallet_is_refused(client, wallets_on):
    order_id = _checkout(client, "idram").json()["order_id"]
    assert client.post("/api/billing/wallet/telcell/result", data=_telcell_paid(order_id)).status_code == 400


def test_unknown_order_is_404(client, wallets_on):
    assert client.get("/api/billing/wallet/order/W" + "0" * 20).status_code == 404
