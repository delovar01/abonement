"""Демо-студия: одинаковые данные перед показом, одна карта откажет на автоплатеже."""

from abonement import demo, scheduler
from tests.conftest import OWNER


def test_demo_studio_month(env, monkeypatch):
    svc, kassa = env
    monkeypatch.setenv("DEMO_METHOD_OK", "pm_ok")
    monkeypatch.setenv("DEMO_METHOD_DECLINE", "pm_bad")
    monkeypatch.setenv("DEMO_DECLINE_PAYMENT", "pay_first_bad")
    kassa.declined_methods.add("pm_bad")
    assert demo.seed(svc)["clients"] == len(demo.CLIENTS)
    assert demo.seed(svc)["note"] == "демо-клиенты уже есть"
    paid_before = svc.db.one("SELECT COUNT(*) AS n FROM charges WHERE status='succeeded'")["n"]
    assert paid_before == len(demo.CLIENTS)

    scheduler.rewind(svc, 31)
    statuses = {
        r["name"]: r["status"]
        for r in svc.db.all("SELECT c.name, s.status FROM subscriptions s JOIN clients c ON c.id=s.client_id")
    }
    assert statuses["Игорь Смирнов"] == "past_due"
    assert statuses["Ирина Иванова"] == "active"
    assert svc.db.one("SELECT COUNT(*) AS n FROM charges WHERE status='succeeded'")["n"] > paid_before
    digest = svc.db.one("SELECT text FROM outbox WHERE chat_id=? AND text LIKE '%Не оплатили: Игорь%'", OWNER)
    assert digest is not None


def test_demo_needs_cards(env, monkeypatch):
    svc, _ = env
    monkeypatch.delenv("DEMO_METHOD_OK", raising=False)
    assert "error" in demo.seed(svc)
