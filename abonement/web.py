"""Веб-стенд для жюри: чат с агентом без Telegram, журнал действий, перемотка времени, профиль клиента."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import config, profiles, scheduler
from .agent import Agent
from .db import DB
from .kassa import KassaMCP
from .llm import LLM
from .service import STATUS_RU, Service, fmt, rub

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parent / "static"

db = DB(config.DB_PATH)
svc = Service(db, KassaMCP(config.MCP_URL, config.env("YOOKASSA_MCP_TOKEN")), profiles.load_all())
agent = Agent(svc, LLM())
bot = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot
    token = config.env("TELEGRAM_BOT_TOKEN", "")
    if token:
        from .bot import Bot

        bot = Bot(token, svc, agent)
        await bot.app.initialize()
        await bot.app.start()
        await bot.app.updater.start_polling(drop_pending_updates=True)
        log.info("бот запущен")
    yield
    if bot:
        await bot.app.updater.stop()
        await bot.app.stop()
        await bot.app.shutdown()


app = FastAPI(title="Абонемент", lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


class ChatIn(BaseModel):
    profile: str
    chat_id: int
    text: str
    name: str = "Гость стенда"


@app.post("/api/chat")
async def chat(msg: ChatIn):
    if msg.profile not in svc.profiles:
        raise HTTPException(404, "нет такого профиля")
    if msg.chat_id >= 0:
        raise HTTPException(400, "чат стенда должен быть отрицательным id")
    text = msg.text.strip()[:1000]
    if not text:
        raise HTTPException(400, "пустое сообщение")
    return await asyncio.to_thread(agent.handle, msg.profile, msg.chat_id, msg.name[:40], text)


@app.get("/api/inbox")
async def inbox(chat_id: int):
    """Сообщения, которые сервис сам отправил гостю стенда (напоминания, чеки, отказы карты)."""
    if chat_id >= 0:
        raise HTTPException(400)
    rows = db.all("SELECT id, text FROM outbox WHERE chat_id=? AND sent=0 ORDER BY id", chat_id)
    for r in rows:
        db.run("UPDATE outbox SET sent=1 WHERE id=?", r["id"])
    await asyncio.to_thread(_refresh_guest, chat_id)
    return [r["text"] for r in rows]


def _refresh_guest(chat_id: int) -> None:
    for row in db.all(
        "SELECT DISTINCT ch.sub_id FROM charges ch JOIN subscriptions s ON s.id=ch.sub_id JOIN clients c ON c.id=s.client_id "
        "WHERE c.chat_id=? AND ch.status='pending' AND ch.kind IN ('first','link')",
        chat_id,
    ):
        try:
            svc.refresh_pending(row["sub_id"])
        except Exception as e:  # noqa: BLE001
            log.warning("проверка оплаты: %s", e)


@app.get("/api/state")
def state(profile: str = "yoga"):
    if profile not in svc.profiles:
        raise HTTPException(404)
    p = svc.profiles[profile]
    subs = db.all(
        "SELECT s.*, c.name, c.chat_id FROM subscriptions s JOIN clients c ON c.id=s.client_id WHERE s.profile=? ORDER BY s.id DESC LIMIT 30",
        profile,
    )
    journal = db.all("SELECT * FROM journal WHERE profile=? ORDER BY id DESC LIMIT 60", profile)
    paid = db.one(
        "SELECT COALESCE(SUM(CAST(ch.amount AS REAL)),0) AS s, COUNT(*) AS n FROM charges ch JOIN subscriptions s ON s.id=ch.sub_id "
        "WHERE s.profile=? AND ch.status='succeeded'",
        profile,
    )
    refunded = db.one(
        "SELECT COALESCE(SUM(CAST(r.amount AS REAL)),0) AS s FROM refunds r JOIN subscriptions s ON s.id=r.sub_id WHERE s.profile=? AND r.status='succeeded'",
        profile,
    )
    blocked = db.one("SELECT COUNT(*) AS n FROM journal WHERE profile=? AND actor='guard'", profile)["n"]
    return {
        "today": fmt(db.today()),
        "profile": {
            "id": p.id,
            "name": p.name,
            "business": p.business,
            "owner": p.owner_name,
            "tone": p.tone,
            "rules_text": p.rules_text,
            "auto_refund_limit": rub(p.rules.auto_refund_limit),
            "tariffs": [{"name": t.name, "price": rub(t.price)} for t in p.tariffs.values()],
        },
        "profiles": [{"id": x.id, "name": x.name} for x in svc.profiles.values()],
        "totals": {"paid": rub(paid["s"]), "payments": paid["n"], "refunded": rub(refunded["s"]), "guard": blocked},
        "subs": [
            {
                "id": s["id"],
                "name": s["name"] or ("Гость стенда" if s["chat_id"] < 0 else "Клиент"),
                "tariff": p.tariffs[s["tariff_id"]].name,
                "status": STATUS_RU.get(s["status"], s["status"]),
                "autopay": bool(s["autopay"]),
                "next": fmt(s["next_charge_date"]) if s["next_charge_date"] else "",
            }
            for s in subs
        ],
        "journal": [
            {"date": fmt(j["sim_date"]), "actor": j["actor"], "action": j["action"], "detail": j["detail"] or ""} for j in journal
        ],
    }


@app.post("/api/rewind")
async def rewind(days: int = 30):
    days = max(1, min(days, 62))
    day = await asyncio.to_thread(scheduler.rewind, svc, days)
    return {"today": fmt(day)}


@app.get("/health")
def health():
    return {"ok": True}
