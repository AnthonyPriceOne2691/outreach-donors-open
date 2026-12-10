"""Хранение исхода поиска контакта.

Два запроса, и оба про идемпотентность. `pending_hosts` отбирает доноров,
по которым за контактом ещё не ходили или ходили давно, — иначе повторный
запуск платил бы за уже пройденные домены. `save` пишет и адрес, и исход
попытки вместе с отметкой времени: без отметки нельзя отличить «не нашли»
от «ещё не искали» (okf/unchecked-vs-unsuitable.md).

Адрес принадлежит домену, а не донору: на Этапе 2 тот же сайт выступает
рекламодателем, и второй раз его контакт искать незачем.

Правило «кому искать» здесь одно (`_needs_contact`) и работает в двух
масштабах: общая очередь и один донор с его карточки. Рядом — оно же
словами (`refusal_of`): экран говорит, почему поиск не ставится, до нажатия,
а не отказом после.

**Адрес, вписанный человеком, закрывает поиск** (26.09.2026). Лестница
кончается платной ступенью, а лучше адреса, который человек взял у самого
донора, она не найдёт: такого донора общий поиск не берёт — ни в первый
раз, ни по истечении срока, — и его исход проход не перезаписывает
(`manual_address`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import ColumnElement, and_, case, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from backend.config import contacts as cfg
from backend.features.contacts import attempts
from backend.features.contacts.address_check import found_mark
from backend.features.contacts.ladder import LadderResult
from backend.features.core.domain import ContactSource, ContactStatus, DonorStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.donors.standing import donor_now, is_donor
from backend.features.runs.exclusions import not_writing, not_writing_reason

logger = logging.getLogger(__name__)


def has_address(domain_id: ColumnElement[int] | InstrumentedAttribute[int]) -> ColumnElement[bool]:
    """У домена есть адрес — строка в `contacts`, любая: найденная лестницей,
    вписанная человеком, та, с которой ответили, и та, на которую письмо не дошло.

    Одно правило «с адресом» для главной, списка доноров и воронки писем
    (проверка прода 10.10.2026: «Обзор» считал по исходу поиска, «Письма» — по
    строкам адресов, и «Написали» выходило больше, чем «С адресом» на «Обзоре»).
    Взято правило писем: по строкам адресов сборка выбирает, куда писать,
    а исход поиска — итог последнего прохода лестницы, и он пишет «адреса нет»
    рядом с адресом, оставшимся от прежнего (повторный поиск по сроку, `refind`
    не снимает адрес с перепиской). Так «Написали» не больше «С адресом»: письмо
    уходит только на адрес. Что живые адреса кончились, говорит своя строка
    «Писем» («адреса кончились у N»), а не меньшее число.
    """
    return select(ContactModel.id).where(ContactModel.domain_id == domain_id).exists()


def manual_address() -> ColumnElement[bool]:
    """У донора есть адрес, вписанный человеком (`ContactSource.MANUAL`).

    Так же записан и адрес, с которого донор ответил (`replies`): он тоже
    пришёл от самого донора, и лестница его не улучшит.
    """
    return (
        select(ContactModel.id)
        .where(ContactModel.domain_id == DonorModel.domain_id)
        .where(ContactModel.source == ContactSource.MANUAL)
        .exists()
    )


def _needs_contact(now: datetime, ttl_days: int) -> ColumnElement[bool]:
    """Кому пора искать контакт: принятым человеком донорам без свежей попытки.

    Только принятым: контакт ищется после решения человека, а не до. Прогон
    23.09.2026 искал адреса всем «годным» по порогам — и нашёл
    `copyright@x.com` и `weee@microsoft.com`. Со скрейпером это время,
    с платным сервисом — деньги за каждый бренд и госсайт.

    И без вписанного руками адреса: он лучше всего, что найдёт лестница,
    а её последняя ступень платная. И не тем, кому не пишем по ТЗ, — крупному
    сайту и домену из списков, принятым до правила 11.10.2026 (`runs.exclusions`):
    адрес, на который письмо не уйдёт, — деньги впустую.
    """
    return and_(
        DonorModel.status == DonorStatus.SUITABLE,
        is_donor(),
        ~not_writing(),
        ~manual_address(),
        attempts.waiting(DonorModel, now=now, ttl_days=ttl_days, unasked=attempts.general_queue()),
    )


class SearchRefusedError(ValueError):
    """Поиск адреса этому донору сейчас не ставится. Текст говорит почему."""


#: Отказ, который правило вынесло, а объяснение не нашло. Так быть не должно:
#: `refusal_of` читает вслух то же правило, что `_needs_contact` проверяет
#: запросом. Если случилось — отказ всё равно честный, а расхождение в журнале.
UNEXPLAINED = "Донор не ждёт поиска адреса по общему правилу — причину назвать не удалось."


def not_entitled(donor: DonorModel) -> str | None:
    """Кому поиск не положен вовсе, пока не изменится сам донор: не подходит
    по порогам или не принят человеком. Первые два условия `_needs_contact`."""
    if donor.status is DonorStatus.UNCHECKED:
        return "Адрес ищут только подходящим донорам, а этого пороги ещё не проверяли."
    if donor.status is not DonorStatus.SUITABLE:
        return "Адрес ищут только подходящим донорам — этот не прошёл пороги."
    if donor.review == "rejected":
        return "Донора отклонил человек — адрес ему не ищут."
    if not donor_now(donor):
        return (
            "Адрес ищут после решения человека: донора сначала принимают на рассмотрении прогона."
        )
    return None


#: Почему не ищут донору с вписанным руками адресом.
MANUAL_REFUSAL = (
    "Адрес вписан человеком — лестницей его не ищут: лучше она не найдёт, "
    "а её последняя ступень платная."
)


def refusal_of(
    donor: DonorModel,
    *,
    now: datetime,
    ttl_days: int = cfg.CONTACT_TTL_DAYS,
    manual: bool = False,
    not_writing: str | None = None,
) -> str | None:
    """Почему донору сейчас не ищут адрес — словами для экрана. `None` — ищут.

    Это `_needs_contact`, прочитанное вслух, условие за условием и в том же
    порядке. Решает всё равно запрос (`search_refusal`): здесь только имя
    невыполненного условия. Разойтись им не даёт тест, прогоняющий обе
    стороны по всем сочетаниям состояний донора. `manual` — есть ли у донора
    вписанный руками адрес (`manual_address`); `not_writing` — почему ему
    не пишем (`runs.exclusions.not_writing_reason`).

    Исход прошлого поиска здесь не пересказывается: карточка показывает его
    сама, значком и датой. Отказ отвечает на другой вопрос — почему нельзя
    сейчас и когда станет можно.
    """
    never = not_entitled(donor)
    if never is not None:
        return never
    if not_writing is not None:
        return f"Адрес не ищут: {not_writing}."
    if manual:
        return MANUAL_REFUSAL
    # Решает то же правило попыток, что и запрос (`attempts.waits`): на самой
    # границе срока экран не обещает поиск, который сервер отказал бы.
    unasked = attempts.general_queue()
    again = attempts.again_at(donor, ttl_days=ttl_days, unasked=unasked)
    if again is None or attempts.waits(donor, now=now, ttl_days=ttl_days, unasked=unasked):
        return None
    return _not_yet(donor, again)


#: Почему платная ступень в прошлый раз не спросила — для «повторится сам».
_PAID_MISSED = {
    ContactStatus.NO_QUOTA: "кончилась квота",
    ContactStatus.ERROR: "сервис не ответил",
}


def _not_yet(donor: DonorModel, again: datetime) -> str:
    """Когда поиск станет можно — словами, по исходу прошлого."""
    if donor.contact_status is ContactStatus.NO_ANSWER:
        return (
            f"Сайт не ответил ({donor.contact_reason or 'причина не записана'}) — поиск "
            f"повторится сам, не раньше {again:%d.%m.%Y %H:%M}."
        )
    if donor.contact_status is ContactStatus.PAID_OFF:
        # Свои слова: платную ступень не звали — «не спросила» было бы неправдой.
        return (
            "Бесплатные ступени адреса не дали, а платный поиск в тот раз был недоступен — "
            f"поиск повторится сам, не раньше {again:%d.%m.%Y %H:%M}."
        )
    missed = _PAID_MISSED.get(donor.contact_status) if donor.contact_status else None
    if missed is not None:
        return (
            f"Платная ступень в прошлый раз не спросила ({missed}) — поиск повторится сам, "
            f"не раньше {again:%d.%m.%Y %H:%M}."
        )
    return (
        f"Повторный поиск — не раньше {again:%d.%m.%Y}: до тех пор исход прошлого "
        "считается свежим, а повтор прошёл бы ту же лестницу вплоть до платной ступени."
    )


class ContactQueue(Protocol):
    """Очередь на поиск контакта.

    Лестница одна на оба этапа, а очередей две: доноры и рекламодатели.
    Протокол ровно поэтому — чтобы у поиска был один порядок работы,
    а не два, разъезжающихся на первой правке.
    """

    @property
    def stage(self) -> Stage | None:
        """Этап, на чей счёт пишется платная ступень. `None` — очередь
        общая на этапы (перепоиск названных доменов): строка расхода без этапа."""
        ...

    async def pending_hosts(self, *, limit: int = 100) -> list[str]:
        """Кому пора искать контакт."""
        ...

    async def save(self, results: Sequence[LadderResult]) -> int:
        """Сохранить исходы. Возвращает число доменов с адресом."""
        ...

    async def last_tries(self, hosts: Sequence[str]) -> set[str]:
        """Для каких из них проход — последний шанс сайту ответить
        (`attempts.on_last_try`): в нём платная ступень зовётся и при молчании."""
        ...


async def domain_ids(session: AsyncSession, hosts: Sequence[str]) -> dict[str, int]:
    """Номера доменов по хостам. Общее у обеих очередей."""
    rows = await session.execute(
        select(DomainModel.host, DomainModel.id).where(DomainModel.host.in_(list(hosts)))
    )
    return dict(rows.all())  # type: ignore[arg-type]


async def save_addresses(
    session: AsyncSession, results: Sequence[LadderResult], ids: dict[str, int]
) -> int:
    """Записать найденные адреса. Общее у обеих очередей: адрес
    принадлежит домену, а не роли, в которой он выступает."""
    payload = [
        {
            "domain_id": ids[r.host],
            "email": r.contact.email,
            "source": r.contact.source,
            **found_mark(r.contact),
        }
        for r in results
        if r.contact is not None and r.host in ids
    ]
    if not payload:
        return 0

    statement = insert(ContactModel).values(payload)
    # Тот же адрес на том же домене — не ошибка: его мог найти прошлый
    # прогон. Обновляем источник: он мог стать дешевле. Отметка проверки платного поиска
    # ложится, только если у адреса отметки нет: мёртвый адрес она не воскрешает.
    unmarked = ContactModel.verification_status.is_(None)
    kept = {
        name: case((unmarked, statement.excluded[name]), else_=getattr(ContactModel, name))
        for name in ("verification_status", "verified_at")
    }
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["domain_id", "email"],
            set_={"source": statement.excluded["source"], **kept},
        )
    )
    return len(payload)


async def save_form_urls(
    session: AsyncSession, results: Sequence[LadderResult], ids: dict[str, int]
) -> None:
    """Где форма на сайте — у домена: её открывает человек на «Формах». Общее у обеих
    очередей: форма, как и адрес, принадлежит сайту, а не роли.

    Пишется по каждому прочитанному сайту (`pages_read`) — и пустота тоже: формы, которую
    сайт убрал, на «Формах» быть не должно. Сайт, не прочитанный вовсе — не пустил,
    показал проверку, не ответил, — о форме не сказал ничего, и прежняя ссылка остаётся:
    его «адреса нет» её не стирает."""
    for result in results:
        domain_id = ids.get(result.host)
        if domain_id is None or result.pages_read == 0:
            continue
        await session.execute(
            update(DomainModel)
            .where(DomainModel.id == domain_id)
            .values(contact_form_url=result.form_url)
        )


class ContactRepository:
    """Доступ к контактам доноров.

    `donor_id` сужает очередь до одного донора — поиск с его карточки. Правило
    «кому искать» при этом то же (`_needs_contact`) с одним условием больше:
    узкая очередь — не второй отбор, а тот же, и второй экземпляр правила
    разошёлся бы с первым на первой правке.
    """

    #: Поиск адресов доноров — расход Этапа 1.
    stage: Stage | None = Stage.DONORS

    def __init__(self, session: AsyncSession, *, donor_id: int | None = None) -> None:
        self._session = session
        self._donor_id = donor_id

    def _waiting(self, now: datetime, ttl_days: int) -> ColumnElement[bool]:
        rule = _needs_contact(now, ttl_days)
        return rule if self._donor_id is None else and_(rule, DonorModel.id == self._donor_id)

    async def pending_hosts(
        self,
        *,
        limit: int = 100,
        ttl_days: int = cfg.CONTACT_TTL_DAYS,
        now: datetime | None = None,
    ) -> list[str]:
        """Подходящие доноры, которым пора искать контакт.

        Берём тех, по кому попытки не было вовсе, чья попытка устарела или
        кончилась нехваткой квоты. Домены с найденным адресом и свежим
        отказом не трогаем — за них уже заплачено.
        """
        moment = now or datetime.now(UTC)
        rows = await self._session.execute(
            select(DomainModel.host)
            .join(DonorModel, DonorModel.domain_id == DomainModel.id)
            .where(self._waiting(moment, ttl_days))
            .order_by(DonorModel.dr.desc().nullslast())
            .limit(limit)
        )
        return list(rows.scalars().all())

    async def pending_count(
        self, *, ttl_days: int = cfg.CONTACT_TTL_DAYS, now: datetime | None = None
    ) -> int:
        """Сколько доноров ждёт контакта. Тот же отбор, что и у `pending_hosts`:
        два разных правила «кому нужен контакт» разошлись бы на первой правке,
        и экран показывал бы одно число, а поиск брал другое."""
        moment = now or datetime.now(UTC)
        return int(
            await self._session.scalar(
                select(func.count(DomainModel.host))
                .join(DonorModel, DonorModel.domain_id == DomainModel.id)
                .where(self._waiting(moment, ttl_days))
            )
            or 0
        )

    async def last_tries(self, hosts: Sequence[str]) -> set[str]:
        """Доноры, для которых проход — последний шанс сайту ответить."""
        return await attempts.last_tries(self._session, DonorModel, hosts)

    async def save(self, results: Sequence[LadderResult], *, now: datetime | None = None) -> int:
        """Сохранить пачку исходов. Возвращает число доноров с адресом.

        Пачка — чекпоинт: сохранённые домены выпадают из повторного прогона,
        и падение на следующей пачке не стоит уже оплаченной работы.
        """
        if not results:
            return 0

        moment = now or datetime.now(UTC)
        ids = await domain_ids(self._session, [r.host for r in results])

        # Исход и отметка времени по каждому донору — их пара и есть
        # идемпотентность; счёт проходов без ответа — правило попыток.
        # Донора, которому человек вписал адрес, пока шёл проход, исход
        # прохода не перезаписывает: «адреса нет» рядом с вписанным адресом —
        # неправда, и фильтр «с адресом» его бы потерял.
        await attempts.record(
            self._session,
            DonorModel,
            [attempts.Outcome(r.host, r.status, r.reason) for r in results],
            ids,
            moment=moment,
            keep=manual_address(),
        )
        await save_form_urls(self._session, results, ids)
        return await save_addresses(self._session, results, ids)


async def search_refusal(
    session: AsyncSession, donor: DonorModel, *, now: datetime | None = None
) -> str | None:
    """Почему этому донору нельзя поставить поиск адреса; `None` — можно.

    Решает тот же запрос, что набирает общую очередь, суженный до донора:
    «можно» ровно тогда, когда общий поиск взял бы его сам. `refusal_of`
    только называет причину отказа — решение за ним не остаётся.
    """
    moment = now or datetime.now(UTC)
    if await ContactRepository(session, donor_id=donor.id).pending_count(now=moment):
        return None
    manual = await session.scalar(
        select(ContactModel.id)
        .where(ContactModel.domain_id == donor.domain_id)
        .where(ContactModel.source == ContactSource.MANUAL)
        .limit(1)
    )
    off = await not_writing_reason(session, donor.domain_id)
    reason = refusal_of(donor, now=moment, manual=manual is not None, not_writing=off)
    if reason is None:
        logger.warning(
            "контакты: донор №%s не ждёт поиска, а объяснение правила этого не видит — "
            "`refusal_of` разошёлся с `_needs_contact`",
            donor.id,
        )
        return UNEXPLAINED
    return reason
