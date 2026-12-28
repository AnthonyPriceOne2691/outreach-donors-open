"""Этап продаж в общей почте: отказ там, где почта его не ведёт, и мост к модулю продаж.

Этап продаж заведён раньше, чем почта научилась его вести: почти каждая ветка
почты была устроена как «рекламодатели, иначе доноры», и новый этап в ней
молча становился донором — очередь из принятых доноров, вопрос о цене, цена из
ответа лида в карточке донора. Поэтому ветка, где этап решает путь, разбирает
его целиком — `match` с `assert_never` — и продажам либо отказывает этим
исключением, либо ведёт их своим путём. Текст отказа один на всю почту: человек
читает его на экране, в консоли и в итоге задачи.

**Где почта продажи не ведёт** — сборка очереди доноров, шаблоны файлами, отбор:
отказ (`SalesNotConnectedError`). Где этапу нужен только допуск — сборка, — стоит
шлюз `mail_stage`: дальше идёт `MailStage`.

**Где ведёт** — отправка письма из очереди, проход добивок (срез 4.6b) и ответ лиду
в переписке: письмо продаж собирает модуль продаж из лидов и цепочки в базе, ответ
пишет человек или агент, а уходят они общей отправкой — теми же стоп-листами,
ящиками этапа и предохранителем. Почта (`letters/`) модуль продаж не импортирует
(контракт `mail-does-not-know-sales` в `.importlinter`): о письме продаж она
спрашивает этот мост (`SalesMail`). Ответ в переписке — до заведения письма
(`answer_text`): отказ модуля (не подключены — чего не хватает, у переписки нет
лида, лиду писать нельзя) не оставляет ответа в очереди, а текст ответа модуль
отдаёт с подписью и физическим адресом из настроек отправителя.

**Модуль продаж подключает себя сам** (`register_sales` — при загрузке пакета
продаж): мост знает только, подключён ли он. Не подключён — отказ 1.1b словами, а
проход добивок сроки продаж не берёт (срок цел). Регистрация хранит загрузчик, а не
модуль: модуль продаж стоит на почте и при загрузке тянет её саму — загрузка при
регистрации замкнула бы круг, поэтому загрузчик зовётся при первом письме продаж.

Отправка спрашивает мост до выбора учётки этапа (`transport.of_stage`): пока
продажи не подключены — нет своей учётки, отправителя, цепочки, — письмо продаж
учётку не трогает, и отказ называет, чего не хватает.

**От модуля почта получает только отказ словами** (`MailRefusalError`): проход добивок,
пачка и кнопка — общие, и поломка модуля продаж не должна их ронять. Любую другую
ошибку модуля мост переводит в «не подключены» с причиной и пишет в журнал: срок
добивки возвращается, пачка встаёт словами, кнопка получает 409; «подключены ли» с
ошибкой — «нет», и проход идёт без продаж. Модуль отвечает в своей точке сохранения:
упавший запрос модуля не ломает транзакцию почты, а сбой своих несохранённых изменений
почты — её ошибка, а не модуля, как и точка, которая не встала: транзакция почты прервана
своим запросом или база недоступна.

**Пачка продаж** (`check_batch`) спрашивает модуль ещё и о том, можно ли пачкой: пока включена
автоотправка, первые письма продаж уходят проходом по одному с ящика, и пачка — отказ словами.

**Политика этапа** (`mail_policy`, Ф4) — что почта делает с письмами этапа сверх
общих правил: окно получателя (4.3). У доноров и рекламодателей — нынешнее
поведение (`CURRENT`), у продаж — ответ модуля продаж тем же мостом
(`SalesMail.policy`), а не вторым реестром; поломка модуля и здесь — «не подключены».

**Переписки адресата** (`sales_threads_to`) — стоп-листу: письма продаж уходят адресу лида без
строки `contacts`, и снять назначенное адресу (`letters/stoplist.stop_pending`) без вопроса модулю
их не найти.

**Адрес лида** (`sales_addresses`) — спискам «Диалогов» и писем, по той же причине.

**Вопросы прогноза рассылки** — в соседнем модуле (`stage_forecast.py`: этот у предела длины), тем
же мостом: спросить не вышло — `None` (`quietly`), и прогноз говорит «не знаю», а не «ноль».
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, assert_never, cast

from backend.features.core.box_rules import SoftSignals
from backend.features.core.domain import Stage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.features.core.models.outreach import MessageModel
    from backend.features.core.window import Pace, SendWindow

logger = logging.getLogger(__name__)

#: Почему почта не делает того, о чём просят, для этапа продаж.
SALES_NOT_CONNECTED = "продажи к почте ещё не подключены"

#: Почему этот путь почты продажи не ведёт, даже подключённые: их письма — свои.
SALES_ELSEWHERE = (
    "письма продаж собирает модуль продаж из лидов и цепочки в базе, "
    "а не этот путь почты доноров и рекламодателей"
)

#: Этапы, которые ведёт сборка очереди почты. Шире — только вместе с ветками,
#: которые разбирают этот тип.
MailStage = Literal[Stage.DONORS, Stage.ADVERTISERS]


class MailRefusalError(RuntimeError):
    """Отказ почты словами: письмо не ушло, сообщение называет причину. Такие отказы почта
    разбирает сама — стоп-лист, «не готово», «некому писать», «не подключены»
    (`letters.sending.SendError` и `SalesNotConnectedError` — его наследники)."""


class SalesNotConnectedError(MailRefusalError):
    """Почта не ведёт продажи этим путём или продажи не подключены: `what` — что не
    сделано, `why` — чего не хватает (у отправки и прохода добивок — всё сразу)."""

    #: Повтор задачи это не исправит (`runs/failures.py`).
    permanent = True

    def __init__(
        self, what: str, why: str | None = None, *, words: str = SALES_NOT_CONNECTED
    ) -> None:
        super().__init__(f"{what}: {words}" + (f" — {why}" if why else ""))


def mail_stage(stage: Stage, what: str) -> MailStage:
    """Этап, если почта его ведёт; продажам — отказ (`what` — что не сделано)."""
    match stage:
        case Stage.DONORS | Stage.ADVERTISERS:
            return stage
        case Stage.SALES:
            raise SalesNotConnectedError(what)
        case _:
            assert_never(stage)


#: Отказ пачке, когда модуль продаж не ответил, чего не хватает: текст его исключения — с SQL и
#: путями кода — уходит в журнал, оператору — слова.
MISSING_BROKEN = (
    "модуль продаж не ответил, чего не хватает, — поломка модуля, подробности в журнале сервера"
)


async def check_connected(session: AsyncSession, stage: Stage, what: str) -> None:
    """Мост подключения этапа (спрашивает отправка очереди пачкой): почта ведёт
    этап сейчас — или отказ словами. У продаж — ответ модуля продаж
    (`SalesLacking.missing`, читает базу): модуль не подключён к мосту — прежний отказ; чего-то
    не хватает — отказ называет, чего, как отказ одному письму (ревью стыков R1, A4).
    Не `mail_stage`: тот отказывает продажам там, где их не будет и подключённых (очередь
    из доноров, шаблоны)."""
    match stage:
        case Stage.DONORS | Stage.ADVERTISERS:
            return
        case Stage.SALES:
            if not _answers_missing():
                if not await sales_connected(session):
                    raise SalesNotConnectedError(what)
                return
            lacking = await _asked(
                session,
                what,
                lambda mail: cast("SalesLacking", mail).missing(session),
                SalesNotConnectedError,
                told=MISSING_BROKEN,
            )
            if lacking:
                raise SalesNotConnectedError(what, "; ".join(lacking))
        case _:
            assert_never(stage)


def _answers_missing() -> bool:
    """Отвечает ли модуль продаж, чего не хватает (`SalesLacking`). Модуль до PR продаж с
    этим ответом спрашивается по-старому (`sales_connected`), и отказ ему — прежний, без перечня.
    Модуль не грузится — тоже по-старому, со строкой журнала: `sales_connected` спросит его
    снова и скажет «нет»."""
    load = _SALES.load
    if load is None:
        return False
    try:
        return callable(getattr(load(), "missing", None))
    except Exception as exc:  # noqa: BLE001 — модуль не грузится: вопрос по-старому, см. выше
        logger.warning("мост продаж: модуль продаж не грузится — %s", exc, extra={"why": str(exc)})
        return False


async def check_batch(session: AsyncSession, stage: Stage, what: str) -> None:
    """Мост пачки (спрашивает отправка очереди пачкой): этап подключён (`check_connected`), и
    пачкой его сейчас можно. Доноры и рекламодатели — как было; продажи — ответ модуля
    (`SalesMail.batch`): пока включена автоотправка, пачки нет — отказ словами (решение
    владельца 13.10), и прямой вызов маршрута его не обходит."""
    await check_connected(session, stage, what)
    match stage:
        case Stage.DONORS | Stage.ADVERTISERS:
            return
        case Stage.SALES:
            await _asked(session, what, lambda mail: mail.batch(what))
        case _:
            assert_never(stage)


def donor_path(stage: Literal[Stage.DONORS]) -> None:
    """Пометка в ветке по этапу: остальные этапы разобраны выше, дальше — путь доноров.

    На исполнении ничего не делает — проверяет mypy. Этап, добавленный в `Stage`
    без своей ветки выше вызова, сюда не пройдёт по типу, и путь доноров не станет
    его путём молча.
    """


@dataclass(frozen=True, slots=True)
class Recipient:
    """Кому письмо и от чьего имени — ответ этапа отправке (`sending._target`)."""

    stage: Stage
    #: Адрес получателя: у доноров и рекламодателей — строка `contacts`, у продаж — адрес
    #: лида (его называет модуль продаж). Пусто — писать некому.
    email: str | None
    #: Имя в From. Пусто — общее (`compose.values_for`); у продаж — из «Отправителя».
    sender_name: str | None = None
    #: Пояса получателя по порядку: лида, его страны, гипотезы — окно считает первый
    #: известный (`window.zone_of`). У доноров и рекламодателей пусто: окна у них нет.
    zones: tuple[str | None, ...] = ()

    def from_name(self, shared: str) -> str:
        """Имя в From: своё у этапа (продажи) или общее `shared`."""
        return self.sender_name or shared


@dataclass(frozen=True, slots=True)
class MailPolicy:
    """Что почта делает с письмами этапа сверх общих правил (Ф4); пустая — как было."""

    #: Окно получателя (`window.py`): письмо уходит в его рабочие часы. Пусто — в любой час.
    window: SendWindow | None = None
    #: Как этап судит ящик (`outreach/health.py`). Пусто — не судит.
    soft: SoftSignals | None = None
    #: Сторож почты этапа (`ops/mail_watch.py`): ящик молчит, отправить некому, все на паузе.
    watch: bool = False
    #: Темп автоотправки первых писем (`window.Pace`). Пусто — автоматической отправки нет.
    pace: Pace | None = None
    #: Добивки ящика за сутки. None наследует общий предел, ноль удерживает все добивки.
    followup_per_sender_per_day: int | None = None
    #: Минут между добивками. None наследует общую паузу, ноль отключает её.
    followup_gap_min: int | None = None

    def __post_init__(self) -> None:
        cap, gap = self.followup_per_sender_per_day, self.followup_gap_min
        if cap is not None and (type(cap) is not int or cap < 0):
            raise ValueError("Лимит добивок должен быть целым числом не меньше нуля")
        if gap is not None and (type(gap) is not int or not 0 <= gap <= 240):
            raise ValueError("Пауза добивок должна быть целым числом от 0 до 240 минут")


#: Политика доноров и рекламодателей: окна и темпа нет, ящик судят те же пороги, что у продаж
#: (02.11.2026, `outreach/health.py`).
CURRENT = MailPolicy(soft=SoftSignals())


@dataclass(frozen=True, slots=True)
class SalesFollowup:
    """Текст добивки продаж — шаг цепочки из базы с подписью и адресом из настроек."""

    body: str


class SalesMail(Protocol):
    """Что почта спрашивает у модуля продаж о письме продаж (модуль `sales/mail.py`).
    Отказ — только словами почты; прочие ошибки мост переводит в «не подключены»."""

    async def recipient(self, session: AsyncSession, message: MessageModel, what: str) -> Recipient:
        """Кому письмо и от чьего имени — или отказ словами (`MailRefusalError`), до выбора
        учётки этапа."""

    async def check(self, session: AsyncSession, message: MessageModel) -> None:
        """Перед отправкой: лиду ещё можно писать, письмо цело — или отказ словами
        (`MailRefusalError`: стоп-лист кончает цепочку, «не готово» — письмо ждёт)."""

    async def connected(self, session: AsyncSession) -> bool:
        """Подключены ли продажи: проход добивок берёт их сроки только тогда."""

    async def batch(self, what: str) -> None:
        """Пачкой можно — или отказ словами (`MailRefusalError`): пока включена автоотправка,
        первые письма продаж уходят проходом по одному с ящика, а не пачкой."""

    async def answer(self, session: AsyncSession, thread_id: int, body: str, what: str) -> str:
        """Ответ лиду в переписке `thread_id` до заведения письма: текст, каким его увидит
        лид, — или отказ словами (`MailRefusalError`): не подключены (чего не хватает), у
        переписки нет лида, лиду писать нельзя."""

    async def followup(
        self, session: AsyncSession, thread_id: int | None, step: int
    ) -> SalesFollowup:
        """Текст добивки шага `step` (шаг письма, с нуля) в переписке `thread_id` — или «пока
        нельзя» (`SalesNotConnectedError`): письма ещё нет, и срок только возвращается."""

    async def policy(self, session: AsyncSession) -> MailPolicy:
        """Политика почты для писем продаж (`mail_policy`): окно получателя."""

    async def threads_to(self, session: AsyncSession, email: str) -> Sequence[int]:
        """Переписки продаж, чьи письма уходят на этот адрес: лид с ним (`sales_threads_to`)."""

    async def addresses(self, session: AsyncSession, thread_ids: Sequence[int]) -> dict[int, str]:
        """Адрес лида каждой переписки из `thread_ids` (`sales_addresses`); без лида — нет."""


class SalesLacking(Protocol):
    """Ответ модуля продаж «чего не хватает» (ревью стыков R1, A4): отказ пачке называет причину
    (`check_connected`), как отказ одному письму. Отдельно от `SalesMail`, пока модуль продаж так
    не отвечает (их PR): мост спрашивает его, только если ответ есть (`_answers_missing`); потом
    войдёт в `SalesMail`."""

    async def missing(self, session: AsyncSession) -> Sequence[str]:
        """Чего не хватает продажам, словами; пусто — подключены."""


@dataclass(slots=True)
class _Registry:
    """Загрузчик модуля продаж. `None` — продажи к почте не подключены."""

    load: Callable[[], SalesMail] | None = None


_SALES = _Registry()


def register_sales(load: Callable[[], SalesMail]) -> None:
    """Подключить модуль продаж к почте: `load` отдаёт его ответы о письме продаж."""
    _SALES.load = load


def sales_registered() -> bool:
    """Подключён ли модуль продаж к мосту — а не «продажи подключены» (`sales_connected`)."""
    return _SALES.load is not None


async def _asked[T](
    session: AsyncSession,
    what: str,
    ask: Callable[[SalesMail], Awaitable[T]],
    passes: type[MailRefusalError] = MailRefusalError,
    *,
    told: str | None = None,
) -> T:
    """Ответ модуля продаж — или отказ: модуль не подключён — 1.1b словами; отказ модуля
    словами (`passes`) — как есть; любая другая ошибка модуля — «не подключены» с причиной
    и записью в журнал. Модуль отвечает в своей точке сохранения (`begin_nested`).

    Сбой самой почты всплывает как есть, а не как ошибка модуля продаж, и модуль тогда не
    спрошен. Точка сохранения сначала сбрасывает в базу несохранённое вызывающего — поэтому мост
    сбрасывает его сам до вопроса. И саму точку мост ставит до вопроса (`session.connection()`):
    SQLAlchemy ставит её лениво, первым запросом внутри, — и точка, которая не встала (транзакция
    почты прервана своим запросом, база недоступна), выдавалась за ошибку модуля (ревью стыков
    R7, 7.6). Дальше всё — ответ модуля, и выход из точки тоже: модуль проглотил упавший запрос —
    точка не снимается, это его поломка. `told` — слова отказа вместо текста исключения, где отказ
    видит оператор (кнопка пачки): SQL и трасса — в журнал (`exc_info`), не на экран."""
    load = _SALES.load
    if load is None:
        raise SalesNotConnectedError(what)
    await session.flush()
    placed = False  # точка встала — дальше любой сбой уже модуля
    try:
        async with session.begin_nested():
            await session.connection()  # SAVEPOINT — сейчас, а не первым запросом модуля
            placed = True
            return await ask(load())
    except passes:
        raise
    except Exception as exc:
        if not placed:
            raise
        why = str(exc) or type(exc).__name__
        logger.warning(
            "мост продаж: %s — ошибка модуля продаж: %s",
            what,
            exc,
            exc_info=True,
            extra={"why": why},
        )
        raise SalesNotConnectedError(what, told or why) from exc


async def recipient(
    session: AsyncSession, message: MessageModel, stage: Stage, email: str | None, what: str
) -> Recipient:
    """Кому письмо этапа. Продажам — ответ модуля продаж (адрес лида и имя отправителя),
    если он подключён; нет — отказ словами (до выбора учётки этапа)."""
    match stage:
        case Stage.DONORS | Stage.ADVERTISERS:
            return Recipient(stage, email)
        case Stage.SALES:
            return await _asked(session, what, lambda mail: mail.recipient(session, message, what))
        case _:
            assert_never(stage)


async def answer_text(
    session: AsyncSession, stage: Stage, thread_id: int, body: str, what: str
) -> str:
    """Текст ответа собеседнику в переписке этапа — до заведения письма ответа. Доноры и
    рекламодатели — как написан. Продажи — ответ модуля продаж (`SalesMail.answer`): текст с
    подписью и адресом из настроек — или отказ словами (не подключены — чего не хватает, у
    переписки нет лида, лиду писать нельзя), и ответ в очереди не остаётся."""
    match stage:
        case Stage.DONORS | Stage.ADVERTISERS:
            return body
        case Stage.SALES:
            return await _asked(
                session, what, lambda mail: mail.answer(session, thread_id, body, what)
            )
        case _:
            assert_never(stage)


async def check_sales(session: AsyncSession, message: MessageModel) -> None:
    """Ветка продаж в проверке перед отправкой: лиду ещё можно писать, письмо цело."""
    await _asked(session, f"Письмо №{message.id}", lambda mail: mail.check(session, message))


async def sales_connected(session: AsyncSession) -> bool:
    """Подключены ли продажи: проход добивок берёт их сроки только тогда. Не бросает на
    ошибках модуля: ошибка модуля — «нет» с причиной в журнале (`_asked`), проход идёт без
    продаж, доноры уходят, пачка продаж встаёт словами. Ошибка собственных несохранённых
    изменений вызывающего и его прерванной транзакции всплывает как своя."""
    ask = "Подключены ли продажи"
    return bool(
        await quietly(session, ask, lambda mail: mail.connected(session), "проход без продаж")
    )


async def sales_threads_to(session: AsyncSession, email: str) -> list[int]:
    """Переписки продаж, чьи письма уходят на этот адрес, — стоп-листу, снять назначенное ему.

    Модуль не подключён — писем продаж нет, снимать нечего. Поломка модуля — пусто и строка в
    журнал, как у «подключены ли»: стоп-лист почты из-за модуля продаж не встаёт, а письмо продаж
    адресу, закрытому для продаж, откажет проверка перед отправкой (`SalesMail.check`)."""
    found = await _lead_threads(
        session, email, "Переписки продаж адресата стоп-листа", "письма продаж адресата не сняты"
    )
    return found or []


async def sales_lead_threads(session: AsyncSession, email: str) -> list[int] | None:
    """Переписки продаж, чей лид — этот адрес, — сверке событий доставки (`letters/events`).

    `None` — спросить не вышло: модуль не подключён или упал. Это «получателя не узнать»,
    а не «переписок у адреса нет»: пустой ответ значит «событие о чужом письме», и поломка
    модуля глотала бы отказы и жалобы на наши же письма продаж (кросс-ревью продаж #292,
    10.10.2026). Не узнать — событие идёт по номеру письма, как до сверки."""
    return await _lead_threads(
        session,
        email,
        "Переписки продаж адресата события доставки",
        "адресата события не сверить — событие пойдёт по номеру письма",
    )


async def _lead_threads(
    session: AsyncSession, email: str, what: str, unasked: str
) -> list[int] | None:
    """Ответ модуля продаж «переписки адресата» — или `None`, если спросить не вышло (`quietly`)."""
    found = await quietly(session, what, lambda mail: mail.threads_to(session, email), unasked)
    return None if found is None else list(found)


async def quietly[T](
    session: AsyncSession, what: str, ask: Callable[[SalesMail], Awaitable[T]], unasked: str
) -> T | None:
    """Ответ модуля продаж — или `None`, если спросить не вышло: модуль не подключён или упал;
    `unasked` — что это значит для вызывающего, строкой журнала. Для вопросов, где «не знаю» —
    ответ, а не отказ: подключены ли, переписки и адреса лидов, прогноз (`stage_forecast.py`)."""
    if _SALES.load is None:
        return None
    try:
        return await _asked(session, what, ask, SalesNotConnectedError)
    except SalesNotConnectedError as exc:
        logger.info("мост продаж: %s — %s", unasked, exc, extra={"why": str(exc)})
        return None


async def sales_addresses(session: AsyncSession, thread_ids: Collection[int]) -> dict[int, str]:
    """Адрес лида каждой переписки продаж из `thread_ids` — спискам «Диалогов» и писем, одним
    вопросом на список. Модуль не подключён — пусто; упал — пусто и строка в журнал, как у
    «переписок адресата»: список из-за модуля продаж не встаёт, у строки — «адрес не определён»."""
    if not thread_ids:
        return {}
    asked = sorted(set(thread_ids))  # без повторов и по порядку: модуль читает их пачками
    what = "Адреса лидов переписок продаж"
    found = await quietly(session, what, lambda mail: mail.addresses(session, asked), what)
    return {} if found is None else dict(found)


async def sales_followup(session: AsyncSession, thread_id: int | None, step: int) -> SalesFollowup:
    """Текст добивки продаж шага `step` (шаг письма, с нуля) в переписке `thread_id`.
    Письма ещё нет: любой отказ, кроме «не подключены», здесь — тоже «не подключены»,
    и проход добивок возвращает срок (стоп-лист решает отправка, когда письмо уже есть)."""
    what = f"Добивка шага {step} в переписке №{thread_id}"
    return await _asked(
        session,
        what,
        lambda mail: mail.followup(session, thread_id, step),
        SalesNotConnectedError,
    )


async def mail_policy(session: AsyncSession, stage: Stage, what: str) -> MailPolicy:
    """Политика этапа. Продажи — ответ модуля продаж тем же мостом (`_asked`): не подключён —
    писем продаж нет, и политика нынешняя (отправка откажет им раньше, `recipient`). Политика —
    об этапе, а не о письме: как «подключены ли», пропускает только «не подключены»."""
    match stage:
        case Stage.DONORS | Stage.ADVERTISERS:
            return CURRENT
        case Stage.SALES:
            if _SALES.load is None:
                return CURRENT
            passes = SalesNotConnectedError  # стоп-лист из политики — тоже «не подключены»
            return await _asked(session, what, lambda mail: mail.policy(session), passes)
        case _:
            assert_never(stage)
