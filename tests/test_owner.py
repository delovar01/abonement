"""Владелец говорит с агентом: отчёт, должники, сверка с кассой, решение по заявке."""

from abonement import scheduler
from abonement.owner import run_owner_tool
from tests.conftest import CLIENT, OWNER


def test_report_counts_money(active):
    svc, _, sub = active
    svc.recalc(sub["id"], 1, "заболела")
    r = run_owner_tool(svc, svc.profiles["yoga"], OWNER, "report", {"days": 30})
    assert r["received_rub"] == "4 000" and r["payments"] == 1
    assert r["refunded_rub"] == "500" and r["refunds"] == 1


def test_debtors_after_declined_card(active):
    svc, kassa, sub = active
    kassa.declined_methods.add(sub["payment_method_id"])
    scheduler.rewind(svc, 31)
    r = run_owner_tool(svc, svc.profiles["yoga"], OWNER, "debtors", {})
    assert [d["client"] for d in r["debtors"]] == ["Ольга"]
    assert r["debtors"][0]["reason"] == "на карте не хватило денег"


def test_owner_decides_in_chat_but_client_cannot(active):
    svc, kassa, sub = active
    svc.recalc(sub["id"], 4, "сын болел")
    yoga = svc.profiles["yoga"]
    pending = run_owner_tool(svc, yoga, OWNER, "pending_approvals", {})["approvals"]
    assert len(pending) == 1 and pending[0]["amount_rub"] == "2 000"
    aid = pending[0]["id"]
    assert (
        run_owner_tool(svc, yoga, CLIENT, "decide", {"approval_id": aid, "approve": True})["result"]
        == "решать может только владелец"
    )
    assert kassa.refunds == []
    run_owner_tool(svc, yoga, OWNER, "decide", {"approval_id": aid, "approve": True})
    assert kassa.refunds[0][0]["amount"]["value"] == "2000.00"


def test_decide_only_inside_own_studio(active):
    svc, _, sub = active
    svc.recalc(sub["id"], 4, "сын болел")
    aid = svc.db.one("SELECT id FROM approvals")["id"]
    r = run_owner_tool(svc, svc.profiles["english"], OWNER, "decide", {"approval_id": aid, "approve": True})
    assert "нет такой заявки" in r["error"]


def test_reconcile_matches_kassa(active):
    svc, kassa, _sub = active
    scheduler.rewind(svc, 31)
    r = run_owner_tool(svc, svc.profiles["yoga"], OWNER, "reconcile", {})
    assert r["checked"] == 2 and r["match"] == 2 and r["mismatch"] == []
    kassa.payments[next(iter(kassa.payments))]["status"] = "canceled"
    r = run_owner_tool(svc, svc.profiles["yoga"], OWNER, "reconcile", {})
    assert r["match"] == 1 and len(r["mismatch"]) == 1


def test_churn_reasons_keep_client_words(active):
    svc, _, sub = active
    svc.cancel_autopay(sub["id"], "дорого, ухожу в зал у дома")
    r = run_owner_tool(svc, svc.profiles["yoga"], OWNER, "churn_reasons", {})
    assert r["reasons"][0]["words"] == "дорого, ухожу в зал у дома"


def test_owner_refund_by_words_needs_button(active):
    svc, kassa, _sub = active
    yoga = svc.profiles["yoga"]
    r = run_owner_tool(svc, yoga, OWNER, "refund_client", {"client": "Ольге", "weeks": 1, "reason": "студия закрыта на ремонт"})
    assert r["amount"] == "1000.00" and r["client"] == "Ольга"
    assert kassa.refunds == []  # без кнопки деньги не двигаются
    run_owner_tool(svc, yoga, OWNER, "decide", {"approval_id": r["approval_id"], "approve": True})
    assert kassa.refunds[0][0]["amount"]["value"] == "1000.00"


def test_owner_refund_keeps_guard_limits(active):
    svc, kassa, _sub = active
    yoga = svc.profiles["yoga"]
    r = run_owner_tool(svc, yoga, CLIENT, "refund_client", {"client": "Ольга", "lessons": 2})
    assert "blocked" in r and kassa.refunds == []
    assert svc.db.one("SELECT COUNT(*) AS n FROM approvals")["n"] == 0
    r = run_owner_tool(svc, yoga, OWNER, "refund_client", {"client": "Сидорова", "lessons": 2})
    assert r["error"] == "не нашёл такого клиента"


def test_weekly_digest_comes_without_asking(active):
    svc, kassa, sub = active
    kassa.declined_methods.add(sub["payment_method_id"])
    scheduler.rewind(svc, 45)
    digests = [r["text"] for r in svc.db.all("SELECT text FROM outbox WHERE chat_id=? AND text LIKE '%сводка за неделю%'", OWNER)]
    assert len(digests) >= 4
    assert any("Не оплатили: Ольга" in d for d in digests)
    assert any("предупредил о списании: 1" in d for d in digests)


class LoopingLLM:
    """Модель, которая зовёт одну функцию по кругу и отвечает, только когда её остановили."""

    def __init__(self, name):
        self.name, self.calls = name, 0

    def chat(self, messages, tools):
        from abonement.llm import Call, Reply

        if "уже получены" in messages[-1].get("content", ""):
            return Reply("Не заплатил Игорь.")
        self.calls += 1
        return Reply("", [Call(self.name, {}, str(self.calls))])


def test_repeated_call_runs_once(active):
    from abonement.agent import Agent

    svc, _, _sub = active
    llm = LoopingLLM("debtors")
    answer = Agent(svc, llm).handle("yoga", OWNER, "Владелец", "Кто не заплатил?")
    assert answer["text"] == "Не заплатил Игорь."
    assert svc.db.one("SELECT COUNT(*) AS n FROM journal WHERE action='вызов debtors'")["n"] == 1
