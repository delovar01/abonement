"""Демо-студия для показа: несколько клиентов с оплаченным месяцем, у одного карта, на которой не пройдёт автоплатёж.

Платежи настоящие, в тестовом магазине: первый месяц списывается автоплатежом по сохранённой тестовой карте,
с чеком. Способы оплаты берутся из .env (DEMO_METHOD_OK, DEMO_METHOD_DECLINE и DEMO_DECLINE_PAYMENT): это карты,
которыми один раз заплатили на странице ЮKassa. После «Перемотать месяц» видно, как агент предупреждает, списывает,
договаривается с должником и сам присылает владельцу сводку.
"""

from __future__ import annotations

from datetime import timedelta

from . import config
from .service import Service, add_month, now

# имя, профиль, тариф, сколько дней назад начался оплаченный месяц, карта с отказом
CLIENTS = [
    ("Ирина Иванова", "yoga", "m8", 28, False),
    ("Игорь Смирнов", "yoga", "m8", 25, True),
    ("Дмитрий Петров", "yoga", "m12", 20, False),
    ("Елена Кузнецова", "yoga", "unlim", 12, False),
    ("Ольга Соколова", "yoga", "m8", 6, False),
    ("Кирилл Новиков", "english", "l4", 24, False),
    ("Софья Морозова", "english", "l8", 10, False),
]


def ready() -> bool:
    return bool(
        config.env("DEMO_METHOD_OK", "") and config.env("DEMO_METHOD_DECLINE", "") and config.env("DEMO_DECLINE_PAYMENT", "")
    )


def seed(svc: Service) -> dict:
    """Завести демо-клиентов. Повторный вызов ничего не делает: клиенты с этими именами уже есть."""
    if not ready():
        return {"error": "демо не настроено: нет тестовых карт в .env"}
    db = svc.db
    if db.one("SELECT id FROM clients WHERE chat_id<=-9000 AND chat_id>-9100"):
        return {"ok": True, "note": "демо-клиенты уже есть"}
    ok_method = config.env("DEMO_METHOD_OK")
    bad_method = config.env("DEMO_METHOD_DECLINE")
    today = db.today()
    made = 0
    for i, (name, profile_id, tariff_id, days_ago, declines) in enumerate(CLIENTS):
        profile = svc.profiles[profile_id]
        tariff = profile.tariff(tariff_id)
        chat = -9000 - i
        db.run(
            "INSERT INTO clients(profile, chat_id, name, email) VALUES (?,?,?,?)",
            profile_id,
            chat,
            name,
            f"client{i + 1}@example.ru",
        )
        client = db.one("SELECT id FROM clients WHERE chat_id=?", chat)
        period = today - timedelta(days=days_ago)
        sub_id = db.run(
            "INSERT INTO subscriptions(client_id, profile, tariff_id, price, lessons, status, payment_method_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            client["id"],
            profile_id,
            tariff_id,
            str(tariff.price),
            tariff.lessons,
            "active",
            bad_method if declines else ok_method,
            now(),
        )
        if declines:
            # Эта карта оплатила первый месяц на странице ЮKassa, а на автоплатеже банк её отклонит.
            db.run(
                "INSERT INTO charges(sub_id, period, kind, payment_id, amount, status, created_at) VALUES (?,?,?,?,?,?,?)",
                sub_id,
                period.isoformat(),
                "first",
                config.env("DEMO_DECLINE_PAYMENT"),
                str(tariff.price),
                "succeeded",
                now(),
            )
            db.run(
                "UPDATE subscriptions SET period_start=?, next_charge_date=? WHERE id=?",
                period.isoformat(),
                add_month(period).isoformat(),
                sub_id,
            )
        else:
            svc.autopay(sub_id, period)
        made += 1
    db.log("yoga", "scheduler", "демо-студия готова", f"клиентов: {made}")
    return {"ok": True, "clients": made}
