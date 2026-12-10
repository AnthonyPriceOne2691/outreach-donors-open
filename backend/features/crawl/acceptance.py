"""Приёмка Этапа 2 по донору: сколько рекламодателей найдено, сколько из переведённых
с адресом, какой доле ушло письмо.

ТЗ, Этап 2, «Приёмка»: по донору — порог рекламодателей с контактами (дедуплицировано)
и порог доли из них, которой ушли письма (`TARGET_WITH_ADDRESS`, `TARGET_SENT_SHARE`).
До 12.10.2026 этих чисел не было нигде (сверка ТЗ 11.10.2026): перевод знал
«рекламодателей N, с адресом M» на всех донорах сразу, а письма — на всех рекламодателях.

**Рекламодатель донора — кандидат его последнего обхода, которому пишем**
(`advertiser_rules.writes_to`): «куплено» скоринга или «пишем» человека, без «не
пишем» — условие перевода. Кандидаты донора уже по одному на домен (`crawl/gate.py`) —
это и есть «дедуплицировано». Домен у двух доноров считается у обоих: он рекламодатель
каждого из них, а письмо ему одно.

**С адресом и «ушло» — только среди переведённых** (проверка ветки 12.10.2026): адрес
ищут и письмо пишут рекламодателю из `advertisers`, которому пишем
(`advertiser_rules.in_work`). Домен, снятый стоп-листом при переводе, с адресом от
Этапа 1 приёмку не украшает: письма ему не будет. Адрес — в базе (`has_address`),
«ушло» — платформа приняла хоть одно письмо Этапа 2 (`OfferFlags.gone`); доля — от
тех, что с адресом.

**Донор-поставщик — помечен и в сумму не идёт.** Его рекламодателей не трогаем:
перевод их отсеивает, и порог ему не задача. Поставщик — правилом перевода
(`crawl/suppliers.supplier_hosts`): запись стоп-листа с причиной «поставщик» или прежний
список консоли. До 12.10.2026 приёмка читала только прежний список, и поставщик,
внесённый экраном «Стоп-лист» или `suppliers-import`, в ней шёл обычным донором.

**Все доноры вместе — справочно, по разным доменам.** Критерий ТЗ — по донору; сумма
отвечает на оговорку самого ТЗ («Арифметика», п. 6: порог с одного донора — на грани),
и домен у двух доноров в ней один.

**Что нашёл обход — рядом** (`findings.py`, 23.10.2026): домены по вердиктам
и страницы со ссылками на рекламодателей — по тем же строкам кандидатов. Рекламодателей
донора ровно столько, сколько «куплено» без «не пишем», и ещё тех, кому человек сказал
«пишем» сверх него; в строке «вместе» эти числа — суммой по донорам, без поставщиков.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import ColumnElement, Select, Subquery, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.features.contacts.repository import has_address
from backend.features.core.models.advertiser import CandidateModel
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.crawl import CrawlRunModel
from backend.features.core.models.domain import DomainModel
from backend.features.crawl.advertiser_rules import in_work, writes_to
from backend.features.crawl.findings import Findings, by_donor, together
from backend.features.crawl.offer_state import OfferFlags
from backend.features.crawl.suppliers import supplier_hosts

#: Доноров на странице приёмки (слово Anthony 05.11.2026): все строки одной таблицей были
#: простынёй. Размер называет сервер.
PAGE_SIZE = 15
#: Больше за раз не отдаётся: без границы ответ рос бы вместе с базой.
MAX_PAGE_SIZE = 200
#: Порог ТЗ: рекламодателей с контактами у донора.
TARGET_WITH_ADDRESS = 100
#: Порог ТЗ: доля рекламодателей с контактами, которым ушло письмо.
TARGET_SENT_SHARE = 0.70


@dataclass(frozen=True, slots=True)
class Tally:
    """Числа приёмки: найдено, переведено, с адресом, письмо ушло."""

    found: int = 0
    #: Из найденных — рекламодатели, которым пишем: перевод их завёл, стоп-листы не сняли.
    promoted: int = 0
    #: Из переведённых — с адресом в базе.
    with_address: int = 0
    #: Из тех, что с адресом, — кому ушло письмо.
    sent: int = 0

    @property
    def sent_share(self) -> float | None:
        """Доля ушедших от тех, что с адресом; адресов нет — `None`, а не ноль."""
        return self.sent / self.with_address if self.with_address else None

    @property
    def accepted(self) -> bool:
        """Порог ТЗ пройден: с адресом не меньше порога, и письмо ушло не меньшей доле из них."""
        share = self.sent_share
        return (
            self.with_address >= TARGET_WITH_ADDRESS
            and share is not None
            and share >= TARGET_SENT_SHARE
        )


@dataclass(frozen=True, slots=True)
class DonorTally:
    """Приёмка одного обойдённого донора."""

    host: str
    tally: Tally
    #: Донор-поставщик: его рекламодателей не трогаем, порог ему не задача.
    supplier: bool = False
    #: Что нашёл обход: домены по вердиктам и страницы со ссылками (`findings.py`).
    findings: Findings = field(default_factory=Findings)


@dataclass(frozen=True, slots=True)
class Acceptance:
    donors: list[DonorTally]
    #: Сколько обойдённых доноров всего — строк может быть меньше (страница).
    total: int
    #: Все доноры вместе, кроме поставщиков, — по разным доменам. Справочно.
    overall: Tally
    #: Что нашли обходы всех доноров вместе, кроме поставщиков, — суммой по донорам.
    overall_findings: Findings


def found_rows(*narrowed: ColumnElement[bool]) -> Select[tuple[str, str, int]]:
    """Рекламодатели доноров: донор, домен, номер домена в базе (если завели). `narrowed` —
    условия на кандидата: панель спрашивает те же строки по обходам своей выборки."""
    domain = aliased(DomainModel)
    return (
        select(
            CandidateModel.donor_host.label("donor"),
            CandidateModel.target_root.label("root"),
            domain.id.label("domain_id"),
        )
        .outerjoin(domain, domain.host == CandidateModel.target_root)
        .where(writes_to(), *narrowed)
        .distinct()
    )


def distinct_domains(rows: Subquery) -> ColumnElement[int]:
    """Счёт доменов, а не строк: у суммы по донорам домен двух доноров — один."""
    return func.count(func.distinct(rows.c.root))


def promoted_row(rows: Subquery) -> ColumnElement[bool]:
    """Домен строки `rows` — рекламодатель, которому пишем: перевод его завёл."""
    return (
        select(AdvertiserModel.id)
        .where(AdvertiserModel.domain_id == rows.c.domain_id, in_work())
        .exists()
    )


def addressed_row(rows: Subquery) -> ColumnElement[bool]:
    """Из переведённых — с адресом в базе: шаг воронки считается только среди них."""
    return and_(promoted_row(rows), has_address(rows.c.domain_id))


def tally_columns(rows: Subquery, flags: OfferFlags) -> tuple[ColumnElement[int], ...]:
    """Четыре числа приёмки над строками `rows` — счётом с условием, одним запросом."""
    domains = distinct_domains(rows)
    addressed = addressed_row(rows)
    return (
        domains,
        domains.filter(promoted_row(rows)),
        domains.filter(addressed),
        domains.filter(and_(addressed, flags.gone())),
    )


def tally_of(numbers: Sequence[Any]) -> Tally:
    found, promoted, with_address, sent = (int(number or 0) for number in numbers)
    return Tally(found=found, promoted=promoted, with_address=with_address, sent=sent)


def not_supplier(rows: Subquery, suppliers: Collection[str]) -> ColumnElement[bool]:
    """Донор строки — не поставщик: его рекламодателей не трогаем, и в суммах их нет."""
    return func.lower(rows.c.donor).not_in(suppliers) if suppliers else rows.c.donor.is_not(None)


async def acceptance(session: AsyncSession, *, limit: int, offset: int = 0) -> Acceptance:
    """Приёмка по обойдённым донорам страницей (`limit` строк с `offset`) и всех вместе:
    итог считается по всем донорам, а не по странице.

    Донор — каждый, у кого есть обход, в том числе без рекламодателей: «обошли
    и не нашли никого» — тоже ответ приёмке. Сверху — у кого найдено больше; порядок
    полный, до имени донора: строка со стыка страниц не теряется и не задваивается.
    """
    rows = found_rows().subquery()
    flags = OfferFlags.build()
    per_donor = await session.execute(
        flags.joined(
            select(rows.c.donor, *tally_columns(rows, flags)).select_from(rows), rows.c.domain_id
        ).group_by(rows.c.donor)
    )
    by_host = {str(line[0]): tally_of(line[1:]) for line in per_donor.all()}
    findings = await by_donor(session)
    suppliers = await supplier_hosts(session)
    crawled = (await session.scalars(select(CrawlRunModel.host).distinct())).all()
    hosts = sorted(
        set(crawled) | set(by_host),
        key=lambda host: (-by_host.get(host, Tally()).found, host),
    )
    overall = await session.execute(
        flags.joined(select(*tally_columns(rows, flags)).select_from(rows), rows.c.domain_id).where(
            not_supplier(rows, suppliers)
        )
    )
    return Acceptance(
        donors=[
            DonorTally(
                host=host,
                tally=by_host.get(host, Tally()),
                supplier=host.lower() in suppliers,
                findings=findings.get(host, Findings()),
            )
            for host in hosts[offset : offset + limit]
        ],
        total=len(hosts),
        overall=tally_of(overall.one()),
        overall_findings=together(findings, suppliers),
    )
