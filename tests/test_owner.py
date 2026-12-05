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
