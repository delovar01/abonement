"""Веб-стенд для жюри: чат с агентом без Telegram, журнал действий, перемотка времени, профиль клиента."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import config, demo, profiles, scheduler
from .agent import Agent
from .db import DB
from .kassa import KassaMCP
from .llm import LLM
from .service import STATUS_RU, Service, fmt, rub

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
STATIC = Path(__file__).resolve().parent / "static"

db = DB(config.DB_PATH)
svc = Service(db, KassaMCP(config.MCP_URL, config.env("YOOKASSA_MCP_TOKEN")), profiles.load_all())
agent = Agent(svc, LLM())
bot = None
STAND_OWNER = int(config.env("STAND_OWNER_ID", "0") or 0)


async def _run_bot(token: str) -> None:
    """Бот поднимается отдельно от сайта: если телега недоступна, стенд всё равно работает."""
    global bot
    from .bot import Bot

    delay = 5
    while True:
        try:
            bot = Bot(token, svc, agent)
            await bot.app.initialize()
            await bot.app.start()
            await bot.app.updater.start_polling(drop_pending_updates=True)
            log.info("бот запущен")
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("бот не поднялся (%s), повтор через %s с", e, delay)
            bot = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)


@asynccontextmanager
async def lifespan(app: FastAPI):
    token = config.env("TELEGRAM_BOT_TOKEN", "")
    task = asyncio.create_task(_run_bot(token)) if token else None
    yield
    if task and not task.done():
        task.cancel()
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
    name = msg.name if msg.name != "Гость стенда" else guest_name(msg.chat_id)
    return await asyncio.to_thread(agent.handle, msg.profile, msg.chat_id, name[:40], text)


# У гостя стенда есть имя, чтобы владелец мог сказать «верни Беловой за неделю».
GUEST_NAMES = ["Мария Белова", "Сергей Орлов", "Ксения Лебедева", "Павел Волков", "Наталья Морозова", "Артём Зайцев"]


def guest_name(chat_id: int) -> str:
    return GUEST_NAMES[abs(chat_id) % len(GUEST_NAMES)]


@app.post("/api/demo")
async def demo_seed():
    """Подготовить демо-студию: клиенты с оплаченным месяцем в тестовой кассе, один с картой, которая откажет."""
    return await asyncio.to_thread(demo.seed, svc)


@app.get("/api/inbox")
async def inbox(chat_id: int, profile: str = ""):
    """Сообщения, которые сервис сам отправил гостю стенда (напоминания, чеки, отказы карты)."""
    if chat_id >= 0:
        raise HTTPException(400)
    rows = db.all("SELECT id, text, buttons FROM outbox WHERE chat_id=? AND sent=0 ORDER BY id", chat_id)
    if profile in svc.profiles:
        # Владелец стенда один на все студии: сообщения другой студии ждут, пока откроют её.
        others = [p.name for pid, p in svc.profiles.items() if pid != profile]
        rows = [r for r in rows if not any(r["text"].startswith(name) for name in others)]
    for r in rows:
        db.run("UPDATE outbox SET sent=1 WHERE id=?", r["id"])
    await asyncio.to_thread(_refresh_guest, chat_id)
    return [{"text": r["text"], "buttons": json.loads(r["buttons"]) if r["buttons"] else []} for r in rows]


class DecideIn(BaseModel):
    approval_id: int
    approve: bool


@app.post("/api/decide")
async def decide(d: DecideIn):
    """Кнопка владельца на стенде. Проверка, что решает владелец, внутри svc.decide."""
    if STAND_OWNER >= 0:
        raise HTTPException(403, "роль владельца на стенде выключена")
    return {"text": await asyncio.to_thread(svc.decide, d.approval_id, STAND_OWNER, d.approve)}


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
        "stand_owner": STAND_OWNER,
        "demo": {"ready": demo.ready(), "seeded": bool(db.one("SELECT id FROM clients WHERE chat_id<=-9000 AND chat_id>-9100"))},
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
