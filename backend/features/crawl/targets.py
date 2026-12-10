"""Кого обходить: доноры, принятые человеком, с известной и свежей ценой.

Требование прямое: запускаем только по донорам с известной ценой (из базы
или заведённой вручную), и цена должна быть свежей — устаревшую сначала
перезапрашиваем у донора. Откуда цена — из ответа донора или
указана человеком (`donors/manual_price.py`), — отбору всё равно: поля
одни, и ручная цена стареет по тому же сроку.
До этого модуля обход брал домены из командной строки и проверял
их только на robots.txt.

**Почему это не формальность.** Весь оффер рекламодателю строится
на фразе «мы дешевле». Дешевле чего — знает только цена донора, и цена
протухшая делает эту фразу обещанием, которого мы не сдержим. Обход
донора без цены тратит трафик и время на площадку, по которой всё равно
нельзя написать ни одного письма.

**Протухшая цена и отсутствие цены — разные состояния**, и различать их
обязательно: у первой есть что перезапросить, у второй нет. Поэтому
у отбора два исхода, а не один. Перезапрашивает человек нажатием
(`letters/price_recheck.py`, 12.10.2026) — тот же список протухших.

**Донора-каталога ночной круг не обходит** (решение владельца 11.11.2026, `skip_catalogs`). Карточки
каталога — не рекламодатели, и судья им не пишет (`judge_rules.advise`): обходить такого донора
каждую ночь — трафик и место в круге ни за что. Каталог — признак по судам самого донора
(`judge_store.catalog_donors`), без списка доменов; у донора, чьих пар рассужено мало, признака
нет, и он обходится как все. Кнопка человека, загрузки и глубокие обходы каталог берут как
раньше: откладывает его только тот, кто попросил.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import filters as cfg
from backend.config import llm as llm_cfg
from backend.features.core.domain import DonorStatus
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.crawl.judge_store import catalog_donors, cohort_of
from backend.features.crawl.launch import crawl_host
from backend.features.crawl.suppliers import supplier_hosts
from backend.features.donors.standing import is_donor
from backend.features.runs.exclusions import not_writing

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Targets:
    """Кого обходим и кого не стали, с причинами.

    Причины нужны не для красоты отчёта: «доноров с ценой нет»
    и «у всех цена протухла» — разные новости, и вторая означает, что
    сначала надо перезапросить цены, а не чинить обход.
    """

    hosts: list[str] = field(default_factory=list)
    no_price: list[str] = field(default_factory=list)
    stale_price: list[str] = field(default_factory=list)
    supplier: list[str] = field(default_factory=list)
    #: Доноры-каталоги, которых отбор отложил по просьбе (`skip_catalogs`); без неё список пуст.
    catalog: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, int]:
        return {
            "к обходу": len(self.hosts),
            "цены нет": len(self.no_price),
            "цена протухла": len(self.stale_price),
            "донор-поставщик": len(self.supplier),
        }


async def choose(
    session: AsyncSession,
    *,
    limit: int | None = 10,
    ttl_days: int = cfg.PRICE_TTL_DAYS,
    now: datetime | None = None,
    skip_catalogs: bool = False,
) -> Targets:
    """Доноры, по которым можно искать рекламодателей: принятые человеком — то же условие,
    что у экрана «Доноры» (`is_donor`), — и годные по порогам. Одно «подходит» звало в
    обход и отклонённого с ценой (проверка QA 10.10.2026). Порядок — по свежести цены:
    у самых свежих оффер «мы дешевле» опирается на самое надёжное число; при равной — по заведению
    донора: без второго ключа равных отдавал как ляжет план запроса — обратный проход индекса по
    дате ставил последних заведённых первыми (тест обхода 24/7 мигал, 18.11.2026). `limit=None` — к обходу
    все: очередь загрузки (`backlog.py`) сверяет с отбором тысячи загруженных. `skip_catalogs` —
    отложить доноров-каталоги (шапка): так зовёт только ночной круг.
    """
    moment = now or datetime.now(UTC)
    border = moment - timedelta(days=ttl_days)
    targets = Targets()

    # Поставщики — общим правилом с переводом: обе таблицы и только действующие записи.
    # До сверки ТЗ 11.10.2026 здесь читалась одна `supplier_donors`, и целиком — с истёкшими.
    suppliers = await supplier_hosts(session, now=moment)
    catalogs = await _catalogs(session) if skip_catalogs else frozenset()

    rows = (
        await session.execute(
            select(DomainModel.host, DonorModel.last_price, DonorModel.last_price_at)
            .join(DonorModel, DonorModel.domain_id == DomainModel.id)
            # «Кому не пишем» (крупный сайт, СМИ, зона, платформа) — не обходим: оффер
            # рекламодателям на такой площадке не строим (`runs.exclusions.not_writing`).
            .where(is_donor(), DonorModel.status == DonorStatus.SUITABLE, ~not_writing())
            .order_by(DonorModel.last_price_at.desc().nullslast(), DonorModel.id)
        )
    ).all()

    for host, price, priced_at in rows:
        if host.lower() in suppliers:
            targets.supplier.append(host)
        elif price is None or priced_at is None:
            targets.no_price.append(host)
        elif priced_at < border:
            targets.stale_price.append(host)
        elif crawl_host(host) in catalogs:
            targets.catalog.append(host)
        elif limit is None or len(targets.hosts) < limit:
            targets.hosts.append(host)

    logger.info("обход: отбор доноров — %s", targets.as_dict())
    return targets


async def _catalogs(session: AsyncSession) -> frozenset[str]:
    """Доноры-каталоги по их судам в нынешней когорте судьи рекламодателей — хостами, как их пишет
    обход: суд хранит донора именем обхода, а отбор читает его из таблицы доменов."""
    found = await catalog_donors(session, cohort_of(llm_cfg.ADVERTISER_JUDGE_MODEL))
    return frozenset(crawl_host(host) for host in found)


def explain(targets: Targets) -> list[str]:
    """Что сказать человеку, если обходить некого.

    Сообщение называет, что делать: «доноров нет» без продолжения —
    полсообщения.
    """
    notes: list[str] = []
    if targets.hosts:
        return notes
    if targets.stale_price:
        notes.append(
            f"У {len(targets.stale_price)} доноров цена старше {cfg.PRICE_TTL_DAYS} дней. "
            "Оффер «мы дешевле» на протухшей цене — обещание, которого не сдержать: "
            "сначала перезапрос цены — кнопкой «Перезапросить цену» здесь же или на "
            "карточке донора."
        )
    if targets.no_price:
        notes.append(
            f"У {len(targets.no_price)} доноров цены нет вовсе — по ним Этап 2 не запускается. "
            "Цену, которую знаете сами, можно указать вручную на карточке донора."
        )
    if targets.supplier:
        notes.append(
            f"{len(targets.supplier)} доноров в стоп-листе поставщиков — их рекламодателей "
            "не трогаем."
        )
    if not notes:
        notes.append(
            "Принятых доноров нет: сначала прогон Этапа 1 и решение по его кандидатам — "
            "или донор, заведённый вручную с ценой, которую агентство знает само."
        )
    return notes
