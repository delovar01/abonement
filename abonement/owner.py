"""Владелец тоже говорит с агентом: сколько собрали, кто не заплатил, сходится ли с кассой, что ждёт решения.

Владелец определяется по аккаунту (chat_id из профиля), а не по словам в чате. Согласовать возврат
может только он, и сумму он не вводит: она уже посчитана предохранителем при заявке.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from .guard import Blocked
from .kassa import KassaError
from .service import STATUS_RU, Service, fmt, rub


def _fn(name: str, description: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": props or {}, "required": required or []},
        },
    }


OWNER_TOOLS = [
    _fn(
        "report",
        "Сводка по деньгам и клиентам за последние дни: сколько получено, сколько вернули, сколько активных абонементов, "
        "сколько не оплатили, сколько отказались от автосписаний.",
        {"days": {"type": "integer", "description": "за сколько дней, по умолчанию 30"}},
    ),
    _fn("debtors", "Кто не оплатил очередной месяц: имя, с какого дня долг, почему не прошло списание."),
    _fn("pending_approvals", "Заявки на возврат, которые ждут решения владельца: номер, клиент, сумма, причина."),
    _fn(
        "decide",
        "Одобрить или отклонить заявку на возврат по её номеру. Вызывать только когда владелец ясно сказал, по какой заявке и что решил.",
        {"approval_id": {"type": "integer"}, "approve": {"type": "boolean"}},
        ["approval_id", "approve"],
    ),
    _fn("reconcile", "Сверить списания из базы с платежами в ЮKassa (get_payments): всё ли сходится по суммам и статусам."),
    _fn("churn_reasons", "Почему клиенты отказываются от продления: их слова дословно."),
    _fn(
        "refund_client",
        "Подготовить возврат клиенту по просьбе владельца, например «верни Ивановой за неделю» или «Петрову за два занятия». "
        "Сумму считает код по цене занятия, владелец подтверждает кнопкой.",
        {
            "client": {"type": "string", "description": "имя или фамилия клиента, как назвал владелец"},
            "lessons": {"type": "integer", "description": "сколько занятий вернуть, если владелец назвал занятия"},
            "weeks": {"type": "integer", "description": "за сколько недель вернуть, если владелец назвал недели"},
            "reason": {"type": "string", "description": "причина словами владельца"},
        },
        ["client"],
    ),
]


def owner_prompt(svc: Service, profile) -> str:
    return f"""Ты помощник владельца: {profile.name}. Владелец: {profile.owner_name}, пишет тебе сам.
Отвечай коротко, по-русски, без markdown. Цифры бери только из ответов функций и называй их: сколько, на какую сумму, сколько проверено.
Сегодня {svc.db.today():%d.%m.%Y}. Порог возврата без согласования: {rub(profile.rules.auto_refund_limit)} ₽.
Если владелец просит одобрить или отклонить возврат и не назвал номер, сначала покажи pending_approvals.
Если владелец просит вернуть деньги клиенту, вызови refund_client: сумму посчитает код, а владелец подтвердит кнопкой. Скажи, что кнопка пришла.
Списаний ты не создаёшь."""


def run_owner_tool(svc: Service, profile, chat_id: int, name: str, args: dict) -> dict:
    db = svc.db
    pid = profile.id
    if name == "report":
        days = int(args.get("days") or 30)
        since = (db.today() - timedelta(days=max(1, min(days, 366)))).isoformat()
        paid = db.one(
            "SELECT COALESCE(SUM(CAST(ch.amount AS REAL)),0) AS s, COUNT(*) AS n FROM charges ch "
            "JOIN subscriptions s ON s.id=ch.sub_id WHERE s.profile=? AND ch.status='succeeded' AND ch.period>=?",
            pid,
            since,
        )
        refunded = db.one(
            "SELECT COALESCE(SUM(CAST(r.amount AS REAL)),0) AS s, COUNT(*) AS n FROM refunds r "
            "JOIN subscriptions s ON s.id=r.sub_id WHERE s.profile=? AND r.status='succeeded'",
            pid,
        )
        by_status = {
            r["status"]: r["n"]
            for r in db.all("SELECT status, COUNT(*) AS n FROM subscriptions WHERE profile=? GROUP BY status", pid)
        }
        autopay_off = db.one("SELECT COUNT(*) AS n FROM subscriptions WHERE profile=? AND autopay=0 AND status!='pending'", pid)[
            "n"
        ]
        guard = db.one("SELECT COUNT(*) AS n FROM journal WHERE profile=? AND actor='guard'", pid)["n"]
        return {
            "period_days": days,
            "received_rub": rub(paid["s"]),
            "payments": paid["n"],
            "refunded_rub": rub(refunded["s"]),
            "refunds": refunded["n"],
            "subscriptions": {STATUS_RU.get(k, k): v for k, v in by_status.items()},
            "autopay_off": autopay_off,
            "guard_stops": guard,
        }
    if name == "debtors":
        rows = db.all(
            "SELECT s.id, c.name, s.next_charge_date, "
            "(SELECT reason FROM charges WHERE sub_id=s.id AND status='canceled' ORDER BY id DESC LIMIT 1) AS reason "
            "FROM subscriptions s JOIN clients c ON c.id=s.client_id WHERE s.profile=? AND s.status='past_due'",
            pid,
        )
        return {
            "debtors": [
                {"client": r["name"] or "без имени", "since": fmt(r["next_charge_date"]), "reason": r["reason"] or ""}
                for r in rows
            ]
        }
    if name == "pending_approvals":
        rows = db.all(
            "SELECT a.id, a.amount, a.payload, c.name FROM approvals a JOIN subscriptions s ON s.id=a.sub_id "
            "JOIN clients c ON c.id=s.client_id WHERE a.profile=? AND a.status='pending' ORDER BY a.id",
            pid,
        )
        return {
            "approvals": [
                {
                    "id": r["id"],
                    "client": r["name"] or "без имени",
                    "amount_rub": rub(r["amount"]),
                    "reason": json.loads(r["payload"]).get("reason", ""),
                }
                for r in rows
            ]
        }
    if name == "decide":
        appr = db.one("SELECT profile FROM approvals WHERE id=?", int(args.get("approval_id", 0)))
        if not appr or appr["profile"] != pid:
            return {"error": "нет такой заявки в этой студии"}
        return {"result": svc.decide(int(args["approval_id"]), chat_id, bool(args.get("approve")))}
    if name == "reconcile":
        return reconcile(svc, pid)
    if name == "churn_reasons":
        rows = db.all(
            "SELECT c.name, s.cancel_quote FROM subscriptions s JOIN clients c ON c.id=s.client_id "
            "WHERE s.profile=? AND s.cancel_quote IS NOT NULL ORDER BY s.id DESC LIMIT 20",
            pid,
        )
        return {"reasons": [{"client": r["name"] or "без имени", "words": r["cancel_quote"]} for r in rows]}
    if name == "refund_client":
        lessons = int(args.get("lessons") or 0)
        weeks = int(args.get("weeks") or 0)
        if not lessons and weeks:
            subs = svc.find_clients(pid, str(args.get("client", "")))
            per_month = profile.tariff(subs[0]["tariff_id"]).lessons if len(subs) == 1 else None
            lessons = max(1, round((per_month or 0) * weeks / 4)) if per_month else 0
        if lessons <= 0:
            return {"error": "уточните, за сколько занятий или недель вернуть"}
        try:
            return svc.owner_refund(pid, chat_id, str(args.get("client", "")), lessons, str(args.get("reason", "")))
        except Blocked as e:
            return {"blocked": str(e)}
    return {"error": f"нет функции {name}"}


def _n(k: int, one: str, few: str, many: str) -> str:
    k10, k100 = k % 10, k % 100
    word = one if k10 == 1 and k100 != 11 else few if 2 <= k10 <= 4 and not 12 <= k100 <= 14 else many
    return f"{k} {word}"


def format_owner(name: str, result: dict) -> str | None:
    """Ответ владельцу собирает код, а не модель: имена, суммы и числа берутся прямо из данных.

    Модель только выбирает, какую справку взять. Так она не может перепутать должника или сумму.
    """
    if "error" in result:
        return f"Не получилось: {result['error']}."
    if "blocked" in result:
        return f"Не сделал: {result['blocked']}."
    if name == "report":
        subs = ", ".join(f"{k}: {v}" for k, v in result["subscriptions"].items()) or "пока нет"
        days = _n(result["period_days"], "день", "дня", "дней")
        pays = _n(result["payments"], "платёж", "платежа", "платежей")
        lines = [
            f"За {days} поступило {result['received_rub']} ₽, {pays}.",
            f"Возвращено {result['refunded_rub']} ₽, {_n(result['refunds'], 'возврат', 'возврата', 'возвратов')}.",
            f"Абонементы: {subs}.",
            f"Отказались от автосписания: {result['autopay_off']}.",
        ]
        if result["guard_stops"]:
            lines.append(f"Предохранитель остановил подозрительных действий: {result['guard_stops']}.")
        return "\n".join(lines)
    if name == "debtors":
        if not result["debtors"]:
            return "Должников нет, все оплатили."
        rows = [
            f"{d['client']}, не оплачено с {d['since']}" + (f": {d['reason']}" if d["reason"] else "") for d in result["debtors"]
        ]
        return "Не оплатили:\n" + "\n".join(rows) + "\nАгент сам напомнил им и повторит списание."
    if name == "pending_approvals":
        if not result["approvals"]:
            return "Заявок на ваше решение нет."
        rows = [
            f"Заявка {a['id']}: {a['client']}, {a['amount_rub']} ₽" + (f", {a['reason']}" if a["reason"] else "")
            for a in result["approvals"]
        ]
        return "Ждут вашего решения:\n" + "\n".join(rows) + "\nРешите кнопкой под заявкой: деньги уйдут только после неё."
    if name == "decide":
        return f"Готово, {result['result']}."
    if name == "reconcile":
        if not result.get("checked"):
            return "Списаний пока нет, сверять нечего."
        text = f"Сверил с кассой {_n(result['checked'], 'списание', 'списания', 'списаний')}: совпало {result['match']}."
        for m in result["mismatch"]:
            text += f"\nНе сходится {m['payment_id']}: у нас {m['ours']}, в кассе {m['kassa']}."
        if result["not_in_last_100"]:
            text += f"\nНе нашёл среди последних ста платежей кассы: {result['not_in_last_100']}."
        if not result["mismatch"] and not result["not_in_last_100"]:
            text += " Всё сходится."
        return text
    if name == "churn_reasons":
        if not result["reasons"]:
            return "От автосписаний пока никто не отказывался."
        return "Почему отказывались:\n" + "\n".join(f"{r['client']}: «{r['words']}»" for r in result["reasons"])
    if name == "refund_client":
        return (
            f"Возврат клиенту {result['client']}: {rub(result['amount'])} ₽, по цене занятия из тарифа. "
            "Нажмите «Вернуть» под сообщением, без кнопки деньги не уйдут."
        )
    return None


# Что сервис сделал сам, без человека: строки журнала, которые попадают в недельную сводку.
_DONE_BY_AGENT = {
    "предупреждение о списании": "предупредил о списании",
    "автосписание прошло, чек отправлен": "списал по карте с чеком",
    "повторная попытка списания": "повторил списание после отказа банка",
    "оплачено, карта сохранена, чек отправлен": "оформил новых абонементов",
    "отказ от автосписаний принят (ст. 16.1 ЗоЗПП)": "принял отказов от автосписаний",
    "возврат с чеком": "сделал возвратов с чеком",
}


def weekly_digest(svc: Service, profile, day) -> str | None:
    """Раз в неделю агент сам пишет владельцу, что произошло, не дожидаясь вопроса."""
    key = f"digest:{profile.id}"
    last = svc.db.get(key)
    if last is None:
        svc.db.put(key, day.isoformat())
        return None
    since = date.fromisoformat(last)
    if (day - since).days < 7:
        return None
    svc.db.put(key, day.isoformat())
    pid = profile.id
    rows = svc.db.all(
        "SELECT action, COUNT(*) AS n FROM journal WHERE profile=? AND sim_date>? AND sim_date<=? GROUP BY action",
        pid,
        since.isoformat(),
        day.isoformat(),
    )
    counts = {r["action"]: r["n"] for r in rows}
    paid = svc.db.one(
        "SELECT COALESCE(SUM(CAST(ch.amount AS REAL)),0) AS s, COUNT(*) AS n FROM charges ch JOIN subscriptions s ON s.id=ch.sub_id "
        "WHERE s.profile=? AND ch.status='succeeded' AND ch.period>? AND ch.period<=?",
        pid,
        since.isoformat(),
        day.isoformat(),
    )
    debtors = [
        r["name"] or "без имени"
        for r in svc.db.all(
            "SELECT c.name FROM subscriptions s JOIN clients c ON c.id=s.client_id WHERE s.profile=? AND s.status='past_due'", pid
        )
    ]
    waiting = svc.db.one("SELECT COUNT(*) AS n FROM approvals WHERE profile=? AND status='pending'", pid)["n"]
    done = [f"{label}: {counts[a]}" for a, label in _DONE_BY_AGENT.items() if counts.get(a)]
    lines = [f"{profile.name}. {profile.owner_name}, сводка за неделю {since + timedelta(days=1):%d.%m}–{day:%d.%m}."]
    lines.append(
        f"Поступило {rub(paid['s'])} ₽, платежей с чеком: {paid['n']}." if paid["n"] else "Списаний на этой неделе не было."
    )
    if done:
        lines.append("Сделал сам: " + "; ".join(done) + ".")
    lines.append("Не оплатили: " + ", ".join(debtors) + "." if debtors else "Должников нет.")
    if waiting:
        lines.append(f"Ждут вашего решения заявок: {waiting}.")
    return "\n".join(lines)


def reconcile(svc: Service, profile_id: str) -> dict:
    """Сверка с кассой: каждое наше списание ищется в get_payments, статус и сумма должны совпасть."""
    ours = svc.db.all(
        "SELECT ch.payment_id, ch.amount, ch.status FROM charges ch JOIN subscriptions s ON s.id=ch.sub_id "
        "WHERE s.profile=? AND ch.payment_id IS NOT NULL",
        profile_id,
    )
    if not ours:
        return {"checked": 0, "note": "списаний пока нет"}
    try:
        items = svc.kassa.call("get_payments", {"limit": 100}).get("items", [])
    except KassaError as e:
        return {"error": f"касса не ответила: {e}"[:200]}
    kassa = {p["id"]: p for p in items}
    ok, mismatch, missing = 0, [], []
    for row in ours:
        p = kassa.get(row["payment_id"])
        if not p:
            missing.append(row["payment_id"])
            continue
        same_status = p["status"] == row["status"]
        same_amount = abs(float(p["amount"]["value"]) - float(row["amount"])) < 0.01
        if same_status and same_amount:
            ok += 1
        else:
            mismatch.append({"payment_id": row["payment_id"], "ours": row["status"], "kassa": p["status"]})
    return {
        "checked": len(ours),
        "match": ok,
        "mismatch": mismatch,
        "not_in_last_100": len(missing),
    }
