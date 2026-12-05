"""Студия на 100 абонементов, оформление и два продления: что делает сервис сам и что остаётся владельцу.

Модель здесь не участвует: события клиентов (отказ, пауза, пропуски) подаются прямо в сервис,
точность их понимания моделью меряет eval/run_eval.py. Касса подставная. Итог в eval/ekonomika.md.

    uv run python -m eval.ekonomika
"""

from __future__ import annotations

import os
import random
import sys
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from abonement import profiles, scheduler
from abonement.db import DB
from abonement.guard import Blocked
from abonement.service import Service, rub
from tests.fake_kassa import FakeKassa

OWNER = 111
N = 100
# Допущения о клиентах за месяц. Это не данные студии, а сценарий, их легко поменять.
DECLINE, CANCEL, PAUSE, RECALC = 0.08, 0.10, 0.05, 0.10
# Ручная работа админа без сервиса, действий на событие.
MANUAL = {
    "платёж в месяц": 3,  # написать реквизиты, найти перевод, выбить чек
    "должник": 3,  # два напоминания и проверка
    "отказ или пауза": 2,  # переписка и пометка в таблице
    "возврат": 3,  # посчитать, перевести, чек на возврат
}
MINUTES_PER_ACTION = 2
# Публичный тариф ЮKassa на 06.12.2026, yookassa.ru/fees: карты 2,8% и 1% за «Чеки от ЮKassa».
FEE_CARD, FEE_RECEIPT = Decimal("0.028"), Decimal("0.01")
# Предлагаемая цена сервиса для студии в месяц.
PRICE = 1490


def plural(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "нажатие"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "нажатия"
    return "нажатий"


def main() -> None:
    random.seed(7)
    os.environ["OWNER_CHAT_IDS"] = str(OWNER)
    os.environ["STAND_OWNER_ID"] = "0"
    kassa = FakeKassa()
    svc = Service(DB(":memory:"), kassa, profiles.load_all(ROOT / "profiles"))
    svc.db.set_today(date(2026, 12, 5))
    tariffs = ["m8"] * 50 + ["m12"] * 30 + ["unlim"] * 20

    subs = []
    for i in range(N):
        chat = 1000 + i
        svc.client("yoga", chat, f"Клиент {i}")
        pid = svc.start_subscription("yoga", chat, tariffs[i], f"c{i}@example.ru").rsplit("/", 1)[1]
        kassa.pay(pid, method=f"pm-{i}")
        sub = svc.current_sub(svc.client("yoga", chat)["id"])
        svc.refresh_pending(sub["id"])
        subs.append(sub["id"])

    events = Counter()
    for sid in subs:
        sub = svc.sub(sid)
        r = random.random()
        if r < CANCEL:
            svc.cancel_autopay(sid, "больше не будем ходить")
            events["отказ или пауза"] += 1
        elif r < CANCEL + PAUSE:
            svc.pause(sid, 14)
            events["отказ или пауза"] += 1
        elif r < CANCEL + PAUSE + DECLINE:
            kassa.declined_methods.add(sub["payment_method_id"])
        if random.random() < RECALC and sub["tariff_id"] != "unlim":
            try:
                svc.recalc(sid, random.randint(1, 4), "болел")
                events["просьба о перерасчёте"] += 1
            except Blocked:
                pass

    approvals = svc.db.all("SELECT * FROM approvals WHERE status='pending'")
    for a in approvals:
        svc.decide(a["id"], OWNER, True)

    scheduler.rewind(svc, 62)

    # Половина должников платит по ссылке, которую агент присылает в переписке.
    debtors = svc.db.all("SELECT id FROM subscriptions WHERE status='past_due'")
    paid_by_link = 0
    for row in debtors[: len(debtors) // 2]:
        url = svc.pay_by_link(row["id"])
        kassa.pay(url.rsplit("/", 1)[1], method="pm-new")
        svc.refresh_pending(row["id"])
        paid_by_link += 1

    journal = Counter(r["actor"] for r in svc.db.all("SELECT actor FROM journal"))
    actions = Counter(r["action"] for r in svc.db.all("SELECT action FROM journal WHERE actor IN ('scheduler','kassa','guard')"))
    payments = [p for p in kassa.payments.values() if p["status"] == "succeeded"]
    money = sum(Decimal(p["amount"]["value"]) for p in payments)
    refunds = len(kassa.refunds)
    owner_actions = len(approvals)
    ever_debtors = len({r["sub_id"] for r in svc.db.all("SELECT sub_id FROM charges WHERE status='canceled'")})

    manual = Counter()
    manual["платёж в месяц"] = len(payments) * MANUAL["платёж в месяц"]
    manual["должник"] = ever_debtors * MANUAL["должник"]
    manual["отказ или пауза"] = events["отказ или пауза"] * MANUAL["отказ или пауза"]
    manual["возврат"] = refunds * MANUAL["возврат"]
    manual_total = sum(manual.values())

    month = (money / 3).quantize(Decimal(1))
    fee = (month * (FEE_CARD + FEE_RECEIPT)).quantize(Decimal(1))
    hours = manual_total * MINUTES_PER_ACTION / 180

    lines = [
        "# Студия на 100 абонементов: оформление и два продления",
        "",
        "Профиль «Студия йоги», тарифы 50 × 4000, 30 × 5400, 20 × 6500 ₽. Касса подставная, модель не участвует.",
        (
            f"Допущения на месяц: отказ карты {DECLINE:.0%}, отказ от продления {CANCEL:.0%}, пауза {PAUSE:.0%}, "
            f"просьба о перерасчёте {RECALC:.0%}. Половина должников платит по ссылке из переписки."
        ),
        "",
        "## Что сделал сервис сам",
        "",
        "| Что | Сколько |",
        "|---|---|",
        f"| Платежей с чеком | {len(payments)} на {rub(money)} ₽ |",
        f"| Предупреждений о списании | {actions['предупреждение о списании']} |",
        f"| Повторных попыток списания | {actions['повторная попытка списания']} |",
        f"| Должников за период | {ever_debtors}, из них заплатили по ссылке {paid_by_link} |",
        f"| Отказов и пауз выполнено | {events['отказ или пауза']} |",
        f"| Возвратов с чеком | {refunds} |",
        f"| Записей в журнале | {sum(journal.values())} |",
        "",
        "## Что осталось владельцу",
        "",
        f"Решить {owner_actions} заявки на возврат выше порога 1000 ₽ за месяц, по кнопке на каждую. Больше ничего.",
        "",
        "## Если делать руками",
        "",
        "| Работа | Действий на событие | Действий |",
        "|---|---|---|",
    ]
    for k, v in manual.items():
        lines.append(f"| {k} | {MANUAL[k]} | {v} |")
    lines += [
        f"| **Итого** | | **{manual_total}** |",
        "",
        (
            f"При {MINUTES_PER_ACTION} минутах на действие это {manual_total * MINUTES_PER_ACTION / 60:.0f} часов "
            f"за три расчётных месяца, около {manual_total * MINUTES_PER_ACTION / 180:.0f} часов в месяц. "
            f"С сервисом у владельца за то же время {owner_actions} {plural(owner_actions)}."
        ),
        "",
        "Числа действий на событие это оценка, а не замер у живой студии. Скрипт открытый, допущения меняются в начале файла.",
        "",
        "## Деньги",
        "",
        "| Что | В месяц |",
        "|---|---|",
        f"| Оборот студии через ЮKassa | {rub(month)} ₽ |",
        f"| Доход ЮKassa по публичному тарифу (карты 2,8% + чеки 1%) | {rub(fee)} ₽ |",
        f"| То же на 100 таких студий | {rub(fee * 100)} ₽ |",
        f"| Цена сервиса для студии | {rub(PRICE)} ₽ |",
        f"| Работа админа, которую забирает сервис | около {hours:.0f} часов |",
        "",
        (
            f"Подписка окупается для студии, если час работы админа стоит дороже {PRICE / hours:.0f} ₽. "
            "Комиссию за приём карт и чеки студия, работающая по закону, платит и сейчас, сервис её не меняет. "
            "Студия, которая собирает деньги переводом на карту админа, получает чеки и автосписания вместо серых переводов, "
            "а ЮKassa получает оборот, который сейчас идёт мимо неё."
        ),
    ]
    (Path(__file__).parent / "ekonomika.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
