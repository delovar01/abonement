"""Профиль клиента ЮKassa: тарифы, правила владельца, тон. Один YAML-файл на бизнес, код общий."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml

from . import config


@dataclass(frozen=True)
class Tariff:
    id: str
    name: str
    price: Decimal
    lessons: int | None  # None = безлимит

    @property
    def lesson_price(self) -> Decimal | None:
        return (self.price / self.lessons).quantize(Decimal("0.01")) if self.lessons else None


@dataclass(frozen=True)
class Rules:
    auto_refund_limit: Decimal
    refund_missed_lessons: bool
    max_postpone_days: int
    warn_days_before: int
    retry_days: tuple[int, ...]
    max_pause_days: int


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    business: str
    tone: str
    owner_name: str
    owner_chat_ids: tuple[int, ...]
    tax_system_code: int
    vat_code: int
    tariffs: dict[str, Tariff]
    rules_text: str
    rules: Rules
    extra: dict = field(default_factory=dict)

    def tariff(self, tariff_id: str) -> Tariff:
        if tariff_id not in self.tariffs:
            raise KeyError(f"нет тарифа {tariff_id}")
        return self.tariffs[tariff_id]

    def is_owner(self, chat_id: int) -> bool:
        return chat_id in self.owner_chat_ids


def _owner_ids(raw) -> tuple[int, ...]:
    if isinstance(raw, str) and raw.startswith("$"):
        raw = config.env(raw[1:], "")
    ids = (raw,) if isinstance(raw, int) else tuple(int(x) for x in str(raw or "").replace(",", " ").split())
    # На стенде жюри может зайти в роль владельца: у этого чата отрицательный id, в телеге такого нет.
    stand = int(config.env("STAND_OWNER_ID", "0") or 0)
    return ids + ((stand,) if stand < 0 else ())


def load(path: Path) -> Profile:
    d = yaml.safe_load(path.read_text(encoding="utf-8"))
    r = d["rules"]
    return Profile(
        id=d["id"],
        name=d["name"],
        business=d["business"],
        tone=d["tone"],
        owner_name=d["owner_name"],
        owner_chat_ids=_owner_ids(d.get("owner_chat_ids")),
        tax_system_code=int(d.get("tax_system_code", 1)),
        vat_code=int(d.get("vat_code", 1)),
        tariffs={t["id"]: Tariff(t["id"], t["name"], Decimal(str(t["price"])), t.get("lessons")) for t in d["tariffs"]},
        rules_text=d["rules_text"].strip(),
        rules=Rules(
            auto_refund_limit=Decimal(str(r["auto_refund_limit"])),
            refund_missed_lessons=bool(r.get("refund_missed_lessons", True)),
            max_postpone_days=int(r.get("max_postpone_days", 0)),
            warn_days_before=int(r.get("warn_days_before", 1)),
            retry_days=tuple(r.get("retry_days", [1, 3])),
            max_pause_days=int(r.get("max_pause_days", 30)),
        ),
    )


def load_all(directory: Path = config.PROFILES_DIR) -> dict[str, Profile]:
    return {p.id: p for p in (load(f) for f in sorted(directory.glob("*.yaml")))}
