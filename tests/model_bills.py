"""Счета вызовов модели в тестах (`shared/llm_spend.py`, 30.11.2026): учёт в памяти теста,
подделка вызова со счётом и посев строк расхода — так, как их пишет учёт в самом вызове.

Вынесено из `conftest.py` (предел длины файла тестов); `conftest` подключает учёт автофикстурами
и отдаёт эти имена дальше: тесты импортируют их и оттуда, и отсюда — класс один.
"""

from __future__ import annotations

from decimal import Decimal
from typing import cast

from backend.features.core import usage
from backend.features.core.domain import Stage, UsageProvider
from backend.features.core.models.ops import USAGE_FACT, UsageRecordModel
from backend.shared import llm_spend
from sqlalchemy.ext.asyncio import AsyncSession


class HoldBook:
    """Учёт резервов вызовов модели в памяти теста (`shared/llm_spend.py`): резерв, расчёт и что
    осталось. Операция резерва проверяется, как у ядра (`core/usage_holds.LEDGER`): только операция
    модели — иначе место вызова с опечаткой прошло бы тесты и упало бы на проде. Этап области
    вызова — тоже (`Stage`). Строгий потолок здесь не судится: его тест — `test_model_holds.py`
    на базе; `refuse` — отказ потолка, как у ядра."""

    def __init__(self) -> None:
        self.holds: dict[int, llm_spend.Hold] = {}
        self.states: dict[int, str] = {}
        self.tokens: dict[int, int] = {}
        self.down = False
        self.refuse: str | None = None
        self.session: AsyncSession | None = None

    def into(self, session: AsyncSession) -> None:
        """Счета — ещё и строками в базу теста (`usage.model_row`), как их пишет учёт на проде:
        тест потолка по журналу видит их между вызовами."""
        self.session = session

    async def reserve(self, hold: llm_spend.Hold) -> int:
        if self.down:
            raise ConnectionRefusedError("выдуманная база учёта не отвечает")
        assert usage.OPERATION_PROVIDERS.get(hold.operation) is UsageProvider.LLM, hold.operation
        assert hold.stage is None or Stage(hold.stage), hold.stage
        if self.refuse is not None:
            raise usage.LlmCapExceededError(self.refuse)
        number = len(self.holds) + 1
        self.holds[number], self.states[number] = hold, "reserved"
        return number

    async def fact(self, hold_id: int, tokens: int) -> None:
        self.states[hold_id], self.tokens[hold_id] = "fact", tokens
        if self.session is not None:  # без flush: вызовы идут и задачами `gather` разом
            hold = self.holds[hold_id]
            usage.model_row(
                self.session,
                operation=hold.operation,
                tokens=tokens,
                run_id=hold.run_id,
                stage=hold.stage,
            )

    async def release(self, hold_id: int) -> None:
        self.states[hold_id] = "released"

    async def keep(self, hold_id: int) -> None:
        self.states[hold_id] = "estimated"

    def kept(self) -> list[llm_spend.Hold]:
        return [self.holds[n] for n, state in self.states.items() if state == "estimated"]

    def open(self) -> list[llm_spend.Hold]:
        return [self.holds[n] for n, state in self.states.items() if state == "reserved"]

    def facts(self) -> list[tuple[str, int, int | None, str | None]]:
        """Счета вызовов: операция, токены ответа, прогон и этап области вызова."""
        return [
            (hold.operation, self.tokens[n], hold.run_id, hold.stage)
            for n, hold in self.holds.items()
            if self.states[n] == "fact"
        ]

    def spent(self, operation: str | None = None) -> int:
        """Токены счетов вызовов — всех или одной операции."""
        return sum(tokens for name, tokens, *_ in self.facts() if operation in (None, name))


def model_row_outside_the_call(operation: str, units: int | None) -> None:
    raise usage.ModelRowOutsideCallError(
        f"токены модели «{operation}» ({units}) пишет учёт в самом вызове (`shared/llm.post_chat`): "
        "строка мимо него удвоила бы расход. Посев теста потолков — `model_fact`."
    )


def held() -> HoldBook:
    """Учёт вызовов модели этого теста (автофикстура `model_holds`) — помощникам, которым
    фикстуру не передать. Без `isinstance`: тест импортирует `tests.conftest`, а pytest грузит
    тот же файл модулем `conftest` — класс у них разный."""
    return cast("HoldBook", llm_spend._ledger[0])


async def billed(operation: str, tokens: int) -> None:
    """Счёт вызова модели — как его пишет `shared/llm.post_chat`: резерв и счёт в учёт теста
    (`HoldBook`) с областью вызова (`llm_spend.scope`). Подделка модели, которая не ходит в HTTP,
    зовёт это вместо вызова — тогда тест видит счёт с прогоном и этапом места вызова."""
    area = llm_spend.current()
    hold = llm_spend.Hold(
        call_id="od-" + "f" * 32,
        model="fake",
        operation=operation,
        tokens=tokens,
        topic="подделка модели",
        deadline_sec=60.0,
        run_id=area.run_id,
        stage=area.stage,
    )
    ticket = await llm_spend.reserve(hold)
    await llm_spend.fact(ticket, tokens)


def model_fact(
    session: AsyncSession,
    *,
    operation: str,
    tokens: int,
    run_id: int | None = None,
    stage: Stage | None = None,
    state: str = USAGE_FACT,
) -> UsageRecordModel:
    """Посев теста: строка расхода модели, какую пишет учёт в самом вызове (`usage.model_row`) —
    счёт, а со `state` резерв или оценка. Фиксирует тест."""
    return usage.model_row(
        session, operation=operation, tokens=tokens, run_id=run_id, stage=stage, state=state
    )


def spent_row(
    session: AsyncSession,
    *,
    operation: str,
    units: int | None = None,
    amount_usd: Decimal | float | None = None,
    run_id: int | None = None,
    stage: Stage | None = None,
) -> UsageRecordModel:
    """Посев теста строкой расхода любой операции — замена `usage.record` в посеве: операция
    модели — как её пишет учёт вызова (`model_fact`), прочие — `usage.record`. Фиксирует тест."""
    if usage.OPERATION_PROVIDERS.get(operation) is UsageProvider.LLM:
        return model_fact(
            session, operation=operation, tokens=units or 0, run_id=run_id, stage=stage
        )
    return usage.record(
        session, operation=operation, units=units, amount_usd=amount_usd, run_id=run_id, stage=stage
    )
