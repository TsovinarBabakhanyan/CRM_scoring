"""Pay by bank transfer: invoice on the website, seller marks it paid (routers/bank_transfer.py)."""

import json

import pytest

from app import config, storage
from app.routers import bank_transfer, billing

TOKEN = "admin-token-0123456789abcdef"
ADMIN = {"X-Admin-Token": TOKEN}


@pytest.fixture
def transfers(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BANK_TRANSFER_DETAILS", "Beneficiary: Seller IE\nAccount: 123\nSWIFT: INJSAM22")
    monkeypatch.setattr(config, "ADMIN_TOKEN", TOKEN)
    monkeypatch.setattr(billing, "_ISSUED_LICENSES_LOG", tmp_path / "issued.jsonl")
    emails = []
    monkeypatch.setattr(bank_transfer, "send_plain_email", lambda to, subject, body: emails.append((to, subject, body)))
    issued = []

    def fake_issue(email, interval, tier, transaction_id):
        issued.append((transaction_id, email, tier, interval))
        with billing._ISSUED_LICENSES_LOG.open("a") as log:
            log.write(json.dumps({"transaction_id": transaction_id, "license_key": f"key-{len(issued)}"}) + "\n")
        return f"key-{len(issued)}"

    monkeypatch.setattr(billing, "_issue_and_deliver", fake_issue)
    return {"emails": emails, "issued": issued}


def _invoice(client, **overrides):
    body = {"tier": "advanced", "interval": "annual", "company": "  Acme   LLC ", "email": "pay@acme.com", **overrides}
    return client.post("/api/billing/transfer/invoice", json=body)


def test_config_reports_bank_transfer(client, transfers):
    assert client.get("/api/billing/config").json()["bank_transfer_available"] is True


def test_not_offered_without_bank_details(client, monkeypatch):
    monkeypatch.setattr(config, "BANK_TRANSFER_DETAILS", "")
    assert client.get("/api/billing/config").json()["bank_transfer_available"] is False
    assert _invoice(client).status_code == 503


def test_invoice_has_reference_amount_and_bank_details(client, transfers):
    res = _invoice(client)
    assert res.status_code == 200
    inv = res.json()
    assert inv["reference"].startswith("CRM-") and len(inv["reference"]) == 13
    assert inv["company"] == "Acme LLC"
    assert (inv["amount"], inv["currency"], inv["status"]) == ("384.00", "USD", "pending")
    assert "SWIFT: INJSAM22" in inv["bank_details"]
    assert inv["invoice_url"].endswith(f"/invoice.html?ref={inv['reference']}")
    # The buyer gets the invoice by email too.
    (to, subject, body), = transfers["emails"]
    assert to == "pay@acme.com" and inv["reference"] in subject and inv["reference"] in body
    # ...and can open it again later.
    again = client.get(f"/api/billing/transfer/invoice/{inv['reference']}").json()
    assert again["reference"] == inv["reference"]


def test_invoice_needs_company_and_valid_email(client, transfers):
    assert _invoice(client, company="   ").status_code == 422
    assert _invoice(client, email="not-an-email").status_code == 422


def test_unknown_invoice_is_404(client, transfers):
    assert client.get("/api/billing/transfer/invoice/CRM-AAAA-BBBB").status_code == 404


def test_admin_needs_the_token(client, transfers):
    assert client.get("/api/billing/admin/transfers").status_code == 401
    assert client.get("/api/billing/admin/transfers", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.get("/api/billing/admin/transfers", headers=ADMIN).status_code == 200


def test_admin_is_off_without_a_long_token(client, transfers, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_TOKEN", "short")
    assert client.get("/api/billing/admin/transfers", headers={"X-Admin-Token": "short"}).status_code == 503


def test_mark_paid_issues_one_key_and_emails_it(client, transfers):
    ref = _invoice(client).json()["reference"]
    listed = client.get("/api/billing/admin/transfers", headers=ADMIN).json()["transfers"]
    assert [t["reference"] for t in listed] == [ref] and listed[0]["status"] == "pending"

    first = client.post(f"/api/billing/admin/transfers/{ref}/paid", headers=ADMIN)
    again = client.post(f"/api/billing/admin/transfers/{ref}/paid", headers=ADMIN)
    assert first.status_code == 200 and first.json()["status"] == "paid"
    assert first.json()["license_key"] == again.json()["license_key"] == "key-1"
    assert transfers["issued"] == [(transfers["issued"][0][0], "pay@acme.com", "advanced", "annual")]
    assert transfers["issued"][0][0].startswith(f"transfer:{ref}@")
    assert client.get(f"/api/billing/transfer/invoice/{ref}").json()["status"] == "paid"


def test_cancelled_invoice_cannot_be_paid(client, transfers):
    ref = _invoice(client).json()["reference"]
    assert client.post(f"/api/billing/admin/transfers/{ref}/cancel", headers=ADMIN).json()["status"] == "cancelled"
    assert client.post(f"/api/billing/admin/transfers/{ref}/paid", headers=ADMIN).status_code == 409
    assert client.post(f"/api/billing/admin/transfers/{ref}/cancel", headers=ADMIN).status_code == 409
    assert transfers["issued"] == []


def test_paid_invoice_cannot_be_cancelled(client, transfers):
    ref = _invoice(client).json()["reference"]
    client.post(f"/api/billing/admin/transfers/{ref}/paid", headers=ADMIN)
    assert client.post(f"/api/billing/admin/transfers/{ref}/cancel", headers=ADMIN).status_code == 409


def test_references_are_unique(client, transfers):
    refs = {storage.create_bank_transfer(company="C", email="a@b.co", tier="pro", interval="monthly",
                                         amount="20.00", currency="USD", due_at=0)["id"] for _ in range(50)}
    assert len(refs) == 50
