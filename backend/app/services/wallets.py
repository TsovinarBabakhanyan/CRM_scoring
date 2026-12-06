"""The two Armenian e-wallets' merchant protocols: Idram and Telcell Wallet.

Both work the same way: the website posts a form to the wallet's payment
page (the buyer pays there, in AMD), and the wallet calls our result URL
server-to-server, signed with an MD5 checksum over the payment fields and the
merchant's secret. Nothing here talks to the network -- it only builds the
form and checks the signature, so each protocol is in one place to match
against the specification the wallet hands over with the merchant account.
"""

import base64
import hashlib
import hmac


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.lower().encode(), b.lower().encode())


# --- Idram --------------------------------------------------------------------

def idram_form(*, account: str, url: str, bill_no: str, amount_amd: int, description: str,
               email: str, lang: str) -> dict:
    return {
        "url": url,
        "fields": {
            "EDP_LANGUAGE": {"hy": "AM", "ru": "RU"}.get(lang, "EN"),
            "EDP_REC_ACCOUNT": account,
            "EDP_DESCRIPTION": description,
            "EDP_AMOUNT": str(amount_amd),
            "EDP_BILL_NO": bill_no,
            "EDP_EMAIL": email,
        },
    }


def idram_checksum_ok(form: dict, *, account: str, secret_key: str) -> bool:
    """EDP_CHECKSUM = MD5(REC_ACCOUNT:AMOUNT:SECRET_KEY:BILL_NO:PAYER_ACCOUNT:TRANS_ID:TRANS_DATE)."""
    parts = [
        account, form.get("EDP_AMOUNT", ""), secret_key, form.get("EDP_BILL_NO", ""),
        form.get("EDP_PAYER_ACCOUNT", ""), form.get("EDP_TRANS_ID", ""), form.get("EDP_TRANS_DATE", ""),
    ]
    return bool(form.get("EDP_CHECKSUM")) and _same(_md5(":".join(parts)), form["EDP_CHECKSUM"])


def idram_amount(form: dict) -> float | None:
    try:
        return float(form.get("EDP_AMOUNT", ""))
    except ValueError:
        return None


# --- Telcell Wallet -----------------------------------------------------------

TELCELL_CURRENCY = "֏"
TELCELL_VALID_DAYS = "1"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode()


def telcell_form(*, shop_id: str, shop_key: str, url: str, order_id: str, amount_amd: int,
                 description: str, lang: str) -> dict:
    product = _b64(description)
    issuer_id = _b64(order_id)
    price = str(amount_amd)
    security_code = _md5(shop_key + shop_id + TELCELL_CURRENCY + price + product + issuer_id + TELCELL_VALID_DAYS)
    return {
        "url": url,
        "fields": {
            "action": "PostInvoice",
            "issuer": shop_id,
            "currency": TELCELL_CURRENCY,
            "price": price,
            "product": product,
            "issuer_id": issuer_id,
            "valid_days": TELCELL_VALID_DAYS,
            "lang": {"hy": "am", "ru": "ru"}.get(lang, "en"),
            "security_code": security_code,
        },
    }


def telcell_checksum_ok(form: dict, *, shop_key: str) -> bool:
    """checksum = MD5(shop_key + invoice + issuer_id + payment_id + currency + sum + time + status)."""
    fields = ("invoice", "issuer_id", "payment_id", "currency", "sum", "time", "status")
    expected = _md5(shop_key + "".join(form.get(k, "") for k in fields))
    return bool(form.get("checksum")) and _same(expected, form["checksum"])


def telcell_order_id(form: dict) -> str | None:
    """Our order id, which Telcell sends back base64-encoded as issuer_id."""
    try:
        return base64.b64decode(form.get("issuer_id", ""), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
