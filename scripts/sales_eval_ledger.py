"""Учёт резервов модели для замеров продаж — в памяти (01.12.2026).

С резервом расхода (`shared/llm_spend.py`) вызов модели без подключённого учёта не делается: «учёт расхода
модели не подключён — вызов не сделан». Замер — не работа: журнал расхода базы ему не нужен, а базы у него
может и не быть. Учёт в памяти считает вызовы и токены счёта; потолков у него нет — замер тратит ровно
столько, сколько в нём случаев.

Подключать — `offline()` после импортов замера: учёт ядра (`core/usage_holds`) подключается сам при импорте
расхода и иначе перекрыл бы этот.
"""

from __future__ import annotations

from backend.shared import llm_spend


class Offline:
    """Учёт резервов в памяти: номер резерва, вызовов и токенов счёта — для печати замера."""

    def __init__(self) -> None:
        self.calls = 0
        self.tokens = 0

    async def reserve(self, hold: llm_spend.Hold) -> int:  # noqa: ARG002 — подпись учёта
        self.calls += 1
        return self.calls

    async def fact(self, hold_id: int, tokens: int) -> None:  # noqa: ARG002 — подпись учёта
        self.tokens += tokens

    async def release(self, hold_id: int) -> None:  # noqa: ARG002 — подпись учёта
        return None

    async def keep(self, hold_id: int) -> None:  # noqa: ARG002 — подпись учёта
        return None


def offline() -> Offline:
    """Подключить учёт в памяти — замер без журнала расхода и без базы."""
    ledger = Offline()
    llm_spend.attach(ledger)
    return ledger
