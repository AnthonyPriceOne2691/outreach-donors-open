"""Когда письмо лиду рекламодателя снимается: с сайта ответили снова, в диалоге решили, переписку
ведут (02.12.2026).

Письмо лиду пишет система, пока после ответа, по которому лид припаркован (`replies/lead_park.py`),
ничего не случилось. Строка снимается, если:

- **с того же сайта ответили снова** — человек или отпиской, позже припаркованного ответа: в любой
  переписке рекламодателя того же домена (и в этой) или без привязки, с адреса на домене
  рекламодателя или его поддомене (`redirect_letter.on_site`). Ответ идёт обычным путём — ждёт
  человека или вида ответа. Автоответ письмо не снимает: «я в отпуске» — не ответ на наше письмо.
  «Тот же сайт» — только переписки рекламодателей: переписка донора на том же домене — другой
  разговор;
- **в диалоге решили** — лид взяли в работу или отправили в отказ, человек или модель
  (`lead_decision.decided`: наша парковка решением не считается);
- **переписку ведут** — в ней уже ответили (`chain.ANSWER_STEP`: человек или автопилот агента) или в
  ней переадресация: письмо на адрес из ответа заведено или ждёт решения (`chain.REDIRECT_STEP`,
  `lead_redirects`).

Правило одно — у строки (`held`, словами) и у прохода по всем строкам разом (`moved`: один запрос, а
не запрос на каждую ждущую строку). Адрес без привязки запрос прохода сверяет грубо — по концу
имени, — а снимает строку только `held`: он сверяет адрес с сайтом точно.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    ColumnExpressionArgument,
    Select,
    and_,
    exists,
    func,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.donors.host import normalize_host
from backend.features.letters.chain import ANSWER_STEP, REDIRECT_STEP
from backend.features.letters.redirect_letter import Talk, on_site
from backend.features.replies.lead_decision import decided, done
from backend.features.replies.lead_redirect import ANSWERED
from backend.features.replies.lead_redirect import State as Redirect

#: Какие ответы снимают письмо: человека и отписка. Автоответ и отказ доставки — нет.
ANSWERS = (ReplyKind.HUMAN, ReplyKind.UNSUBSCRIBE)

#: Почему письмо снято — словами для строки и экрана.
REPLIED = "с того же сайта ответили {at:%d.%m.%Y} — ответ идёт обычным путём"
DECIDED = "лид уже {done} {who} {at:%d.%m.%Y}"
REDIRECTED = "в переписке переадресация: письмо на адрес из ответа ведёт лида дальше"

#: Сколько ответов без привязки с похожих адресов `held` сверяет с сайтом: похожих по концу имени,
#: но с чужого сайта (`notbrand.example` у `brand.example`), — немного.
LOOSE = 50

#: Время и номер ответа — значением у строки или колонкой у запроса прохода.
type Moment = ColumnExpressionArgument[datetime] | datetime
type Number = ColumnExpressionArgument[int] | int


def _later(at: Moment, number: Number) -> ColumnElement[bool]:
    """Ответ позже ответа (`at`, `number`): по времени, а в ту же секунду — по номеру."""
    return or_(
        ReplyModel.created_at > at, and_(ReplyModel.created_at == at, ReplyModel.id > number)
    )


def _bound(domain_id: Number, at: Moment, number: Number) -> Select[tuple[ReplyModel]]:
    """Ответы людей и отписки позже (`at`, `number`) в переписках рекламодателя домена
    `domain_id`."""
    return (
        select(ReplyModel)
        .join(ThreadModel, ThreadModel.id == ReplyModel.thread_id)
        .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
        .where(
            CampaignModel.stage == Stage.ADVERTISERS,
            ThreadModel.domain_id == domain_id,
            ReplyModel.kind.in_(ANSWERS),
            _later(at, number),
        )
    )


def _unbound(
    site: ColumnExpressionArgument[str] | str, at: Moment, number: Number
) -> Select[tuple[ReplyModel]]:
    """Ответы людей и отписки без привязки позже (`at`, `number`) с адреса, чьё имя кончается на
    `site`. Грубо: `notbrand.example` тоже кончается на `brand.example` — точно сверяет `on_site`."""
    return select(ReplyModel).where(
        ReplyModel.thread_id.is_(None),
        ReplyModel.kind.in_(ANSWERS),
        func.lower(ReplyModel.from_email).like(func.concat("%", site)),
        _later(at, number),
    )


def _decisions(thread_id: Number) -> Select[tuple[ReplyModel]]:
    """Ответы диалога, по которым решили: лид взят в работу или в отказе — человеком или моделью."""
    return select(ReplyModel).where(
        ReplyModel.thread_id == thread_id, ReplyModel.kind == ReplyKind.HUMAN, decided()
    )


def _led(thread_id: Number) -> tuple[tuple[ColumnElement[bool], str], ...]:
    """Переписку ведут — условие и слова: в ней ответили, в ней переадресация."""
    answered = exists().where(MessageModel.thread_id == thread_id, MessageModel.step == ANSWER_STEP)
    redirect = or_(
        exists().where(MessageModel.thread_id == thread_id, MessageModel.step == REDIRECT_STEP),
        exists().where(
            LeadRedirectModel.thread_id == thread_id,
            LeadRedirectModel.state.in_((Redirect.PENDING, Redirect.LETTER)),
        ),
    )
    return ((answered, ANSWERED), (redirect, REDIRECTED))


async def _replied(session: AsyncSession, talk: Talk) -> ReplyModel | None:
    """Первый ответ с того же сайта после ответа `talk`: в переписке рекламодателя домена или без
    привязки, с адреса на сайте. `None` — с сайта больше не отвечали."""
    after = (talk.reply.created_at, talk.reply.id)
    order = (ReplyModel.created_at, ReplyModel.id)
    bound = await session.scalar(_bound(talk.thread.domain_id, *after).order_by(*order).limit(1))
    if bound is not None:
        return bound
    # Имя сайта — в ASCII (`xn--…` у IDN): адрес, чей домен записан письменностью, по концу имени не
    # найдётся, и такой ответ без привязки строку не снимает. Пробел известный: сам ответ человек
    # видит во вкладке «Не привязаны».
    site = normalize_host(talk.host) or talk.host.strip().lower()
    loose = await session.scalars(_unbound(site, *after).order_by(*order).limit(LOOSE))
    return next((one for one in loose if on_site(one.from_email or "", talk.host)), None)


async def held(session: AsyncSession, talk: Talk) -> str | None:
    """Почему письмо лиду по ответу `talk` больше не пишется — словами; `None` — пишется."""
    replied = await _replied(session, talk)
    if replied is not None:
        return REPLIED.format(at=replied.created_at)
    taken = await session.scalar(
        _decisions(talk.thread.id).order_by(ReplyModel.reviewed_at).limit(1)
    )
    if taken is not None and taken.reviewed_at is not None:
        who = taken.reviewed_by or "человек"
        return DECIDED.format(done=done(taken.decision), who=who, at=taken.reviewed_at)
    for led, words in _led(talk.thread.id):
        if await session.scalar(select(led)):
            return words
    return None


def moved() -> Select[tuple[int]]:
    """Строки `lead_letters`, у которых что-то из шапки случилось, — одним запросом на все строки.
    Отбор строк (какие ведут лида, чей рубильник включён) добавляет проход; снимает строку он только
    по `held`."""
    parked, ours = aliased(ReplyModel), aliased(ThreadModel)
    happened = or_(
        _bound(ours.domain_id, parked.created_at, parked.id).exists(),
        _unbound(DomainModel.host, parked.created_at, parked.id).exists(),
        _decisions(LeadLetterModel.thread_id).exists(),
        *(led for led, _ in _led(LeadLetterModel.thread_id)),
    )
    return (
        select(LeadLetterModel.id)
        .join(parked, parked.id == LeadLetterModel.reply_id)
        .join(ours, ours.id == LeadLetterModel.thread_id)
        .join(DomainModel, DomainModel.id == ours.domain_id)
        .where(happened)
    )
