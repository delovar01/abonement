"""Владелец тоже говорит с агентом: сколько собрали, кто не заплатил, сходится ли с кассой, что ждёт решения.

Владелец определяется по аккаунту (chat_id из профиля), а не по словам в чате. Согласовать возврат
может только он, и сумму он не вводит: она уже посчитана предохранителем при заявке.
"""

from __future__ import annotations

import json
from datetime import timedelta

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
]


def owner_prompt(svc: Service, profile) -> str:
    return f"""Ты помощник владельца: {profile.name}. Владелец: {profile.owner_name}, пишет тебе сам.
Отвечай коротко, по-русски, без markdown. Цифры бери только из ответов функций и называй их: сколько, на какую сумму, сколько проверено.
Сегодня {svc.db.today():%d.%m.%Y}. Порог возврата без согласования: {rub(profile.rules.auto_refund_limit)} ₽.
Если владелец просит одобрить или отклонить возврат и не назвал номер, сначала покажи pending_approvals.
Новых возвратов и списаний ты не создаёшь: деньги клиентам двигаются только по правилам студии и по заявкам."""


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
    return {"error": f"нет функции {name}"}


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
