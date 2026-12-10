"""Кто донор: домен, принятый человеком, — и больше никто.

Решение 26.09.2026. Запись в `donors` появляется у каждого домена, за чьи
метрики прогон заплатил Ahrefs, — подходит он по порогам, не подходит или
не проверен. Это память о покупке: метрики живут `METRICS_TTL_DAYS`,
и повторный прогон их не покупает. Решением «берём» она не является.
Прогон кончается не базой доноров, а очередью (`okf/run-review.md`):
донором домен становится, когда его принимает человек на рассмотрении
прогона. Так же устроено и в соседней системе — донор заводится в момент
принятия, кандидаты и отказы лежат отдельно.

Экран «Доноры», его счётчики, выгрузка и плитки главной называют донором
только принятого. Иначе одно слово значило бы на одном экране «проверенный
домен», а на другом — «тот, кому пишем», и большое число «доноров» стояло бы
рядом с нулём принятых.

Правило здесь одно: условием для запросов (`is_donor`) и тем же условием
для одной записи (`donor_now`). Таблица `donors` при этом не меняется —
меняется только то, что видно.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.donor import DonorModel
from backend.features.core.models.run import RunCandidateModel
from backend.features.review.candidates import Decision
from backend.features.runs.exclusions import not_writing


class UnknownDonorError(ValueError):
    """Донора с таким номером нет.

    Здесь, а не у чтения базы (`browse.py`): карточка спрашивает отказ ручной
    цены у `manual_price`, а тот бросает это исключение сам, — у чтения оно
    замкнуло бы их импорты в круг.
    """


def is_donor() -> ColumnElement[bool]:
    """Условие «донор» для запроса по `donors`. Решение человека — последнее
    по всем прогонам (`donors.review`, его пишет `review.candidates`)."""
    return DonorModel.review == Decision.ACCEPTED.value


def donor_now(donor: DonorModel) -> bool:
    """То же правило для одной записи."""
    return donor.review == Decision.ACCEPTED.value


@dataclass(frozen=True, slots=True)
class Waiting:
    """Кто ждёт решения человека — путь к первым донорам."""

    #: Доменов ждут решения — каждый один раз, даже в очередях двух прогонов:
    #: решение человек принимает о домене, а не о прогоне.
    domains: int
    #: Прогоны, в очередях которых они ждут, новые первыми.
    runs: list[int]
    #: Из них ждут в очередях нескольких прогонов: в строке истории каждого прогона
    #: такой домен посчитан, и сумма «Рассмотреть» по строкам больше `domains` —
    #: числа у пункта меню (так было на проверке прода 10.10.2026).
    shared: int


async def waiting(session: AsyncSession) -> Waiting:
    """Сколько доменов ждёт решения и в очередях каких прогонов.

    Одно правило для главной («Рассмотреть домены») и для пустого экрана
    доноров: число на главной и число в подсказке «рассмотреть» совпадают.
    Разобранная очередь в список прогонов не попадает. Ждущие строки «кому
    не пишем», положенные до 11.10.2026, решения не ждут: принять их нельзя
    (`review.candidates.decide`), и в счёт они не входят.
    """
    waits = and_(
        RunCandidateModel.status == Decision.PENDING.value,
        RunCandidateModel.domain_id.not_in(select(DonorModel.domain_id).where(not_writing())),
    )
    domains = await session.scalar(
        select(func.count(func.distinct(RunCandidateModel.domain_id))).where(waits)
    )
    runs = await session.execute(
        select(RunCandidateModel.run_id)
        .where(waits)
        .group_by(RunCandidateModel.run_id)
        .order_by(RunCandidateModel.run_id.desc())
    )
    # Пара «прогон + домен» в очереди одна (`uq_run_candidates_run_domain`): больше
    # одной ждущей строки у домена — больше одной очереди.
    in_several = (
        select(RunCandidateModel.domain_id)
        .where(waits)
        .group_by(RunCandidateModel.domain_id)
        .having(func.count() > 1)
    )
    shared = await session.execute(select(func.count()).select_from(in_several.subquery()))
    return Waiting(
        domains=int(domains or 0),
        runs=[int(one) for one in runs.scalars().all()],
        shared=int(shared.scalar_one()),
    )


async def decided_in(session: AsyncSession, domain_id: int, review: str | None) -> int | None:
    """Прогон, в очереди которого о домене решают или решили.

    Не решали — самый новый прогон, где домен ждёт; решали — прогон
    последнего решения (перенесённая копия решением не считается, как
    и у `review.candidates._settle_donor`). Туда ведёт карточка кандидата:
    решение принимают в очереди прогона, а не в карточке.
    """
    if review is None:
        return (await pending_in(session, [domain_id])).get(domain_id)
    statement = (
        select(RunCandidateModel.run_id)
        .where(RunCandidateModel.domain_id == domain_id)
        .where(RunCandidateModel.status == review)
        .where(RunCandidateModel.carried.is_(False))
        .order_by(RunCandidateModel.decided_at.desc().nullslast(), RunCandidateModel.run_id.desc())
    )
    found = await session.scalar(statement.limit(1))
    return None if found is None else int(found)


async def pending_in(session: AsyncSession, domain_ids: Sequence[int]) -> dict[int, int]:
    """Самый новый прогон, в очереди которого домен ждёт решения, — каждому из этих доменов
    одним запросом (`decided_in` без решения — один домен; загрузка доноров списком — тысячи,
    `donors/bulk_entry.py`). Не ждёт нигде — домена в ответе нет."""
    if not domain_ids:
        return {}
    rows = await session.execute(
        select(RunCandidateModel.domain_id, func.max(RunCandidateModel.run_id))
        .where(RunCandidateModel.domain_id.in_(list(domain_ids)))
        .where(RunCandidateModel.status == Decision.PENDING.value)
        .group_by(RunCandidateModel.domain_id)
    )
    return {int(domain): int(run) for domain, run in rows.tuples()}
