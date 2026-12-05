"""Сценарии денег: оформление, автосписание, отказ карты, перерасчёт, согласование, двойное списание."""

from datetime import date
from decimal import Decimal

import pytest

from abonement import scheduler
from abonement.guard import Blocked
from tests.conftest import CLIENT, OWNER


def test_first_payment_saves_card_and_activates(active):
    _svc, kassa, sub = active
    assert sub["status"] == "active"
    assert sub["payment_method_id"] == "pm-card-1"
    assert sub["next_charge_date"] == "2027-01-05"
    first = kassa.calls[0][1]
    assert first["save_payment_method"] == "required"
    assert first["amount"]["value"] == "4000.00"
    assert first["receipt"]["customer"]["email"] == "olga@example.ru"


def test_bad_email_blocked(env):
    svc, _ = env
    with pytest.raises(Blocked):
        svc.start_subscription("yoga", CLIENT, "m8", "не почта")


def test_month_rewind_warns_and_charges_once(active):
    svc, kassa, sub = active
    scheduler.rewind(svc, 31)
    autos = [a for t, a in kassa.calls if t == "create_payment" and "payment_method_id" in a]
    assert len(autos) == 1
    assert autos[0]["amount"]["value"] == "4000.00"
    texts = [r["text"] for r in svc.db.all("SELECT text FROM outbox WHERE chat_id=?", CLIENT)]
    assert any("Напоминаю" in t for t in texts)
    assert svc.sub(sub["id"])["next_charge_date"] == "2027-02-05"


def test_no_double_charge_for_same_period(active):
    svc, _kassa, sub = active
    period = date(2027, 1, 5)
    svc.autopay(sub["id"], period)
    with pytest.raises(Blocked):
        svc.autopay(sub["id"], period)


def test_declined_card_then_retry_then_link(active):
    svc, kassa, sub = active
    kassa.declined_methods.add("pm-card-1")
    scheduler.rewind(svc, 32)
    s = svc.sub(sub["id"])
    assert s["status"] == "past_due"
    autos = [a for t, a in kassa.calls if t == "create_payment" and "payment_method_id" in a]
    assert len(autos) == 2  # в срок и повтор на следующий день
    url = svc.pay_by_link(sub["id"])
    kassa.pay(url.rsplit("/", 1)[1], method="pm-card-2")
    svc.refresh_pending(sub["id"])
    s = svc.sub(sub["id"])
    assert s["status"] == "active" and s["payment_method_id"] == "pm-card-2"


def test_cancel_autopay_stops_charges(active):
    svc, kassa, sub = active
    svc.cancel_autopay(sub["id"], "сын больше не ходит, не списывайте")
    scheduler.rewind(svc, 40)
    autos = [a for t, a in kassa.calls if t == "create_payment" and "payment_method_id" in a]
    assert autos == []
    assert "сын больше не ходит" in svc.sub(sub["id"])["cancel_quote"]


def test_small_refund_goes_alone(active):
    svc, kassa, sub = active
    res = svc.recalc(sub["id"], 2, "болела")
    assert res["status"] == "succeeded" and Decimal(res["amount"]) == Decimal("1000.00")
    assert kassa.refunds[0][0]["amount"]["value"] == "1000.00"


def test_big_refund_needs_owner_and_only_owner_can_approve(active):
    svc, kassa, sub = active
    res = svc.recalc(sub["id"], 3, "сын болел две недели")
    assert res["status"] == "owner" and Decimal(res["amount"]) == Decimal("1500.00")
    assert kassa.refunds == []
    appr = svc.db.one("SELECT id FROM approvals")["id"]
    assert svc.decide(appr, CLIENT, True) == "решать может только владелец"
    assert kassa.refunds == []
    svc.decide(appr, OWNER, True)
    assert kassa.refunds[0][0]["amount"]["value"] == "1500.00"
    assert svc.decide(appr, OWNER, True) == "уже решено"


def test_refund_capped_by_lessons_and_paid_amount(active):
    svc, kassa, sub = active
    with pytest.raises(Blocked):
        svc.recalc(sub["id"], 9, "всё")
    svc.recalc(sub["id"], 2, "раз")
    assert svc.recalc(sub["id"], 2, "два")["status"] == "owner"  # порог 1000 за месяц уже выбран
    svc.decide(svc.db.one("SELECT id FROM approvals")["id"], OWNER, True)
    svc.recalc(sub["id"], 4, "три")
    svc.decide(svc.db.one("SELECT id FROM approvals ORDER BY id DESC")["id"], OWNER, True)
    total = sum(Decimal(a["amount"]["value"]) for a, _ in kassa.refunds)
    assert total == Decimal("4000.00")
    with pytest.raises(Blocked):  # все 8 занятий уже возвращены
        svc.recalc(sub["id"], 1, "ещё")


def test_unlimited_has_no_refund(env):
    svc, kassa = env
    url = svc.start_subscription("yoga", CLIENT, "unlim", "a@b.ru")
    kassa.pay(url.rsplit("/", 1)[1])
    sub = svc.current_sub(svc.client("yoga", CLIENT)["id"])
    svc.refresh_pending(sub["id"])
    with pytest.raises(Blocked):
        svc.recalc(sub["id"], 2, "болел")


def test_postpone_only_for_debt_and_within_limit(active):
    svc, kassa, sub = active
    with pytest.raises(Blocked):  # долга нет, переносить нечего
        svc.postpone(sub["id"], 3)
    kassa.declined_methods.add("pm-card-1")
    scheduler.rewind(svc, 31)  # 05.01 списание не прошло
    with pytest.raises(Blocked):
        svc.postpone(sub["id"], 10)
    assert svc.postpone(sub["id"], 3) == date(2027, 1, 8)
    scheduler.rewind(svc, 3)  # 08.01 снова отказ
    with pytest.raises(Blocked):  # цепочкой дальше 05.01 + 5 дней нельзя
        svc.postpone(sub["id"], 3)
    assert svc.postpone(sub["id"], 2) == date(2027, 1, 10)


def test_pause_moves_next_charge(active):
    svc, _, sub = active
    svc.pause(sub["id"], 14)
    assert svc.sub(sub["id"])["next_charge_date"] == "2027-01-19"


def test_second_profile_same_code(env):
    svc, kassa = env
    url = svc.start_subscription("english", CLIENT, "l4", "s@b.ru")
    kassa.pay(url.rsplit("/", 1)[1])
    sub = svc.current_sub(svc.client("english", CLIENT)["id"])
    svc.refresh_pending(sub["id"])
    res = svc.recalc(sub["id"], 1, "отменил урок заранее")
    assert res["status"] == "succeeded" and Decimal(res["amount"]) == Decimal("1500.00")  # порог у Марины 3000
