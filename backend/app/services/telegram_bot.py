"""The CRM Scoring Telegram bot.

Telegram calls POST /api/telegram/webhook (routers/telegram.py) for every
message and button press; handle_update() answers it. The bot:

- sells: shows the plans, asks for an email and a way to pay (bank card,
  Idram, Telcell, bank transfer -- whichever this deployment has), and sends
  the license key into the chat once the payment comes through;
- answers common questions (FAQ buttons) and passes anything else on to the
  seller, whose reply goes back to the buyer;
- tells the seller (TELEGRAM_ADMIN_CHAT_ID) about every payment and every
  bank-transfer invoice -- with a "Mark as paid" button for the latter;
- sends a workspace's hot-lead alerts to the chats linked to it (/connect).

Without TELEGRAM_BOT_TOKEN every function here quietly does nothing.
"""

import hashlib
import os
import re
from concurrent.futures import ThreadPoolExecutor

import requests
from fastapi import HTTPException
from loguru import logger

from .. import config, storage

API = "https://api.telegram.org/bot{token}/{method}"
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="telegram")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

TEXT = {
    "en": {
        "welcome": "Hi! I'm the CRM Scoring bot — AI lead scoring for sales teams.\n\nBuy a plan, ask a question, or get hot-lead alerts from your workspace.",
        "buy": "💳 Buy a plan", "plans": "📋 Plans & prices", "faq": "❓ Questions", "alerts": "🔥 Hot-lead alerts",
        "plansText": "Starter — free trial (10 uploads × 10 leads)\nPro — one company: {pro_monthly}/month or {pro_annual}/year\nAdvanced — several client companies, each in its own workspace: {adv_monthly}/month or {adv_annual}/year",
        "pickTier": "Which plan?", "pickInterval": "Monthly or yearly?", "monthly": "Monthly", "annual": "Yearly",
        "askEmail": "Send the email where the license key should go.", "badEmail": "That doesn't look like an email — try again.",
        "pickMethod": "{product}: {price}. How would you like to pay?",
        "card": "💳 Card (Visa, Mastercard, ArCa)", "idram": "Idram", "telcell": "Telcell Wallet", "transfer": "🏦 Bank transfer (invoice)",
        "noMethods": "Online payment isn't available right now — write your question here and we'll set you up.",
        "payLink": "Pay here — the license key comes to this chat and to {email} right after:", "payBtn": "Open payment page",
        "askCompany": "Company name for the invoice?",
        "invoice": "Invoice {ref}: {amount}. Write the reference {ref} in the payment details. The key comes here and to {email} once the money arrives.", "invoiceBtn": "Open invoice",
        "key": "✅ Payment received — thank you!\n\nYour license key ({plan}):\n{key}\n\nAdd it to .env as LICENSE_KEY (with LICENSE_REQUIRED=true). It was emailed to {email} too.",
        "faqPick": "Pick a question, or just type yours:",
        "q.install": "How do I use the license key?", "a.install": "Add it to your deployment's .env as LICENSE_KEY=<key> and set LICENSE_REQUIRED=true, then restart. On the hosted app, the plan is switched on for your workspace automatically.",
        "q.pay": "How can I pay?", "a.pay": "By card (Visa, Mastercard, ArCa), Idram, Telcell Wallet, or bank transfer against an invoice — whichever is shown under “Buy a plan”.",
        "q.multi": "One company or several?", "a.multi": "Pro is for one company. Advanced is for agencies: each client company gets its own separate workspace and login, so their leads never mix.",
        "q.refund": "Refunds?", "a.refund": "See the refund policy: https://www.crmscoring.com/refunds.html — or write here and we'll help.",
        "q.human": "Talk to a person", "a.human": "Write your message here — it goes straight to us, and the answer comes back in this chat.",
        "forwarded": "Thanks — we got your message and will reply here soon.",
        "alertsHelp": "To get hot-lead alerts here, send:\n/connect <your workspace API key>\n(Account settings → API key in the app). /leads shows your hottest leads, /disconnect stops the alerts.",
        "connected": "✅ Connected to workspace “{name}”. Hot leads will be posted here. (I deleted your message with the key.)",
        "badKey": "That API key wasn't recognised.", "disconnected": "Alerts stopped.", "notConnected": "Not connected yet. " ,
        "hot": "🔥 Hot lead: {company} ({domain}) — {score}/100\n{why}", "noHot": "No hot leads yet.",
        "menu": "⬅️ Menu",
    },
    "ru": {
        "welcome": "Привет! Я бот CRM Scoring — ИИ-оценка лидов для отделов продаж.\n\nКупите план, задайте вопрос или получайте уведомления о горячих лидах.",
        "buy": "💳 Купить план", "plans": "📋 Планы и цены", "faq": "❓ Вопросы", "alerts": "🔥 Горячие лиды",
        "plansText": "Starter — бесплатный пробный (10 загрузок × 10 лидов)\nPro — одна компания: {pro_monthly}/мес или {pro_annual}/год\nAdvanced — несколько клиентов, у каждого своё рабочее пространство: {adv_monthly}/мес или {adv_annual}/год",
        "pickTier": "Какой план?", "pickInterval": "Помесячно или за год?", "monthly": "Помесячно", "annual": "За год",
        "askEmail": "Отправьте email, на который прислать ключ лицензии.", "badEmail": "Это не похоже на email — попробуйте ещё раз.",
        "pickMethod": "{product}: {price}. Как удобнее оплатить?",
        "card": "💳 Карта (Visa, Mastercard, ArCa)", "idram": "Idram", "telcell": "Telcell Wallet", "transfer": "🏦 Банковский перевод (счёт)",
        "noMethods": "Онлайн-оплата сейчас недоступна — напишите здесь, и мы всё настроим.",
        "payLink": "Оплатите здесь — ключ лицензии придёт в этот чат и на {email}:", "payBtn": "Открыть страницу оплаты",
        "askCompany": "Название компании для счёта?",
        "invoice": "Счёт {ref}: {amount}. Укажите {ref} в назначении платежа. Ключ придёт сюда и на {email}, как только деньги поступят.", "invoiceBtn": "Открыть счёт",
        "key": "✅ Оплата получена — спасибо!\n\nВаш ключ лицензии ({plan}):\n{key}\n\nДобавьте его в .env как LICENSE_KEY (и LICENSE_REQUIRED=true). Копия отправлена на {email}.",
        "faqPick": "Выберите вопрос или просто напишите свой:",
        "q.install": "Как использовать ключ?", "a.install": "Добавьте в .env строку LICENSE_KEY=<ключ> и LICENSE_REQUIRED=true, затем перезапустите. В облачной версии план включается для вашего пространства автоматически.",
        "q.pay": "Как оплатить?", "a.pay": "Картой (Visa, Mastercard, ArCa), через Idram, Telcell Wallet или банковским переводом по счёту — что доступно в «Купить план».",
        "q.multi": "Одна компания или несколько?", "a.multi": "Pro — для одной компании. Advanced — для агентств: у каждого клиента своё отдельное пространство и вход, лиды не смешиваются.",
        "q.refund": "Возврат?", "a.refund": "Политика возврата: https://www.crmscoring.com/refunds.html — или напишите здесь, мы поможем.",
        "q.human": "Связаться с человеком", "a.human": "Напишите сообщение здесь — оно придёт нам напрямую, ответ будет в этом чате.",
        "forwarded": "Спасибо — сообщение получено, скоро ответим здесь.",
        "alertsHelp": "Чтобы получать горячие лиды здесь, отправьте:\n/connect <API-ключ пространства>\n(в приложении: Настройки аккаунта → API-ключ). /leads — самые горячие лиды, /disconnect — отключить.",
        "connected": "✅ Подключено пространство «{name}». Горячие лиды будут приходить сюда. (Сообщение с ключом я удалил.)",
        "badKey": "API-ключ не найден.", "disconnected": "Уведомления отключены.", "notConnected": "Ещё не подключено. ",
        "hot": "🔥 Горячий лид: {company} ({domain}) — {score}/100\n{why}", "noHot": "Горячих лидов пока нет.",
        "menu": "⬅️ Меню",
    },
    "hy": {
        "welcome": "Բարև։ Ես CRM Scoring-ի բոտն եմ՝ լիդերի AI գնահատում վաճառքի թիմերի համար։\n\nԳնեք պլան, տվեք հարց կամ ստացեք ծանուցումներ թեժ լիդերի մասին։",
        "buy": "💳 Գնել պլան", "plans": "📋 Պլաններ և գներ", "faq": "❓ Հարցեր", "alerts": "🔥 Թեժ լիդեր",
        "plansText": "Starter — անվճար փորձ (10 բեռնում × 10 լիդ)\nPro — մեկ ընկերություն՝ {pro_monthly}/ամիս կամ {pro_annual}/տարի\nAdvanced — մի քանի հաճախորդ, յուրաքանչյուրն իր աշխատանքային տարածքով՝ {adv_monthly}/ամիս կամ {adv_annual}/տարի",
        "pickTier": "Ո՞ր պլանը։", "pickInterval": "Ամսական, թե՞ տարեկան։", "monthly": "Ամսական", "annual": "Տարեկան",
        "askEmail": "Ուղարկեք էլ. փոստը, որին պետք է ուղարկել լիցենզիայի բանալին։", "badEmail": "Սա էլ. փոստի նման չէ, փորձեք կրկին։",
        "pickMethod": "{product}՝ {price}։ Ինչպե՞ս եք ուզում վճարել։",
        "card": "💳 Քարտ (Visa, Mastercard, ArCa)", "idram": "Idram", "telcell": "Telcell Wallet", "transfer": "🏦 Բանկային փոխանցում (հաշիվ)",
        "noMethods": "Առցանց վճարումը հիմա հասանելի չէ․ գրեք այստեղ, և մենք ամեն ինչ կկարգավորենք։",
        "payLink": "Վճարեք այստեղ․ լիցենզիայի բանալին կգա այս չատ և {email}․", "payBtn": "Բացել վճարման էջը",
        "askCompany": "Ընկերության անվանումը հաշվի համար։",
        "invoice": "Հաշիվ {ref}՝ {amount}։ Նշեք {ref} վճարման նպատակում։ Բանալին կգա այստեղ և {email}՝ գումարը ստանալուն պես։", "invoiceBtn": "Բացել հաշիվը",
        "key": "✅ Վճարումը ստացվել է, շնորհակալություն։\n\nՁեր լիցենզիայի բանալին ({plan})՝\n{key}\n\nԱվելացրեք .env-ում որպես LICENSE_KEY (և LICENSE_REQUIRED=true)։ Պատճենն ուղարկվել է {email}։",
        "faqPick": "Ընտրեք հարց կամ պարզապես գրեք ձերը․",
        "q.install": "Ինչպե՞ս օգտագործել բանալին", "a.install": "Ավելացրեք .env-ում LICENSE_KEY=<բանալի> և LICENSE_REQUIRED=true, ապա վերագործարկեք։ Ամպային տարբերակում պլանը ավտոմատ միանում է ձեր տարածքի համար։",
        "q.pay": "Ինչպե՞ս վճարել", "a.pay": "Քարտով (Visa, Mastercard, ArCa), Idram-ով, Telcell Wallet-ով կամ բանկային փոխանցումով՝ ինչը հասանելի է «Գնել պլան»-ում։",
        "q.multi": "Մեկ ընկերությո՞ւն, թե՞ մի քանի", "a.multi": "Pro-ն մեկ ընկերության համար է։ Advanced-ը գործակալությունների համար է․ յուրաքանչյուր հաճախորդ ունի իր առանձին տարածքը և մուտքը, լիդերը չեն խառնվում։",
        "q.refund": "Գումարի վերադարձ", "a.refund": "Վերադարձի քաղաքականությունը՝ https://www.crmscoring.com/refunds.html, կամ գրեք այստեղ, և կօգնենք։",
        "q.human": "Կապվել մարդու հետ", "a.human": "Գրեք ձեր հաղորդագրությունը այստեղ․ այն կգա ուղիղ մեզ, պատասխանը՝ այս չատում։",
        "forwarded": "Շնորհակալություն, հաղորդագրությունը ստացանք, շուտով կպատասխանենք այստեղ։",
        "alertsHelp": "Թեժ լիդերի ծանուցումներն այստեղ ստանալու համար ուղարկեք՝\n/connect <տարածքի API բանալին>\n(հավելվածում՝ Հաշվի կարգավորումներ → API բանալի)։ /leads՝ ամենաթեժ լիդերը, /disconnect՝ անջատել։",
        "connected": "✅ Միացված է «{name}» տարածքը։ Թեժ լիդերը կհայտնվեն այստեղ։ (Բանալիով հաղորդագրությունը ջնջեցի։)",
        "badKey": "API բանալին չի ճանաչվել։", "disconnected": "Ծանուցումներն անջատված են։", "notConnected": "Դեռ միացված չէ։ ",
        "hot": "🔥 Թեժ լիդ՝ {company} ({domain}) — {score}/100\n{why}", "noHot": "Թեժ լիդեր դեռ չկան։",
        "menu": "⬅️ Մենյու",
    },
}
FAQ = ("install", "pay", "multi", "refund", "human")


def enabled() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN)


def webhook_secret() -> str:
    """Telegram sends this back on every webhook call; derived from the token
    unless TELEGRAM_WEBHOOK_SECRET is set."""
    return config.TELEGRAM_WEBHOOK_SECRET or hashlib.sha256(
        ("webhook:" + config.TELEGRAM_BOT_TOKEN).encode()).hexdigest()[:48]


def call(method: str, **params) -> dict | None:
    if not enabled():
        return None
    try:
        res = requests.post(API.format(token=config.TELEGRAM_BOT_TOKEN, method=method), json=params, timeout=10)
        body = res.json()
        if not body.get("ok"):
            logger.warning("Telegram {} failed: {}", method, body.get("description"))
            return None
        return body.get("result")
    except Exception as exc:  # noqa: BLE001 - the bot never breaks the caller
        logger.warning("Telegram {} failed: {}", method, exc)
        return None


def send(chat_id, text: str, buttons: list[list[dict]] | None = None) -> dict | None:
    params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": buttons}
    return call("sendMessage", **params)


def send_later(chat_id, text: str, buttons=None) -> None:
    """Fire and forget, so a slow Telegram never holds up a payment or an upload."""
    if enabled() and chat_id:
        _pool.submit(send, chat_id, text, buttons)


def _lang(code: str | None) -> str:
    code = (code or "")[:2].lower()
    return code if code in TEXT else "en"


def _t(lang: str, name: str, /, **kw) -> str:
    text = TEXT.get(lang, TEXT["en"]).get(name) or TEXT["en"][name]
    return text.format(**kw) if kw else text


def _admin() -> str:
    return config.TELEGRAM_ADMIN_CHAT_ID


def _menu(lang: str) -> list[list[dict]]:
    return [
        [{"text": _t(lang, "buy"), "callback_data": "buy"}, {"text": _t(lang, "plans"), "callback_data": "plans"}],
        [{"text": _t(lang, "faq"), "callback_data": "faq"}, {"text": _t(lang, "alerts"), "callback_data": "alerts"}],
    ]


def _back(lang: str) -> list[list[dict]]:
    return [[{"text": _t(lang, "menu"), "callback_data": "menu"}]]


# --- notifications from the rest of the app -----------------------------------

def license_issued(email: str, tier: str, interval: str, transaction_id: str, license_key: str) -> None:
    """Every key issued (card, wallet, transfer, renewal): tell the seller, and
    send the key into the buyer's chat if the payment started in the bot."""
    if not enabled():
        return
    try:
        ref = transaction_id.split("@")[0]
        send_later(_admin(), f"💰 Payment: {tier} ({interval}) — {email}\n{ref}")
        chat_id = storage.telegram_chat_for_order(ref)
        if chat_id:
            chat = storage.get_telegram_chat(chat_id) or {"lang": "en"}
            send_later(chat_id, _t(chat["lang"], "key", plan=f"{tier}, {interval}", key=license_key, email=email))
    except Exception as exc:  # noqa: BLE001 - never let the bot break issuing a key
        logger.warning("Telegram payment notice failed: {}", exc)


def invoice_created(invoice: dict) -> None:
    if not enabled():
        return
    ref = invoice["reference"]
    send_later(
        _admin(),
        f"🧾 New bank-transfer invoice {ref}\n{invoice['company']} — {invoice['email']}\n"
        f"{invoice['product']}: {invoice['amount']} {invoice['currency']}\n\nPress “Mark as paid” once the money is in your account.",
        [[{"text": "✅ Mark as paid", "callback_data": f"tp:{ref}"}, {"text": "✖ Cancel", "callback_data": f"tc:{ref}"}]],
    )


def hot_lead(tenant_id: str, lead) -> None:
    if not enabled():
        return
    try:
        for chat_id, lang in storage.telegram_chats_for_tenant(tenant_id):
            send_later(chat_id, _lead_text(lang, lead))
    except Exception as exc:  # noqa: BLE001 - never let the bot break scoring
        logger.warning("Telegram lead alert failed: {}", exc)


def _lead_text(lang: str, lead) -> str:
    return _t(lang, "hot", company=lead.company_name, domain=lead.domain,
              score=round(lead.combined_score), why=(lead.llm_rationale or "")[:600])


# --- conversation -------------------------------------------------------------

def _prices_text(lang: str) -> str:
    from ..routers import billing

    p = billing._prices()
    cur = config.BILLING_CURRENCY
    return _t(lang, "plansText", pro_monthly=f"{p[('pro', 'monthly')]} {cur}", pro_annual=f"{p[('pro', 'annual')]} {cur}",
              adv_monthly=f"{p[('advanced', 'monthly')]} {cur}", adv_annual=f"{p[('advanced', 'annual')]} {cur}")


def _methods(lang: str) -> list[list[dict]]:
    from ..routers import billing, wallets

    rows = []
    if billing._bank_configured():
        rows.append([{"text": _t(lang, "card"), "callback_data": "m:card"}])
    available = wallets.available()
    wallet_row = [{"text": _t(lang, w), "callback_data": f"m:{w}"} for w in ("idram", "telcell") if available[w]]
    if wallet_row:
        rows.append(wallet_row)
    if config.BANK_TRANSFER_DETAILS:
        rows.append([{"text": _t(lang, "transfer"), "callback_data": "m:transfer"}])
    return rows


def _start_payment(chat: dict, method: str, company: str | None = None) -> None:
    """Creates the order the same way the website does, remembers which chat
    it came from, and sends the payment link."""
    from ..routers import bank_transfer, billing, wallets

    lang, data, chat_id = chat["lang"], chat["data"], chat["chat_id"]
    tier, interval, email = data["tier"], data["interval"], data["email"]
    site = config.STOREFRONT_URL.rstrip("/")
    try:
        if method == "card":
            order = billing._call(
                "start card payment", billing._bank().create_order,
                amount=billing._amount_cents(tier, interval), currency=config.BILLING_CURRENCY,
                description=f"{billing._PRODUCT_NAMES[tier]} ({interval})",
                metadata={"tier": tier, "interval": interval},
                return_url=f"{site}/thank-you.html?bank=1", fail_url=f"{site}/?payment=failed#pricing",
                email=email, lang=lang,
            )
            storage.link_telegram_order(f"bank:{order['id']}", chat_id)
            url = order["url"]
        elif method in ("idram", "telcell"):
            if not wallets.available()[method]:
                raise HTTPException(status_code=503, detail="Not available.")
            order = storage.create_wallet_order(provider=method, email=email, tier=tier, interval=interval,
                                                amount_amd=wallets.amount_amd(tier, interval))
            storage.link_telegram_order(f"wallet:{order['id']}", chat_id)
            url = f"{site}/pay.html?order={order['id']}"
        else:
            invoice = bank_transfer.issue_invoice(company=company or "", email=email, tier=tier, interval=interval)
            storage.link_telegram_order(f"transfer:{invoice['reference']}", chat_id)
            send(chat_id, _t(lang, "invoice", ref=invoice["reference"], amount=f"{invoice['amount']} {invoice['currency']}",
                             email=email), [[{"text": _t(lang, "invoiceBtn"), "url": invoice["invoice_url"]}]])
            return
    except HTTPException as exc:
        send(chat_id, str(exc.detail), _back(lang))
        return
    send(chat_id, _t(lang, "payLink", email=email), [[{"text": _t(lang, "payBtn"), "url": url}]])


def _save(chat: dict) -> None:
    storage.save_telegram_chat(chat["chat_id"], lang=chat["lang"], state=chat["state"], data=chat["data"],
                               tenant_id=chat["tenant_id"])


def _load(chat_id: str, language_code: str | None) -> dict:
    return storage.get_telegram_chat(chat_id) or {
        "chat_id": chat_id, "lang": _lang(language_code), "state": "idle", "data": {}, "tenant_id": None,
    }


def _on_button(query: dict) -> None:
    if query.get("id"):
        call("answerCallbackQuery", callback_query_id=query["id"])
    message = query.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    if not chat_id:
        return
    action = query.get("data", "")
    if action[:3] in ("tp:", "tc:"):
        return _on_admin_button(chat_id, message, action)
    chat = _load(chat_id, (query.get("from") or {}).get("language_code"))
    lang = chat["lang"]
    if action == "menu":
        chat["state"] = "idle"
        send(chat_id, _t(lang, "welcome"), _menu(lang))
    elif action == "plans":
        send(chat_id, _prices_text(lang), [[{"text": _t(lang, "buy"), "callback_data": "buy"}], *_back(lang)])
    elif action == "buy":
        send(chat_id, _t(lang, "pickTier"), [[{"text": "Pro", "callback_data": "t:pro"},
                                              {"text": "Advanced", "callback_data": "t:advanced"}], *_back(lang)])
    elif action in ("t:pro", "t:advanced"):
        chat["data"] = {"tier": action[2:]}
        send(chat_id, _t(lang, "pickInterval"), [[{"text": _t(lang, "monthly"), "callback_data": "i:monthly"},
                                                  {"text": _t(lang, "annual"), "callback_data": "i:annual"}]])
    elif action in ("i:monthly", "i:annual") and chat["data"].get("tier"):
        chat["data"]["interval"] = action[2:]
        chat["state"] = "email"
        send(chat_id, _t(lang, "askEmail"))
    elif action.startswith("m:") and chat["data"].get("email"):
        method = action[2:]
        if method == "transfer":
            chat["state"] = "company"
            send(chat_id, _t(lang, "askCompany"))
        else:
            _start_payment(chat, method)
    elif action == "faq":
        send(chat_id, _t(lang, "faqPick"),
             [[{"text": _t(lang, f"q.{q}"), "callback_data": f"q:{q}"}] for q in FAQ] + _back(lang))
    elif action.startswith("q:") and action[2:] in FAQ:
        send(chat_id, _t(lang, f"a.{action[2:]}"), _back(lang))
    elif action == "alerts":
        send(chat_id, _t(lang, "alertsHelp"), _back(lang))
    _save(chat)


def _on_admin_button(chat_id: str, message: dict, action: str) -> None:
    from ..routers import bank_transfer

    if chat_id != _admin():
        return
    ref = action[3:]
    try:
        if action.startswith("tp:"):
            result = bank_transfer.confirm_transfer(ref)
            note = f"✅ {ref} marked paid — key sent to {result['email']}:\n{result['license_key']}"
        else:
            bank_transfer.cancel_transfer(ref)
            note = f"✖ {ref} cancelled."
    except HTTPException as exc:
        note = f"{ref}: {exc.detail}"
    if message.get("message_id"):
        call("editMessageReplyMarkup", chat_id=chat_id, message_id=message["message_id"], reply_markup={"inline_keyboard": []})
    send(chat_id, note)


def _on_admin_message(message: dict) -> bool:
    """The seller replying to a forwarded question: send the answer to the buyer."""
    original = (message.get("reply_to_message") or {}).get("text") or ""
    match = re.search(r"#u(-?\d+)", original)
    if not match:
        return False
    sent = send(match.group(1), message.get("text") or "")
    send(_admin(), "↩️ Sent." if sent else "Couldn't deliver the reply.")
    return True


def _on_message(message: dict) -> None:
    chat_id = str((message.get("chat") or {}).get("id", ""))
    text = (message.get("text") or "").strip()
    user = message.get("from") or {}
    if not chat_id or not text or (message.get("chat") or {}).get("type") != "private":
        return
    if chat_id == _admin() and _on_admin_message(message):
        return
    chat = _load(chat_id, user.get("language_code"))
    lang = chat["lang"]
    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

    if command == "/start":
        chat["state"] = "idle"
        send(chat_id, _t(lang, "welcome"), _menu(lang))
    elif command == "/myid":
        send(chat_id, f"Chat id: {chat_id}")
    elif command == "/lang" and len(text.split()) > 1 and text.split()[1].lower() in TEXT:
        chat["lang"] = lang = text.split()[1].lower()
        send(chat_id, _t(lang, "welcome"), _menu(lang))
    elif command == "/connect":
        key = text.split()[1] if len(text.split()) > 1 else ""
        tenant = storage.get_tenant_by_api_key(key) if key else None
        call("deleteMessage", chat_id=chat_id, message_id=message.get("message_id"))
        if tenant is None:
            send(chat_id, _t(lang, "badKey") + "\n\n" + _t(lang, "alertsHelp"))
        else:
            chat["tenant_id"] = tenant.id
            send(chat_id, _t(lang, "connected", name=tenant.name))
    elif command == "/disconnect":
        chat["tenant_id"] = None
        send(chat_id, _t(lang, "disconnected"))
    elif command == "/leads":
        if not chat["tenant_id"]:
            send(chat_id, _t(lang, "notConnected") + _t(lang, "alertsHelp"))
        else:
            hot = sorted((l for l in storage.list_leads(chat["tenant_id"]) if l.bucket == "hot"),
                         key=lambda l: l.combined_score, reverse=True)[:5]
            send(chat_id, "\n\n".join(_lead_text(lang, l) for l in hot) or _t(lang, "noHot"))
    elif command in ("/buy", "/plans", "/help", "/faq"):
        _on_button({"id": "", "data": {"/buy": "buy", "/plans": "plans"}.get(command, "faq"),
                    "message": message, "from": user})
        return
    elif chat["state"] == "email":
        if not _EMAIL.match(text):
            send(chat_id, _t(lang, "badEmail"))
        else:
            from ..routers import billing

            chat["data"]["email"] = text
            chat["state"] = "idle"
            methods = _methods(lang)
            if not methods:
                send(chat_id, _t(lang, "noMethods"), _back(lang))
            else:
                tier, interval = chat["data"]["tier"], chat["data"]["interval"]
                price = f"{billing._prices()[(tier, interval)]} {config.BILLING_CURRENCY}"
                send(chat_id, _t(lang, "pickMethod", product=f"{billing._PRODUCT_NAMES[tier]} ({_t(lang, interval)})",
                                 price=price), methods + _back(lang))
    elif chat["state"] == "company":
        chat["state"] = "idle"
        _start_payment(chat, "transfer", company=text[:200])
    else:
        # Anything else is a question for the seller.
        who = f"@{user['username']}" if user.get("username") else (user.get("first_name") or "someone")
        if _admin():
            send(_admin(), f"💬 {who} (#u{chat_id}):\n{text}\n\nReply to this message to answer.")
            send(chat_id, _t(lang, "forwarded"), _back(lang))
        else:
            send(chat_id, _t(lang, "faqPick"),
                 [[{"text": _t(lang, f"q.{q}"), "callback_data": f"q:{q}"}] for q in FAQ[:-1]])
    _save(chat)


def handle_update(update: dict) -> None:
    try:
        if "callback_query" in update:
            _on_button(update["callback_query"])
        elif "message" in update:
            _on_message(update["message"])
    except Exception as exc:  # noqa: BLE001 - always answer Telegram 200, or it retries forever
        logger.exception("Telegram update failed: {}", exc)


def webhook_url() -> str:
    """Where Telegram should send updates: this server. Render gives every
    web service its own public address (RENDER_EXTERNAL_URL); APP_BASE_URL
    may point at the marketing site instead, which can't take them."""
    if config.TELEGRAM_WEBHOOK_URL:
        return config.TELEGRAM_WEBHOOK_URL
    base = os.getenv("RENDER_EXTERNAL_URL") or config.APP_BASE_URL
    return f"{base.rstrip('/')}/api/telegram/webhook"


def register_webhook() -> None:
    """Points the bot at this server and sets its command menu (on startup)."""
    if not enabled():
        return
    url = webhook_url()
    if call("setWebhook", url=url, secret_token=webhook_secret(),
            allowed_updates=["message", "callback_query"]) is not None:
        logger.info("Telegram webhook set to {}", url)
    description = {
        "en": "AI lead scoring for sales teams: buy a plan, get your license key, ask questions, get hot-lead alerts.",
        "ru": "ИИ-оценка лидов для продаж: купить план, получить ключ лицензии, задать вопрос, получать горячие лиды.",
        "hy": "Լիդերի AI գնահատում վաճառքի համար․ գնել պլան, ստանալ լիցենզիայի բանալի, տալ հարց, ստանալ թեժ լիդեր։",
    }
    for lang in TEXT:
        scope = {} if lang == "en" else {"language_code": lang}
        call("setMyName", name=config.TELEGRAM_BOT_NAME, **scope)
        call("setMyShortDescription", short_description=description[lang][:120], **scope)
        call("setMyDescription", description=description[lang], **scope)
        commands = [{"command": "start", "description": _t(lang, "menu").split(" ", 1)[1]},
                    {"command": "buy", "description": _t(lang, "buy").split(" ", 1)[1]},
                    {"command": "plans", "description": _t(lang, "plans").split(" ", 1)[1]},
                    {"command": "faq", "description": _t(lang, "faq").split(" ", 1)[1]},
                    {"command": "leads", "description": _t(lang, "alerts").split(" ", 1)[1]}]
        params = {"commands": commands}
        if lang != "en":
            params["language_code"] = lang
        call("setMyCommands", **params)
