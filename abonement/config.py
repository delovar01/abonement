"""Настройки из переменных окружения и файла .env (рядом с проектом или уровнем выше)."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = ROOT / "profiles"
DATA_DIR = ROOT / "data"


def load_env() -> None:
    for path in (ROOT / ".env", ROOT.parent / ".env"):
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip())


load_env()


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"не задана переменная {name}")
    return value


MCP_URL = env("YOOKASSA_MCP_URL", "https://mcp.yookassa.ru/hackathon")
DB_PATH = Path(env("ABONEMENT_DB", str(DATA_DIR / "abonement.db")))
