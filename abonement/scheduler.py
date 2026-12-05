"""Расписание: предупредить заранее, списать в срок, повторить после отказа банка.

ЮKassa не ведёт расписание автоплатежей, это делает сервис. На стенде дни можно
перематывать кнопкой, чтобы показать месяц работы за минуту.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from .guard import Blocked
from .owner import weekly_digest
from .service import Service, fmt, rub

log = logging.getLogger(__name__)


def tick(svc: Service, day: date) -> None:
    db = svc.db
    last = db.one("SELECT value FROM settings WHERE key='last_tick'")
    if last and date.fromisoformat(last["value"]) >= day:
        return
    db.run("INSERT OR REPLACE INTO settings(key, value) VALUES ('last_tick', ?)", day.isoformat())

    for sub in db.all("SELECT * FROM subscriptions WHERE status IN ('active','past_due','paused')"):
        try:
            _tick_one(svc, sub, day)
        except Exception as e:
            # Сбой на одном абонементе не должен оставить остальных без предупреждений и списаний.
            log.exception("расписание, абонемент %s", sub["id"])
            db.log(sub["profile"], "scheduler", "сбой, повторим завтра", str(e)[:200], sub["id"])

    for profile in svc.profiles.values():
        try:
            text = weekly_digest(svc, profile, day)
        except Exception:
            log.exception("сводка владельцу %s", profile.id)
            continue
        if text:
            for owner in profile.owner_chat_ids:
                db.send(owner, text)
            db.log(profile.id, "agent", "сводка владельцу за неделю", text.splitlines()[1][:200])


def _tick_one(svc: Service, sub, day: date) -> None:
    db = svc.db
    profile = svc.profiles[sub["profile"]]
    chat = svc.chat_of(sub)

    if sub["status"] == "paused" and sub["paused_until"] and date.fromisoformat(sub["paused_until"]) <= day:
        db.run("UPDATE subscriptions SET status='active', paused_until=NULL WHERE id=?", sub["id"])
        db.log(sub["profile"], "scheduler", "пауза закончилась", "", sub["id"])
        db.send(chat, "Пауза закончилась, ждём вас на занятиях!")
        sub = svc.sub(sub["id"])

    if not sub["autopay"] or not sub["next_charge_date"]:
        return
    due = date.fromisoformat(sub["next_charge_date"])

    if sub["status"] == "active" and due - timedelta(days=profile.rules.warn_days_before) == day:
        amount = profile.tariff(sub["tariff_id"]).price
        db.log(sub["profile"], "scheduler", "предупреждение о списании", f"{rub(amount)} ₽ {fmt(due)}", sub["id"])
        db.send(
            chat,
            f"Напоминаю: {fmt(due)} спишу {rub(amount)} ₽ за следующий месяц абонемента. "
            "Если планы поменялись, просто напишите, поставлю паузу или отключу продление.",
        )

    if sub["status"] == "active" and due <= day:
        _charge(svc, sub, due)
    elif sub["status"] == "past_due" and (day - due).days in profile.rules.retry_days:
        db.log(sub["profile"], "scheduler", "повторная попытка списания", f"день {(day - due).days}", sub["id"])
        _charge(svc, sub, due)


def _charge(svc: Service, sub, period: date) -> None:
    try:
        svc.autopay(sub["id"], period)
    except Blocked as e:
        svc.db.log(sub["profile"], "guard", "списание заблокировано", str(e), sub["id"])


def rewind(svc: Service, days: int) -> date:
    day = svc.db.today()
    for _ in range(days):
        day += timedelta(days=1)
        svc.db.set_today(day)
        tick(svc, day)
    return day
