"""Telegram's webhook: every message and button press to the bot lands here
(see services/telegram_bot.py)."""

import hmac

from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ..services import telegram_bot

router = APIRouter(prefix="/api/telegram", tags=["telegram"])


@router.post("/webhook")
async def webhook(request: Request, x_telegram_bot_api_secret_token: str = Header(default="")):
    if not telegram_bot.enabled():
        raise HTTPException(status_code=404, detail="Not found.")
    if not hmac.compare_digest(x_telegram_bot_api_secret_token.encode(), telegram_bot.webhook_secret().encode()):
        raise HTTPException(status_code=401, detail="Bad secret.")
    update = await request.json()
    await run_in_threadpool(telegram_bot.handle_update, update)
    return {"ok": True}
