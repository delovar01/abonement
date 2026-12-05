"""Telegram-бот: клиенты студии пишут агенту, владелец согласует возвраты кнопкой."""

from __future__ import annotations

import asyncio
import json
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from . import scheduler
from .agent import Agent
from .service import Service, rub

log = logging.getLogger(__name__)
DEFAULT_PROFILE = "yoga"


class Bot:
    def __init__(self, token: str, svc: Service, agent: Agent):
        self.svc = svc
        self.agent = agent
        self.app = Application.builder().token(token).build()
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("studio", self.studio))
        self.app.add_handler(CommandHandler("dolgi", self.debtors))
        self.app.add_handler(CallbackQueryHandler(self.button))
        self.app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, self.message))
        jq = self.app.job_queue
        jq.run_repeating(self.flush_outbox, interval=1.5, first=2)
        jq.run_repeating(self.poll_payments, interval=8, first=5)
        jq.run_repeating(self.daily, interval=600, first=30)

    # ---------- какой студии клиент пишет ----------

    def profile_of(self, chat_id: int) -> str:
        row = self.svc.db.one("SELECT value FROM settings WHERE key=?", f"chat_profile:{chat_id}")
        return row["value"] if row and row["value"] in self.svc.profiles else DEFAULT_PROFILE

    def set_profile(self, chat_id: int, profile_id: str) -> None:
        self.svc.db.run("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", f"chat_profile:{chat_id}", profile_id)

    def welcome(self, profile_id: str) -> str:
        p = self.svc.profiles[profile_id]
        tariffs = "\n".join(f"• {t.name}: {rub(t.price)} ₽" for t in p.tariffs.values())
        return (
            f"Здравствуйте! Это {p.name}. Я помогаю с абонементами: оформлю, напомню о продлении, "
            f"поставлю паузу или пересчитаю пропуски.\n\n{tariffs}\n\nНапишите, что нужно, обычными словами."
        )

    # ---------- обработчики ----------

    async def start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat.id
        arg = ctx.args[0] if ctx.args else None
        if arg in self.svc.profiles:
            self.set_profile(chat, arg)
        await update.message.reply_text(self.welcome(self.profile_of(chat)))

    async def studio(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        kb = [[InlineKeyboardButton(p.name, callback_data=f"prof:{p.id}")] for p in self.svc.profiles.values()]
        await update.message.reply_text("С каким бизнесом говорим?", reply_markup=InlineKeyboardMarkup(kb))

    async def debtors(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat.id
        profile = self.svc.profiles[self.profile_of(chat)]
        if not profile.is_owner(chat):
            await update.message.reply_text("Эта команда только для владельца.")
            return
        rows = self.svc.db.all(
            "SELECT c.name, s.next_charge_date FROM subscriptions s JOIN clients c ON c.id=s.client_id WHERE s.profile=? AND s.status='past_due'",
            profile.id,
        )
        text = "\n".join(f"• {r['name'] or 'без имени'}, с {r['next_charge_date']}" for r in rows) or "Должников нет."
        await update.message.reply_text(text)

    async def button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        await q.answer()
        kind, *rest = q.data.split(":")
        if kind == "prof":
            self.set_profile(q.message.chat.id, rest[0])
            await q.message.reply_text(self.welcome(rest[0]))
        elif kind == "appr":
            approval_id, verdict = int(rest[0]), rest[1] == "yes"
            result = await asyncio.to_thread(self.svc.decide, approval_id, q.from_user.id, verdict)
            await q.edit_message_reply_markup(None)
            await q.message.reply_text(result)

    async def message(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat.id
        user = update.effective_user
        await ctx.bot.send_chat_action(chat, ChatAction.TYPING)
        try:
            res = await asyncio.to_thread(
                self.agent.handle, self.profile_of(chat), chat, user.first_name or "", update.message.text
            )
        except Exception:
            log.exception("агент упал")
            await update.message.reply_text("Что-то пошло не так, передала владельцу. Попробуйте ещё раз через минуту.")
            return
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("Оплатить", url=res["url"])]]) if res.get("url") else None
        await update.message.reply_text(res["text"] or "Готово.", reply_markup=markup)

    # ---------- фоновые задачи ----------

    async def flush_outbox(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        for row in self.svc.db.all("SELECT * FROM outbox WHERE sent=0 AND chat_id > 0 ORDER BY id LIMIT 20"):
            markup = None
            if row["buttons"]:
                rows = json.loads(row["buttons"])
                markup = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(text, url=data)
                            if data.startswith("http")
                            else InlineKeyboardButton(text, callback_data=data)
                            for text, data in r
                        ]
                        for r in rows
                    ]
                )
            try:
                await ctx.bot.send_message(row["chat_id"], row["text"], reply_markup=markup)
            except Exception as e:  # noqa: BLE001
                log.warning("не отправилось %s: %s", row["chat_id"], e)
            self.svc.db.run("UPDATE outbox SET sent=1 WHERE id=?", row["id"])

    async def poll_payments(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        subs = self.svc.db.all("SELECT DISTINCT sub_id FROM charges WHERE status='pending' AND kind IN ('first','link')")
        for row in subs:
            try:
                await asyncio.to_thread(self.svc.refresh_pending, row["sub_id"])
            except Exception as e:  # noqa: BLE001
                log.warning("проверка платежа: %s", e)

    async def daily(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await asyncio.to_thread(scheduler.tick, self.svc, self.svc.db.today())
