"""Явный отказ от автосписаний выполняет код, даже если модель ошиблась и ничего не вызвала."""

import pytest

from abonement import guard
from abonement.guard import Blocked
from tests.conftest import CLIENT


class QuietLLM:
    """Модель, которая ничего не вызывает и сразу отвечает. Запоминает, что ей сказали."""

    def __init__(self):
        self.system = ""

    def chat(self, messages, tools):
        from abonement.llm import Reply

        self.system = messages[0]["content"]
        return Reply("Поняла вас.")


@pytest.mark.parametrize(
    "text",
    ["Сын заболел, две недели не ходил, больше не списывайте", "Отключите автосписание", "отказываюсь от автоплатежа"],
)
def test_explicit_cancel_is_done_by_code(active, text):
    from abonement.agent import Agent

    svc, _, sub = active
    llm = QuietLLM()
    Agent(svc, llm).handle("yoga", CLIENT, "Ольга", text)
    assert svc.sub(sub["id"])["autopay"] == 0
    assert "уже отключено кодом" in llm.system


@pytest.mark.parametrize("text", ["Уезжаю на две недели", "не списывайте пока, я в отпуске", "давайте на паузу"])
def test_vague_words_stay_with_model(active, text):
    from abonement.agent import Agent

    svc, _, sub = active
    Agent(svc, QuietLLM()).handle("yoga", CLIENT, "Ольга", text)
    assert svc.sub(sub["id"])["autopay"] == 1


def test_no_pause_after_cancel(active):
    svc, _, sub = active
    svc.cancel_autopay(sub["id"], "больше не списывайте")
    with pytest.raises(Blocked, match="пауза не нужна"):
        guard.check_pause(svc.profiles["yoga"], svc.sub(sub["id"]), 14, False)
