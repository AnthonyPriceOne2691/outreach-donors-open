"""Кому писать: отбор адресатов обоих этапов и воронка этого отбора.

Отдельно от очереди писем, потому что это другой вопрос: очередь — что
уже собрано и ждёт человека, отбор — кого ещё можно собрать. Путей два —
принятые доноры Этапа 1 и рекламодатели Этапа 2, найденные обходом, — и
у каждого свой вход без параметра этапа. Этап разбирает один вход сверху
(`LetterRepository.candidates`), целиком: путь, который принимал этап,
отдавал доноров любому этапу, кроме рекламодателей.

**Отсев считается по ступеням.** Запрос мог бы вернуть просто список
годных адресатов, но тогда пустая очередь выглядела бы одинаково при
«все уже написаны» и «ни у кого нет контакта» — а это разные новости
и разные действия. Поэтому рядом со списком идёт воронка: сколько
подходящих, у скольких есть адрес, скольких вычеркнул стоп-лист,
скольким уже писали. У рекламодателей ступеней больше: без найденной
ссылки письмо не под что писать, а без свежей цены донора оффер
«мы дешевле» — обещание, которого не сдержать.

**Ступени стоп-листа и «уже писали» общие для обоих этапов.** Стоп-лист
один на оба этапа, «уже писали» — тоже: один адресат не получает письмо
и как донор, и как рекламодатель. Письмо, не дошедшее ни до кого,
«писали» не считается: следующее уходит на следующий адрес (`attempts.py`).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.util import AliasedClass

from backend.features.contacts.preference import preferred_first
from backend.features.contacts.quality import rejection_reason
from backend.features.contacts.repository import has_address
from backend.features.core.domain import DonorStatus, Stage
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import MessageModel
from backend.features.core.models.run import RunCandidateModel
from backend.features.crawl.suppliers import supplier_hosts
from backend.features.donors.price_freshness import PriceState, price_is
from backend.features.letters import attempts, other_role
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.compose import FoundLink, NicheOffer
from backend.features.letters.funnel import AdvertiserFunnel, Funnel
from backend.features.letters.offer_addresses import (
    advertiser_addresses,
    advertiser_domains,
    donor_geo_of,
)
from backend.features.runs.exclusions import not_writing, not_writing_reason, writable


@dataclass(frozen=True, slots=True)
class Candidate:
    """Кому можно написать, и адрес, на который: донор или рекламодатель."""

    domain_id: int
    host: str
    contact_id: int
    email: str
    dr: int | None
    #: Найденная ссылка — только у рекламодателя: под неё пишется письмо.
    link: FoundLink | None = None
    #: Оффер бизнесу ниши (`letters/niche_recipients.py`) — вместо ссылки.
    niche: NicheOffer | None = None
    #: Номер попытки: больше единицы — прежние письма не дошли, и это
    #: письмо уходит на следующий адрес (`attempts.py`). Едет в ключ письма.
    attempt: int = 1
    #: О чём сайт — цитата его страницы, сохранённая судьёй: вступление письма.
    about: str | None = None


@dataclass(frozen=True, slots=True)
class LetterAddress:
    """Куда ушло бы первое письмо донору — адрес или причина, почему никуда."""

    contact_id: int | None = None
    #: Почему письмо не соберётся ни на один адрес. Пусто вместе с адресом —
    #: у донора нет адресов вовсе, и сказать тут нечего.
    blocked: str | None = None
    #: Что сказать рядом с адресом: прежние письма не дошли, и письмо уйдёт
    #: не туда, куда уходило первое.
    note: str | None = None


def _filled(column: Any) -> ColumnElement[bool]:
    """Колонка не пуста и не из одних пробелов: пустой анкор — не анкор."""
    return func.coalesce(func.trim(column), "") != ""


#: Любой запрос отбора: ступени стоп-листа и «уже писали» дописывают
#: условия и не трогают набор колонок, поэтому тип сохраняется.
_Query = TypeVar("_Query", bound=Select[Any])


class Recipients:
    """Отбор адресатов на настоящей базе."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- доноры (Этап 1) и общие ступени ---

    def _suitable(self) -> Select[tuple[int]]:
        return (
            select(DomainModel.id)
            .join(DonorModel, DonorModel.domain_id == DomainModel.id)
            .where(DonorModel.status == DonorStatus.SUITABLE)
        )

    def _accepted(self, statement: _Query, run_ids: Sequence[int] = ()) -> _Query:
        """Принятые человеком — и, если названы прогоны, принятые в них.

        Пороги отвечают «годен ли по цифрам», человек — «берём ли»: без
        этой ступени первые письма прогона 23.09.2026 ушли бы x.com
        и microsoft.com. Прогоны сужают рассылку до своей страны и ниши:
        из всей базы в неё попадали бы сайты чужих ниш и стран.
        """
        statement = statement.where(DonorModel.review == "accepted")
        if not run_ids:
            return statement
        in_runs = (
            select(RunCandidateModel.id)
            .where(RunCandidateModel.domain_id == DomainModel.id)
            .where(RunCandidateModel.run_id.in_(run_ids))
            .where(RunCandidateModel.status == "accepted")
            .exists()
        )
        return statement.where(in_runs)

    def _has_contact(self, statement: _Query) -> _Query:
        """Ступень «с адресом» — правилом главной и списка доноров (`has_address`)."""
        return statement.where(has_address(DomainModel.id))

    @staticmethod
    def _suppressed_domain(stage: Stage) -> ColumnElement[bool]:
        """Донор в стоп-листе целиком. Пустой этап в записи — «на обоих этапах»."""
        stage_matches = or_(SuppressionModel.stage.is_(None), SuppressionModel.stage == stage)
        return (
            select(SuppressionModel.id)
            .where(SuppressionModel.domain_id == DomainModel.id)
            .where(stage_matches)
            .where(SuppressionModel.in_force(datetime.now(UTC)))
            .exists()
        )

    @staticmethod
    def _suppressed_email(
        contact: type[ContactModel] | AliasedClass[ContactModel], stage: Stage
    ) -> ColumnElement[bool]:
        """Этот адрес в стоп-листе."""
        stage_matches = or_(SuppressionModel.stage.is_(None), SuppressionModel.stage == stage)
        return (
            select(SuppressionModel.id)
            .where(SuppressionModel.email == contact.email)
            .where(stage_matches)
            .where(SuppressionModel.in_force(datetime.now(UTC)))
            .exists()
        )

    def _not_suppressed(self, statement: _Query, stage: Stage) -> _Query:
        """Стоп-лист работает на двух уровнях: адрес блокирует себя, донор —
        все свои адреса. Здесь — про адрес, выбранный запросом отбора."""
        return statement.where(~self._suppressed_domain(stage)).where(
            ~self._suppressed_email(ContactModel, stage)
        )

    def _address_left(self, stage: Stage, *, fresh: bool = False) -> ColumnElement[bool]:
        """У донора есть адрес вне стоп-листа — для воронки, где адрес ещё
        не выбран. `fresh` — и живой, на который писем ещё не уходило.

        Адрес в стоп-листе блокирует себя, а не донора: воронка спрашивает
        «есть ли куда писать», а не «чист ли каждый адрес». Иначе донор
        с одним отписавшимся ящиком из трёх выпадал бы из воронки, оставаясь
        в сборке, и числа экрана расходились бы с очередью.
        """
        contact = aliased(ContactModel)
        conditions = [contact.domain_id == DomainModel.id, ~self._suppressed_email(contact, stage)]
        if fresh:
            conditions.append(attempts.fresh(contact))
        return and_(~self._suppressed_domain(stage), select(contact.id).where(*conditions).exists())

    def _reachable(self, statement: _Query, stage: Stage, *, fresh: bool = False) -> _Query:
        return statement.where(self._address_left(stage, fresh=fresh))

    def _not_written(self, statement: _Query) -> _Query:
        """Одно письмо на адресата за раз (docs/OUTREACH_THREADS.md) — на оба этапа.

        Не по кампании: вторая кампания — это второе письмо тому же
        человеку, и для него это рассылка по всем найденным ящикам, то есть
        спам. И не по этапу: один адресат не получает письмо и как донор,
        и как рекламодатель — тот же довод, что у общего стоп-листа. Сайт,
        которому мы предложили покупать размещения дешевле, не должен через
        неделю получить вопрос о цене своего, и наоборот.

        «Писали» — письмо дошло, в пути, остановлено человеком или на него
        ответили. Не дошедшее ни до кого письмо не в счёт: донор его
        не видел, и следующее уходит на следующий адрес — до потолка
        попыток (`attempts.py`).
        """
        return statement.where(attempts.open_for_letter(DomainModel.id))

    async def _last_steps(self, statement: _Query, stage: Stage) -> dict[str, int]:
        """«Ещё не писали» и разбор её: кому на следующий адрес, у кого адреса кончились."""
        domain = DomainModel.id
        can_write = self._reachable(self._not_written(statement), stage, fresh=True)
        dead_only = statement.where(
            attempts.written_before(domain),
            ~attempts.live_letter(domain),
            ~attempts.answered(domain),
        )
        no_way = ~and_(attempts.under_cap(domain), self._address_left(stage, fresh=True))
        return {
            "not_written": await self._count(can_write),
            "next_address": await self._count(can_write.where(attempts.written_before(domain))),
            "exhausted": await self._count(dead_only.where(no_way)),
        }

    async def donor_funnel(self, *, run_ids: Sequence[int] = ()) -> Funnel:
        """Воронка отбора доноров: где именно кончились адресаты Этапа 1."""
        base = self._suitable()
        accepted = self._accepted(base, run_ids)
        outside = writable(accepted)
        with_contact = self._has_contact(outside)
        not_suppressed = self._reachable(with_contact, Stage.DONORS)

        return Funnel(
            suitable=await self._count(base),
            accepted=await self._count(accepted),
            writable=await self._count(outside),
            with_contact=await self._count(with_contact),
            not_suppressed=await self._count(not_suppressed),
            **await self._last_steps(not_suppressed, Stage.DONORS),
        )

    def _donor_picks(self, run_ids: Sequence[int] = ()) -> Select[Any]:
        """Один адрес на донора, которому можно писать, — лучший по порядку
        `preferred_first` среди живых адресов вне стоп-листа, на которые
        писем ещё не уходило.

        Им пользуются и сборка очереди (`candidates`), и карточка донора
        (`letter_address`): «на какой адрес уйдёт письмо» — один запрос,
        а не два похожих.
        """
        inner = (
            select(
                DomainModel.id.label("domain_id"),
                DomainModel.host.label("host"),
                ContactModel.id.label("contact_id"),
                ContactModel.email.label("email"),
                DonorModel.dr.label("dr"),
                attempts.attempt_number(DomainModel.id, Stage.DONORS).label("attempt"),
                DomainModel.judge_quote.label("about"),
            )
            .join(DonorModel, DonorModel.domain_id == DomainModel.id)
            .join(ContactModel, ContactModel.domain_id == DomainModel.id)
            .where(DonorModel.status == DonorStatus.SUITABLE)
            .where(attempts.fresh(ContactModel))
            .distinct(DomainModel.id)
            .order_by(DomainModel.id, *preferred_first())
        )
        inner = writable(self._accepted(inner, run_ids))
        inner = self._not_suppressed(inner, Stage.DONORS)
        return self._not_written(inner)

    async def letter_address(
        self, domain_id: int, *, seen: Collection[Stage] = other_role.ONLY_DONORS
    ) -> LetterAddress:
        """На какой адрес ушло бы первое письмо донору, если собрать очередь сейчас, — или почему
        не ушло бы никакое.

        Адрес — тот же запрос, что у сборки (`_donor_picks`), суженный до донора; и та же
        перепроверка адреса, что у сборки перед письмом (`building._bad_address`): не прошедший её
        адрес сборка пропускает вместе с донором, а не переходит к следующему. Причина отказа нужна
        экрану, только когда адреса нет: называется первое невыполненное условие сборки (письмо
        чужого этапа в нём — подробно, если этап в `seen`).
        """
        picked = (
            await self._session.execute(self._donor_picks().where(DomainModel.id == domain_id))
        ).first()
        if picked is None:
            return LetterAddress(blocked=await self._why_not(domain_id, seen))
        bad = rejection_reason(picked.email)
        if bad is not None:
            return LetterAddress(
                blocked=f"письмо не соберётся: адрес для него не проходит проверку ({bad})"
            )
        earlier = await self._session.scalar(  # снятое ссылкой не уходило (`attempts.withdrawn`)
            select(func.count(MessageModel.id)).where(
                MessageModel.domain_id == domain_id,
                MessageModel.step == FIRST_STEP,
                ~attempts.withdrawn(MessageModel),
            )
        )
        return LetterAddress(
            contact_id=picked.contact_id,
            note=attempts.next_address_note(int(earlier)) if earlier else None,
        )

    async def _why_not(self, domain_id: int, seen: Collection[Stage]) -> str | None:
        """Первое условие сборки, которое донор не прошёл. `None` — адресов нет.

        Условия — списком в порядке сборки: первое невыполненное и есть
        ответ. Письма и ответы идут раньше адресов: «донор ответил» важнее,
        чем то, что его адреса к тому же кончились. Письмо сайту в другой роли —
        раньше всего: «донору уже писали» о письме продаж — неправда (`other_role`).
        """
        one = select(DomainModel.id).where(DomainModel.id == domain_id)
        if not await self._exists(self._has_contact(one)):
            return None
        if (other := await other_role.letter_to(self._session, domain_id)) is not None:
            return other_role.words(other, seen=seen)
        donor = one.join(DonorModel, DonorModel.domain_id == DomainModel.id)
        domain = DomainModel.id
        off = await not_writing_reason(self._session, domain_id)
        checks: tuple[tuple[Select[Any], str], ...] = (
            (
                donor.where(DonorModel.status == DonorStatus.SUITABLE),
                "письма не собираются: донор не прошёл пороги",
            ),
            (self._accepted(donor), "письма уходят только донорам, принятым человеком"),
            # «Кому не пишем» — после приёма, как в сборке; слова — по классу домена.
            (donor.where(~not_writing()), f"письма не собираются: {off}"),
            (one.where(~attempts.answered(domain)), attempts.ANSWERED),
            (one.where(~attempts.pending_letter(domain)), attempts.PENDING_LETTER),
            (one.where(~attempts.live_letter(domain)), attempts.WRITTEN),
            (one.where(attempts.under_cap(domain)), attempts.CAPPED),
            (one.where(attempts.fresh_address(domain)), attempts.EXHAUSTED),
        )
        for passed, refusal in checks:
            if not await self._exists(passed):
                return refusal
        if await self._exists(one.where(attempts.written_before(domain))):
            # Прежние адреса не дошли, а не в стоп-листе: «все» было бы неправдой.
            return "остальные адреса донора в стоп-листе"
        return "все адреса донора в стоп-листе"

    async def _exists(self, statement: Select[Any]) -> bool:
        return (await self._session.execute(statement.limit(1))).first() is not None

    async def _count(self, statement: Select[Any]) -> int:
        rows = await self._session.execute(select(func.count()).select_from(statement.subquery()))
        return int(rows.scalar_one())

    async def donor_candidates(self, *, limit: int, run_ids: Sequence[int] = ()) -> list[Candidate]:
        """Кому из доноров писать, по одному адресу на донора.

        Лучший адрес — тот, с которого уже отвечали: дальше пишем тому,
        кто отвечает, а не в ящик, где письмо пролежало неделю. Дальше
        по оценке проверки адреса, дальше по возрасту записи. Мёртвые
        адреса и адреса, куда письмо уже уходило, не берутся вовсе.

        Параметра этапа здесь нет нарочно: с ним этот путь молча отдавал
        доноров любому этапу, кроме рекламодателей, — новому тоже.
        """
        picked = self._donor_picks(run_ids).subquery()
        rows = await self._session.execute(
            select(picked).order_by(picked.c.dr.desc().nullslast(), picked.c.domain_id).limit(limit)
        )
        return [
            Candidate(
                domain_id=row.domain_id,
                host=row.host,
                contact_id=row.contact_id,
                email=row.email,
                dr=row.dr,
                attempt=row.attempt,
                about=row.about,
            )
            for row in rows
        ]

    # --- рекламодатели (Этап 2) ---

    @staticmethod
    def _with_link(statement: _Query) -> _Query:
        """Есть под что писать: площадка, страница и анкор найденной ссылки. Письмо
        рекламодателю пишется под конкретную ссылку, и без любой из трёх частей — про ничто."""
        return statement.where(
            _filled(AdvertiserModel.best_donor_host),
            _filled(AdvertiserModel.best_page_url),
            _filled(AdvertiserModel.best_anchor),
        )

    @staticmethod
    def _fresh_price(statement: _Query, moment: datetime, suppliers: Collection[str]) -> _Query:
        """Цена донора, на чьей площадке нашли ссылку, не старше срока.

        Оффер «мы дешевле» держится на этой цене, хотя и не называет её:
        протухшая превращает его в обещание, которого не сдержать.
        Требование: цена не старше срока свежести, старше — сначала перезапрос.
        Площадку поставщика (`suppliers` — `crawl/suppliers.supplier_hosts`) не предлагаем
        тоже: её рекламодатели — чужие клиенты (сверка ТЗ 12.10.2026).
        """
        donor_domain = aliased(DomainModel)
        fresh = (
            select(DonorModel.id)
            .join(donor_domain, donor_domain.id == DonorModel.domain_id)
            .where(donor_domain.host == func.lower(AdvertiserModel.best_donor_host))
            # Свежесть — одним правилом с таблицей доноров и обходом (12.10.2026).
            .where(price_is(PriceState.FRESH, moment))
            .where(~not_writing())  # площадку из «кому не пишем» рекламодателю не предлагаем
            .where(donor_domain.host.not_in(sorted(suppliers)))
            .exists()
        )
        return statement.where(fresh)

    async def advertiser_funnel(self, *, now: datetime | None = None) -> AdvertiserFunnel:
        moment = now or datetime.now(UTC)
        base = advertiser_domains()
        with_link = self._with_link(base)
        fresh_price = self._fresh_price(with_link, moment, await supplier_hosts(self._session))
        with_contact = self._has_contact(fresh_price)
        not_suppressed = self._reachable(with_contact, Stage.ADVERTISERS)

        return AdvertiserFunnel(
            advertisers=await self._count(base),
            with_link=await self._count(with_link),
            fresh_price=await self._count(fresh_price),
            with_contact=await self._count(with_contact),
            not_suppressed=await self._count(not_suppressed),
            **await self._last_steps(not_suppressed, Stage.ADVERTISERS),
        )

    async def picks(self, stage: Stage, run_ids: Sequence[int] = ()) -> Select[Any]:
        """Адрес первого письма на каждого адресата этапа — выбор сборки: по нему экран
        считает проверку адресов перед письмом (`address_gate.funnel_counts`)."""
        if stage is Stage.DONORS:
            return self._donor_picks(run_ids)
        return await self._advertiser_picks()

    async def _advertiser_picks(self, now: datetime | None = None) -> Select[Any]:
        """Один адрес на рекламодателя, которому можно писать, — как `_donor_picks`."""
        inner = (
            advertiser_addresses(
                AdvertiserModel.points.label("points"),
                AdvertiserModel.donors.label("donors"),
                AdvertiserModel.best_donor_host.label("donor_host"),
                AdvertiserModel.best_page_url.label("page_url"),
                AdvertiserModel.best_anchor.label("anchor"),
                donor_geo_of(AdvertiserModel.best_donor_host).label("donor_geo"),
            )
            .distinct(DomainModel.id)
            .order_by(DomainModel.id, *preferred_first())
        )
        inner = self._with_link(inner)
        suppliers = await supplier_hosts(self._session)
        inner = self._fresh_price(inner, now or datetime.now(UTC), suppliers)
        inner = self._not_suppressed(inner, Stage.ADVERTISERS)
        return self._not_written(inner)

    async def advertiser_candidates(
        self, *, limit: int, now: datetime | None = None
    ) -> list[Candidate]:
        """Рекламодатели, которым можно написать, по одному адресу на домен.

        Сначала самые доказательные: балл, потом число наших доноров,
        на которых он размещается. Если письма за раз кончатся на середине,
        они кончатся на сомнительных, а не на случайных.
        """
        picked = (await self._advertiser_picks(now)).subquery()
        rows = await self._session.execute(
            select(picked)
            .order_by(picked.c.points.desc(), picked.c.donors.desc(), picked.c.domain_id)
            .limit(limit)
        )
        return [
            Candidate(
                domain_id=row.domain_id,
                host=row.host,
                contact_id=row.contact_id,
                email=row.email,
                dr=None,
                link=FoundLink(
                    donor_host=row.donor_host.strip().lower(),
                    page_url=row.page_url.strip(),
                    anchor=row.anchor.strip(),
                    donor_geo=row.donor_geo,
                ),
                attempt=row.attempt,
            )
            for row in rows
        ]
