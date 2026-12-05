from datetime import date
from pathlib import Path

import pytest

from abonement import profiles
from abonement.db import DB
from abonement.service import Service
from tests.fake_kassa import FakeKassa

OWNER = 111
CLIENT = 222


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("OWNER_CHAT_IDS", str(OWNER))
    profs = profiles.load_all(Path(__file__).resolve().parent.parent / "profiles")
    db = DB(":memory:")
    db.set_today(date(2026, 12, 5))
    kassa = FakeKassa()
    return Service(db, kassa, profs), kassa


@pytest.fixture
def active(env):
    """Клиент студии йоги оплатил абонемент на 8 занятий."""
    svc, kassa = env
    svc.client("yoga", CLIENT, "Ольга")
    url = svc.start_subscription("yoga", CLIENT, "m8", "olga@example.ru")
    pid = url.rsplit("/", 1)[1]
    kassa.pay(pid)
    sub = svc.current_sub(svc.client("yoga", CLIENT)["id"])
    svc.refresh_pending(sub["id"])
    return svc, kassa, svc.sub(sub["id"])
