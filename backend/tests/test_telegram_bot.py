"""The Telegram bot (services/telegram_bot.py), with Telegram itself faked."""

import base64
import hashlib
import json

import pytest

from app import config, storage
from app.routers import billing
from app.services import alerts, telegram_bot
from tests.conftest import make_scored_lead

ADMIN = "1000"
BUYER = "2000"


@pytest.fixture
def bot(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(config, "TELEGRAM_ADMIN_CHAT_ID", ADMIN)
    monkeypatch.setattr(config, "BANK_TRANSFER_DETAILS", "Account: 123\nSWIFT: INJSAM22")
    monkeypatch.setattr(config, "IDRAM_ACCOUNT", "110000601")
    monkeypatch.setattr(config, "IDRAM_SECRET_KEY", "idram-secret")
    monkeypatch.setattr(billing, "_ISSUED_LICENSES_LOG", tmp_path / "issued.jsonl")
    calls = []

    def fake_call(method, **params):
        calls.append((method, params))
        return {"message_id": len(calls)}

    monkeypatch.setattr(telegram_bot, "call", fake_call)
    monkeypatch.setattr(telegram_bot._pool, "submit", lambda fn, *a: fn(*a))
    monkeypatch.setattr("app.routers.bank_transfer.send_plain_email", lambda *a: True)

    def fake_issue(email, interval, tier, transaction_id):
        key = f"key-{transaction_id}"
        with billing._ISSUED_LICENSES_LOG.open("a") as log:
            log.write(json.dumps({"transaction_id": transaction_id, "license_key": key}) + "\n")
        telegram_bot.license_issued(email, tier, interval, transaction_id, key)
        return key

    monkeypatch.setattr(billing, "_issue_and_deliver", fake_issue)
    return calls


def sent_to(calls, chat_id):
    return [p for m, p in calls if m == "sendMessage" and str(p["chat_id"]) == chat_id]


def button_data(message):
    return [b.get("callback_data") or b.get("url") for row in message["reply_markup"]["inline_keyboard"] for b in row]


def post(client, update, secret=None):
    return client.post("/api/telegram/webhook", json=update,
                       headers={"X-Telegram-Bot-Api-Secret-Token": secret or telegram_bot.webhook_secret()})


def msg(client, text, chat=BUYER, **extra):
    return post(client, {"message": {"message_id": 7, "chat": {"id": int(chat), "type": "private"},
                                     "from": {"id": int(chat), "language_code": "en", "username": "buyer"},
                                     "text": text, **extra}})


def press(client, data, chat=BUYER):
    return post(client, {"callback_query": {"id": "q1", "data": data, "from": {"id": int(chat), "language_code": "en"},
                                            "message": {"message_id": 9, "chat": {"id": int(chat), "type": "private"}}}})


def test_webhook_is_off_without_token(client):
    assert client.post("/api/telegram/webhook", json={}).status_code == 404


def test_webhook_checks_the_secret(client, bot):
    assert post(client, {}, secret="wrong").status_code == 401


def test_start_shows_the_menu(client, bot):
    msg(client, "/start")
    (reply,) = sent_to(bot, BUYER)
    assert "CRM Scoring" in reply["text"] and "buy" in button_data(reply)


def test_language_follows_telegram(client, bot):
    post(client, {"message": {"chat": {"id": 3, "type": "private"}, "from": {"language_code": "hy"}, "text": "/start"}})
    assert "Բարև" in sent_to(bot, "3")[0]["text"]


def _choose_plan(client):
    press(client, "buy")
    press(client, "t:advanced")
    press(client, "i:annual")
    msg(client, "not an email")
    msg(client, "pay@acme.com")


def test_buy_by_bank_transfer_then_seller_marks_paid_in_telegram(client, bot):
    _choose_plan(client)
    methods = sent_to(bot, BUYER)[-1]
    assert "384.00 USD" in methods["text"]
    assert {"m:idram", "m:transfer"} <= set(button_data(methods)) and "m:card" not in button_data(methods)
    assert "doesn't look like an email" in sent_to(bot, BUYER)[-2]["text"]

    press(client, "m:transfer")
    msg(client, "Acme LLC")
    invoice_msg = sent_to(bot, BUYER)[-1]
    ref = invoice_msg["text"].split()[1].rstrip(":")
    assert storage.get_bank_transfer(ref)["company"] == "Acme LLC"

    notice = sent_to(bot, ADMIN)[-1]
    assert ref in notice["text"] and f"tp:{ref}" in button_data(notice)
    # Only the seller's chat can press it.
    press(client, f"tp:{ref}", chat=BUYER)
    assert storage.get_bank_transfer(ref)["status"] == "pending"
    press(client, f"tp:{ref}", chat=ADMIN)
    assert storage.get_bank_transfer(ref)["status"] == "paid"
    assert f"key-transfer:{ref}@" in sent_to(bot, BUYER)[-1]["text"]  # key delivered in the chat
    assert any("marked paid" in m["text"] for m in sent_to(bot, ADMIN))


def test_buy_with_idram_sends_pay_link_and_key(client, bot):
    _choose_plan(client)
    press(client, "m:idram")
    link = button_data(sent_to(bot, BUYER)[-1])[0]
    order_id = link.split("order=")[1]
    assert link.endswith(f"/pay.html?order={order_id}")
    form = client.get(f"/api/billing/wallet/order/{order_id}/form").json()
    assert form["fields"]["EDP_BILL_NO"] == order_id

    f = {"EDP_REC_ACCOUNT": "110000601", "EDP_AMOUNT": form["fields"]["EDP_AMOUNT"], "EDP_BILL_NO": order_id,
         "EDP_PAYER_ACCOUNT": "9", "EDP_TRANS_ID": "T", "EDP_TRANS_DATE": "d"}
    f["EDP_CHECKSUM"] = hashlib.md5(":".join([f["EDP_REC_ACCOUNT"], f["EDP_AMOUNT"], "idram-secret", order_id, "9", "T", "d"]).encode()).hexdigest()
    assert client.post("/api/billing/wallet/idram/result", data=f).text == "OK"
    assert f"key-wallet:{order_id}@" in sent_to(bot, BUYER)[-1]["text"]
    assert "💰 Payment" in sent_to(bot, ADMIN)[-1]["text"]
    assert client.get(f"/api/billing/wallet/order/{order_id}/form").status_code == 409


def test_connect_workspace_gets_hot_lead_alerts(client, bot):
    tenant, api_key = storage.create_tenant("Acme Sales")
    msg(client, "/connect wrong-key")
    assert "wasn't recognised" in sent_to(bot, BUYER)[-1]["text"]
    msg(client, f"/connect {api_key}")
    assert ("deleteMessage", {"chat_id": BUYER, "message_id": 7}) in bot
    assert "Acme Sales" in sent_to(bot, BUYER)[-1]["text"]

    lead = make_scored_lead(company_name="Globex", domain="globex.com")
    alerts.maybe_alert(tenant.id, lead)
    assert "Globex" in sent_to(bot, BUYER)[-1]["text"]
    storage.upsert_leads(tenant.id, [lead])
    msg(client, "/leads")
    assert "Globex" in sent_to(bot, BUYER)[-1]["text"]

    msg(client, "/disconnect")
    count = len(sent_to(bot, BUYER))
    alerts.maybe_alert(tenant.id, lead)
    assert len(sent_to(bot, BUYER)) == count


def test_questions_go_to_the_seller_and_replies_come_back(client, bot):
    msg(client, "Do you integrate with HubSpot?")
    forwarded = sent_to(bot, ADMIN)[-1]
    assert "HubSpot" in forwarded["text"] and f"#u{BUYER}" in forwarded["text"]
    msg(client, "Yes, via CSV export.", chat=ADMIN, reply_to_message={"text": forwarded["text"]})
    assert sent_to(bot, BUYER)[-1]["text"] == "Yes, via CSV export."


def test_faq_answers(client, bot):
    press(client, "faq")
    assert "q:multi" in button_data(sent_to(bot, BUYER)[-1])
    press(client, "q:multi")
    assert "Advanced" in sent_to(bot, BUYER)[-1]["text"]


def test_myid(client, bot):
    msg(client, "/myid")
    assert BUYER in sent_to(bot, BUYER)[-1]["text"]


def test_webhook_goes_to_this_server_not_the_website(monkeypatch):
    monkeypatch.setattr(config, "APP_BASE_URL", "https://crmscoring.com")
    monkeypatch.setattr(config, "TELEGRAM_WEBHOOK_URL", "")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://api-host.onrender.com")
    assert telegram_bot.webhook_url() == "https://api-host.onrender.com/api/telegram/webhook"
    monkeypatch.setattr(config, "TELEGRAM_WEBHOOK_URL", "https://custom.example/hook")
    assert telegram_bot.webhook_url() == "https://custom.example/hook"
