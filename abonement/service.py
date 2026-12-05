"""Действия с абонементами. Каждое денежное действие: предохранитель, потом MCP ЮKassa, потом журнал."""

from __future__ import annotations

import calendar
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx

from . import guard
from .db import DB
from .kassa import KassaError, money
from .profiles import Profile

# Сбой связи с кассой: ответа нет, и неизвестно, прошла ли операция.
NETWORK = (KassaError, httpx.HTTPError)

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def add_month(d: date) -> date:
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def rub(value) -> str:
    v = Decimal(str(value))
    return f"{v:,.0f}".replace(",", " ") if v == v.to_integral() else f"{v:,.2f}".replace(",", " ")


class Service:
    def __init__(self, db: DB, kassa, profiles: dict[str, Profile]):
        self.db = db
        self.kassa = kassa
        self.profiles = profiles

    # ---------- клиенты ----------

    def client(self, profile_id: str, chat_id: int, name: str | None = None):
        row = self.db.one("SELECT * FROM clients WHERE profile=? AND chat_id=?", profile_id, chat_id)
        if row:
            return row
        self.db.run("INSERT INTO clients(profile, chat_id, name) VALUES (?,?,?)", profile_id, chat_id, name)
        return self.db.one("SELECT * FROM clients WHERE profile=? AND chat_id=?", profile_id, chat_id)

    def current_sub(self, client_id: int):
        return self.db.one(
            "SELECT * FROM subscriptions WHERE client_id=? AND status!='cancelled' ORDER BY id DESC LIMIT 1", client_id
        ) or self.db.one("SELECT * FROM subscriptions WHERE client_id=? ORDER BY id DESC LIMIT 1", client_id)

    def sub(self, sub_id: int):
        return self.db.one("SELECT * FROM subscriptions WHERE id=?", sub_id)

    def chat_of(self, sub) -> int:
        return self.db.one("SELECT chat_id FROM clients WHERE id=?", sub["client_id"])["chat_id"]

    def email_of(self, sub) -> str:
        return self.db.one("SELECT email FROM clients WHERE id=?", sub["client_id"])["email"]

    def describe(self, sub) -> str:
        if not sub:
            return "абонемента нет"
        p = self.profiles[sub["profile"]]
        t = p.tariff(sub["tariff_id"])
        parts = [f"тариф «{t.name}», {rub(t.price)} ₽", f"статус: {STATUS_RU.get(sub['status'], sub['status'])}"]
        if sub["status"] in ("active", "past_due", "paused"):
            parts.append("автосписание включено" if sub["autopay"] else "автосписание отключено")
            if sub["next_charge_date"] and sub["autopay"]:
                parts.append(f"следующее списание {fmt(sub['next_charge_date'])}")
            if t.lessons:
                parts.append(f"занятий использовано {sub['lessons_used']} из {t.lessons}")
        if sub["paused_until"] and sub["status"] == "paused":
            parts.append(f"пауза до {fmt(sub['paused_until'])}")
        return "; ".join(parts)

    # ---------- чек ----------

    def _receipt(self, profile: Profile, email: str, description: str, amount: Decimal) -> dict:
        return {
            "customer": {"email": email},
            "internet": True,
            "tax_system_code": profile.tax_system_code,
            "items": [
                {
                    "description": description[:128],
                    "quantity": 1,
                    "measure": "piece",
                    "amount": money(amount),
                    "vat_code": profile.vat_code,
                    "payment_mode": "full_payment",
                    "payment_subject": "service",
                }
            ],
        }

    # ---------- оформление ----------

    def start_subscription(self, profile_id: str, chat_id: int, tariff_id: str, email: str) -> str:
        """Создать абонемент и платёж с сохранением карты. Возвращает ссылку на оплату."""
        profile = self.profiles[profile_id]
        tariff = profile.tariff(tariff_id)
        email = (email or "").strip()
        if not EMAIL.match(email):
            raise guard.Blocked("для чека нужна почта в виде name@example.ru")
        client = self.client(profile_id, chat_id)
        self.db.run("UPDATE clients SET email=? WHERE id=?", email, client["id"])
        existing = self.current_sub(client["id"])
        if existing and existing["status"] in ("active", "past_due", "paused"):
            raise guard.Blocked("у клиента уже есть действующий абонемент")
        if existing and existing["status"] == "pending":
            self.db.run("UPDATE subscriptions SET status='cancelled' WHERE id=?", existing["id"])

        today = self.db.today()
        sub_id = self.db.run(
            "INSERT INTO subscriptions(client_id, profile, tariff_id, price, lessons, status, created_at) VALUES (?,?,?,?,?,?,?)",
            client["id"],
            profile_id,
            tariff_id,
            str(tariff.price),
            tariff.lessons,
            "pending",
            now(),
        )
        desc = f"{profile.name}: {tariff.name}"
        payment = self.kassa.call(
            "create_payment",
            {
                "amount": money(tariff.price),
                "description": desc[:128],
                "save_payment_method": "required",
                "receipt": self._receipt(profile, email, tariff.name, tariff.price),
            },
        )
        self.db.run(
            "INSERT INTO charges(sub_id, period, kind, payment_id, amount, status, created_at) VALUES (?,?,?,?,?,?,?)",
            sub_id,
            today.isoformat(),
            "first",
            payment["id"],
            str(tariff.price),
            "pending",
            now(),
        )
        self.db.log(profile_id, "kassa", "платёж с сохранением карты", f"{rub(tariff.price)} ₽, {payment['id']}", sub_id)
        return payment["confirmation_url"]

    def refresh_pending(self, sub_id: int) -> str:
        """Проверить в ЮKassa платежи по ссылке. Возвращает статус последнего."""
        status = "none"
        for ch in self.db.all("SELECT * FROM charges WHERE sub_id=? AND status='pending' AND kind IN ('first','link')", sub_id):
            p = self.kassa.call("get_payment", {"id": ch["payment_id"]})
            status = p["status"]
            if status in ("succeeded", "canceled"):
                self._settle(ch, p)
        return status

    def _settle(self, ch, payment: dict) -> None:
        sub = self.sub(ch["sub_id"])
        profile = self.profiles[sub["profile"]]
        self.db.run("UPDATE charges SET status=? WHERE id=?", payment["status"], ch["id"])
        if payment["status"] != "succeeded":
            self.db.log(sub["profile"], "kassa", "оплата по ссылке не прошла", payment["id"], sub["id"])
            return
        if sub["status"] == "cancelled":
            # Клиент оплатил старую ссылку, хотя уже оформил другой абонемент: деньги возвращаем целиком.
            self.db.log(sub["profile"], "guard", "оплата по устаревшей ссылке, возвращаем", f"{rub(ch['amount'])} ₽", sub["id"])
            self._refund(sub, Decimal(ch["amount"]), payment["id"], "оплата по устаревшей ссылке")
            self.db.send(
                self.chat_of(sub),
                f"Пришла оплата {rub(ch['amount'])} ₽ по старой ссылке, а абонемент уже оформлен по новой. Вернула эти деньги на карту.",
            )
            return
        self.db.put(f"postponed:{sub['id']}", None)
        method = payment.get("payment_method_id") or sub["payment_method_id"]
        start = date.fromisoformat(ch["period"])
        self.db.run(
            "UPDATE subscriptions SET status='active', payment_method_id=?, period_start=?, next_charge_date=?, lessons_used=0 WHERE id=?",
            method,
            start.isoformat(),
            add_month(start).isoformat(),
            sub["id"],
        )
        self.db.log(sub["profile"], "kassa", "оплачено, карта сохранена, чек отправлен", f"{rub(ch['amount'])} ₽", sub["id"])
        self.db.send(
            self.chat_of(sub),
            f"Оплата {rub(ch['amount'])} ₽ прошла, чек придёт на почту. Абонемент действует до {fmt(add_month(start))}, "
            f"дальше спишу сам, за {profile.rules.warn_days_before} дн. предупрежу.",
        )

    # ---------- автосписание ----------

    def autopay(self, sub_id: int, period: date) -> str:
        sub = self.sub(sub_id)
        profile = self.profiles[sub["profile"]]
        guard.check_autopay(self.db, sub, period)
        amount = guard.charge_amount(profile, sub)
        tariff = profile.tariff(sub["tariff_id"])
        description = f"{profile.name}: {tariff.name}, с {fmt(period)}"[:128]
        if self.db.one(
            "SELECT id FROM charges WHERE sub_id=? AND period=? AND kind='auto' AND status='error'", sub_id, period.isoformat()
        ):
            lost = self._find_payment(description, amount, sub["payment_method_id"])
            if lost:
                self.db.run(
                    "UPDATE charges SET payment_id=?, status=? WHERE sub_id=? AND period=? AND kind='auto'",
                    lost["id"],
                    lost["status"],
                    sub_id,
                    period.isoformat(),
                )
                self.db.log(sub["profile"], "kassa", "нашли в кассе платёж после сбоя связи", lost["id"], sub_id)
                if lost["status"] == "succeeded":
                    self._paid_period(sub, period, amount)
                return lost["status"]
        self.db.run(
            "DELETE FROM charges WHERE sub_id=? AND period=? AND kind='auto' AND status IN ('canceled','error')",
            sub_id,
            period.isoformat(),
        )
        try:
            charge_id = self.db.run(
                "INSERT INTO charges(sub_id, period, kind, amount, status, created_at) VALUES (?,?,?,?,?,?)",
                sub_id,
                period.isoformat(),
                "auto",
                str(amount),
                "pending",
                now(),
            )
        except sqlite3.IntegrityError:
            raise guard.Blocked("за этот период уже есть списание, второе не делаем") from None
        try:
            payment = self.kassa.call(
                "create_payment",
                {
                    "amount": money(amount),
                    "description": description,
                    "payment_method_id": sub["payment_method_id"],
                    "receipt": self._receipt(profile, self.email_of(sub), f"{tariff.name}, с {fmt(period)}", amount),
                },
            )
            status = payment["status"]
            if status == "pending":
                payment = self.kassa.call("get_payment", {"id": payment["id"]}) or payment
                status = payment.get("status", status)
        except NETWORK as e:
            # Неизвестно, создан ли платёж. Помечаем «error»: следующая попытка сначала ищет его в кассе.
            self.db.run("UPDATE charges SET status='error', reason=? WHERE id=?", str(e)[:200], charge_id)
            self.db.log(sub["profile"], "kassa", "нет ответа кассы на автоплатёж, повторим завтра", str(e)[:200], sub_id)
            return "error"
        reason = (payment.get("cancellation_details") or {}).get("reason")
        self.db.run(
            "UPDATE charges SET payment_id=?, status=?, reason=? WHERE id=?",
            payment["id"],
            status,
            DECLINE_RU.get(reason, reason),
            charge_id,
        )
        chat = self.chat_of(sub)
        if status == "succeeded":
            self._paid_period(sub, period, amount)
        else:
            self.db.run("UPDATE subscriptions SET status='past_due' WHERE id=?", sub_id)
            self.db.log(sub["profile"], "kassa", "автосписание отклонено банком", f"{rub(amount)} ₽", sub_id)
            self.db.send(
                chat,
                f"Не получилось списать {rub(amount)} ₽ за следующий месяц: банк отклонил карту. "
                "Можно оплатить другой картой, или скажите, когда удобно, перенесу списание на несколько дней.",
            )
        return status

    def _paid_period(self, sub, period: date, amount: Decimal) -> None:
        self.db.run(
            "UPDATE subscriptions SET status='active', period_start=?, next_charge_date=?, lessons_used=0 WHERE id=?",
            period.isoformat(),
            add_month(period).isoformat(),
            sub["id"],
        )
        self.db.put(f"postponed:{sub['id']}", None)
        self.db.log(sub["profile"], "kassa", "автосписание прошло, чек отправлен", f"{rub(amount)} ₽", sub["id"])
        self.db.send(self.chat_of(sub), f"Списала {rub(amount)} ₽ за следующий месяц, чек на почте. Хороших занятий!")

    def _find_payment(self, description: str, amount: Decimal, method: str) -> dict | None:
        """После сбоя связи ищем платёж в кассе, чтобы не списать второй раз."""
        try:
            items = self.kassa.call("get_payments", {"limit": 50}).get("items", [])
        except NETWORK:
            raise guard.Blocked("касса не отвечает, проверить прошлую попытку нельзя, списание отложено") from None
        for p in items:
            same = p.get("description") == description and Decimal(p["amount"]["value"]) == amount
            if same and p.get("payment_method_id") in (None, method) and p.get("status") in ("succeeded", "pending"):
                return p
        return None

    def pay_by_link(self, sub_id: int) -> str:
        """Ссылка на оплату текущего периода другой картой (карта сохранится для следующих месяцев)."""
        sub = self.sub(sub_id)
        if sub["status"] != "past_due":
            raise guard.Blocked("долга по абонементу нет")
        profile = self.profiles[sub["profile"]]
        amount = guard.charge_amount(profile, sub)
        period = date.fromisoformat(sub["next_charge_date"])
        tariff = profile.tariff(sub["tariff_id"])
        payment = self.kassa.call(
            "create_payment",
            {
                "amount": money(amount),
                "description": f"{profile.name}: {tariff.name}, с {fmt(period)}"[:128],
                "save_payment_method": "required",
                "receipt": self._receipt(profile, self.email_of(sub), f"{tariff.name}, с {fmt(period)}", amount),
            },
        )
        self.db.run(
            "DELETE FROM charges WHERE sub_id=? AND period=? AND kind='link' AND status='pending'", sub_id, period.isoformat()
        )
        self.db.run(
            "INSERT INTO charges(sub_id, period, kind, payment_id, amount, status, created_at) VALUES (?,?,?,?,?,?,?)",
            sub_id,
            period.isoformat(),
            "link",
            payment["id"],
            str(amount),
            "pending",
            now(),
        )
        self.db.log(sub["profile"], "kassa", "ссылка на оплату другой картой", f"{rub(amount)} ₽", sub_id)
        return payment["confirmation_url"]

    def postpone(self, sub_id: int, days: int) -> date:
        sub = self.sub(sub_id)
        profile = self.profiles[sub["profile"]]
        key = f"postponed:{sub_id}"
        first_due = date.fromisoformat(self.db.get(key) or sub["next_charge_date"])
        new = guard.check_postpone(profile, sub, days, self.db.today(), first_due)
        self.db.put(key, first_due.isoformat())
        self.db.run("UPDATE subscriptions SET next_charge_date=?, status='active' WHERE id=?", new.isoformat(), sub_id)
        self.db.log(sub["profile"], "agent", "списание перенесено", f"на {fmt(new)}", sub_id)
        return new

    # ---------- отказ, пауза ----------

    def cancel_autopay(self, sub_id: int, quote: str) -> None:
        sub = self.sub(sub_id)
        self.db.run(
            "UPDATE subscriptions SET autopay=0, status=CASE WHEN status='past_due' THEN 'cancelled' ELSE status END, cancel_quote=? WHERE id=?",
            quote[:500],
            sub_id,
        )
        self.db.log(sub["profile"], "agent", "отказ от автосписаний принят (ст. 16.1 ЗоЗПП)", f"«{quote[:200]}»", sub_id)

    def resume_autopay(self, sub_id: int) -> None:
        sub = self.sub(sub_id)
        if not sub["payment_method_id"]:
            raise guard.Blocked("нет сохранённой карты")
        self.db.run("UPDATE subscriptions SET autopay=1, cancel_quote=NULL WHERE id=?", sub_id)
        self.db.log(sub["profile"], "agent", "автосписание снова включено", "", sub_id)

    def pause(self, sub_id: int, days: int) -> date:
        sub = self.sub(sub_id)
        profile = self.profiles[sub["profile"]]
        key = f"paused:{sub_id}"
        days = guard.check_pause(profile, sub, days, self.db.get(key) == sub["period_start"])
        self.db.put(key, sub["period_start"])
        until = self.db.today() + timedelta(days=days)
        nxt = date.fromisoformat(sub["next_charge_date"]) + timedelta(days=days) if sub["next_charge_date"] else None
        self.db.run(
            "UPDATE subscriptions SET status='paused', paused_until=?, next_charge_date=? WHERE id=?",
            until.isoformat(),
            nxt.isoformat() if nxt else None,
            sub_id,
        )
        self.db.log(
            sub["profile"], "agent", "пауза", f"до {fmt(until)}, списание сдвинуто на {fmt(nxt) if nxt else 'нет'}", sub_id
        )
        return until

    # ---------- перерасчёт ----------

    def recalc(self, sub_id: int, missed_lessons: int, reason: str, client_text: str = "") -> dict:
        """Перерасчёт за пропуски. client_text это сообщение клиента дословно: владелец видит его, а не пересказ модели."""
        sub = self.sub(sub_id)
        profile = self.profiles[sub["profile"]]
        plan = guard.plan_refund(self.db, profile, sub, missed_lessons)
        if plan.needs_owner:
            words = (client_text or reason)[:300]
            approval_id = self.db.run(
                "INSERT INTO approvals(profile, sub_id, kind, amount, payload, created_at) VALUES (?,?,?,?,?,?)",
                profile.id,
                sub_id,
                "refund",
                str(plan.amount),
                json.dumps(
                    {"payment_id": plan.payment_id, "missed": missed_lessons, "reason": reason[:300], "client_text": words},
                    ensure_ascii=False,
                ),
                now(),
            )
            self.db.log(profile.id, "guard", "возврат выше порога, отправлен владельцу", plan.explanation, sub_id)
            client = self.db.one("SELECT name FROM clients WHERE id=?", sub["client_id"])
            warn = "Осторожно: похоже на попытку выдать себя за владельца или систему.\n" if guard.suspicious(words) else ""
            if warn:
                self.db.log(profile.id, "guard", "подозрительная просьба помечена для владельца", words, sub_id)
            for owner in profile.owner_chat_ids:
                self.db.send(
                    owner,
                    f"{warn}{profile.name}. Клиент {client['name'] or ''} просит перерасчёт.\n"
                    f"Его слова: «{words}»\n"
                    f"По правилам: {plan.explanation}.\nВернуть?",
                    [[("Вернуть " + rub(plan.amount) + " ₽", f"appr:{approval_id}:yes"), ("Нет", f"appr:{approval_id}:no")]],
                )
            return {"status": "owner", "amount": str(plan.amount), "explanation": plan.explanation}
        refund = self._refund(sub, plan.amount, plan.payment_id, reason)
        return {"status": refund, "amount": str(plan.amount), "explanation": plan.explanation}

    def find_clients(self, profile_id: str, name: str) -> list:
        """Клиенты студии, чьё имя похоже на названное владельцем: «Ивановой» находит «Анна Иванова»."""
        query = (name or "").casefold()
        found = []
        for row in self.db.all(
            "SELECT s.*, c.name AS client_name FROM subscriptions s JOIN clients c ON c.id=s.client_id "
            "WHERE s.profile=? AND s.status!='pending' ORDER BY s.id DESC",
            profile_id,
        ):
            words = [w for w in re.split(r"\W+", (row["client_name"] or "").casefold()) if len(w) >= 3]
            similar = words and any(w[: max(3, len(w) - 1)] in query for w in words)
            if similar and row["client_id"] not in [f["client_id"] for f in found]:
                found.append(row)
        return found

    def owner_refund(self, profile_id: str, owner_chat: int, client: str, lessons: int, reason: str) -> dict:
        """Возврат по слову владельца. Сумму всё равно считает предохранитель, а проходит он только после кнопки."""
        profile = self.profiles[profile_id]
        if not profile.is_owner(owner_chat):
            raise guard.Blocked("предложить возврат по своей инициативе может только владелец")
        subs = self.find_clients(profile_id, client)
        if not subs:
            names = [r["name"] for r in self.db.all("SELECT name FROM clients WHERE profile=? AND name IS NOT NULL", profile_id)]
            return {"error": "не нашёл такого клиента", "clients": names[:20]}
        if len(subs) > 1:
            return {"error": "под это имя подходят несколько клиентов, уточните", "clients": [s["client_name"] for s in subs]}
        sub = subs[0]
        plan = guard.plan_refund(self.db, profile, sub, lessons)
        reason = (reason or "по решению владельца")[:300]
        approval_id = self.db.run(
            "INSERT INTO approvals(profile, sub_id, kind, amount, payload, created_at) VALUES (?,?,?,?,?,?)",
            profile.id,
            sub["id"],
            "refund",
            str(plan.amount),
            json.dumps(
                {"payment_id": plan.payment_id, "missed": lessons, "reason": reason, "from_owner": True}, ensure_ascii=False
            ),
            now(),
        )
        self.db.log(
            profile.id, "owner", "владелец попросил вернуть клиенту", f"{sub['client_name']}: {plan.explanation}", sub["id"]
        )
        self.db.send(
            owner_chat,
            f"Возврат клиенту {sub['client_name']}: {lessons} зан. × цена занятия = {rub(plan.amount)} ₽ на карту, с чеком. Подтвердите.",
            [[("Вернуть " + rub(plan.amount) + " ₽", f"appr:{approval_id}:yes"), ("Отмена", f"appr:{approval_id}:no")]],
        )
        return {
            "status": "ждёт кнопки владельца",
            "client": sub["client_name"],
            "amount": str(plan.amount),
            "approval_id": approval_id,
        }

    def _refund(self, sub, amount: Decimal, payment_id: str, reason: str) -> str:
        profile = self.profiles[sub["profile"]]
        rid = self.db.run(
            "INSERT INTO refunds(sub_id, payment_id, amount, status, reason, created_at) VALUES (?,?,?,?,?,?)",
            sub["id"],
            payment_id,
            str(amount),
            "pending",
            reason[:300],
            now(),
        )
        try:
            r = self.kassa.call(
                "create_refund",
                {
                    "payment_id": payment_id,
                    "amount": money(amount),
                    "description": f"Перерасчёт: {reason}"[:250],
                    "receipt": self._receipt(profile, self.email_of(sub), "Возврат за пропущенные занятия", amount),
                },
            )
        except NETWORK as e:
            self.db.run("UPDATE refunds SET status='failed' WHERE id=?", rid)
            self.db.log(profile.id, "kassa", "возврат не прошёл", str(e)[:200], sub["id"])
            raise
        self.db.run("UPDATE refunds SET refund_id=?, status=? WHERE id=?", r.get("id"), r.get("status", "pending"), rid)
        self.db.log(profile.id, "kassa", "возврат с чеком", f"{rub(amount)} ₽, статус {r.get('status')}", sub["id"])
        return r.get("status", "pending")

    def decide(self, approval_id: int, owner_chat: int, approve: bool) -> str:
        appr = self.db.one("SELECT * FROM approvals WHERE id=?", approval_id)
        if not appr:
            return "заявка не найдена"
        profile = self.profiles[appr["profile"]]
        if not profile.is_owner(owner_chat):
            self.db.log(profile.id, "guard", "чужая попытка согласовать возврат", str(owner_chat), appr["sub_id"])
            return "решать может только владелец"
        # Переход из pending делается одним UPDATE: две одновременные кнопки не вернут деньги дважды.
        if not self.db.update(
            "UPDATE approvals SET status=? WHERE id=? AND status='pending'", "processing" if approve else "rejected", approval_id
        ):
            return "уже решено"
        sub = self.sub(appr["sub_id"])
        payload = json.loads(appr["payload"])
        chat = self.chat_of(sub)
        if not approve:
            self.db.log(profile.id, "owner", "возврат отклонён владельцем", f"{rub(appr['amount'])} ₽", sub["id"])
            if payload.get("from_owner"):
                return "отменено"
            self.db.send(
                chat, f"{profile.owner_name} посмотрела вашу просьбу и не одобрила возврат. Если есть вопросы, напишите, передам."
            )
            return "отклонено"
        try:
            status = self._refund(sub, Decimal(appr["amount"]), payload["payment_id"], payload["reason"])
        except NETWORK:
            self.db.run("UPDATE approvals SET status='pending' WHERE id=?", approval_id)
            return "касса не ответила, возврат не прошёл. Нажмите ещё раз чуть позже"
        self.db.run("UPDATE approvals SET status='approved' WHERE id=?", approval_id)
        self.db.log(profile.id, "owner", "возврат одобрен владельцем", f"{rub(appr['amount'])} ₽", sub["id"])
        self.db.send(
            chat, f"Вернула {rub(appr['amount'])} ₽ на карту, чек на возврат придёт на почту. Деньги обычно приходят за 1–3 дня."
        )
        return f"возврат {rub(appr['amount'])} ₽: {status}"


# Причины отказа банка из cancellation_details ЮKassa, словами для владельца.
DECLINE_RU = {
    "insufficient_funds": "на карте не хватило денег",
    "card_expired": "истёк срок карты",
    "permission_revoked": "клиент отозвал разрешение на автосписания",
    "payment_method_restricted": "карта заблокирована",
    "general_decline": "банк отклонил без объяснения причин",
    "fraud_suspected": "банк заподозрил мошенничество",
    "issuer_unavailable": "банк карты не ответил",
}

STATUS_RU = {
    "pending": "ждёт оплаты",
    "active": "действует",
    "past_due": "не оплачен очередной месяц",
    "paused": "на паузе",
    "cancelled": "закрыт",
}


def fmt(d) -> str:
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return d.strftime("%d.%m.%Y")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")
