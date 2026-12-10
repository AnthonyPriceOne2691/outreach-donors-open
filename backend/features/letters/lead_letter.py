"""Письмо лиду рекламодателя без человека: уточнение предложения, напоминание по таймеру или
переспрос пустого ответа.

Строка `lead_letters` говорит, какое письмо и к какому сроку (`replies/lead_park.py`); здесь — само
письмо, а отправляет его проход (`lead_letter_send.py`):

    срок строки наступил → письмо в очередь переписки: ответом на ответ лида, с её ящика →
    проход отправляет его в рабочие часы получателя и в лимитах ящика

**Текст — неизменяемый, без модели** (`lead_letter_texts.py`), подпись — как у добивок
(`compose.values_for`): имя и почтовый адрес отправителя. Незаданная подпись — отказ до заведения
письма (`check_ready`): отправка отказала бы так же, но письмо стояло бы в очереди с громкой меткой.

**Ответом в ту же ветку — как наш ответ в переписке** (`answers.py`): тема — «Re:» ответа лида (нет
её — первого письма переписки, нет и его — запасная тема шаблона), адрес — тот, с которого ответили
(`answering_contact`), ящик — тот, что начал переписку (`thread_sender`: нет его — письма нет),
ветка — `Message-ID` ответа (его отдаёт отправке проход). Письмо — к ответу, по которому лид
припаркован (`answers_reply_id`): в переписке оно «наш ответ» на него.

**Шаг и ключ — свои** (`chain.CLARIFY_STEP`, `REMINDER_STEP`, `EMPTY_ASK_STEP`, `letter_key`):
одно письмо вида на переписку и на повторе прохода — письмо с тем же ключом проход берёт, а второго
не заводит. Ждёт письмо в очереди переписки: общая очередь и пачка берут только первые письма
(`LetterRepository.queued`).
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import compose, guards, lead_letter_texts, thread_first
from backend.features.letters.answers import answering_contact, subject_for, thread_sender
from backend.features.letters.chain import CLARIFY_STEP, EMPTY_ASK_STEP, REMINDER_STEP, kind_of
from backend.features.letters.redirect_letter import Talk
from backend.features.letters.sending import check_ready
from backend.features.letters.template import Template
from backend.features.replies.lead_park import Kind

#: Шаг письма вида (`chain.py`): по нему письмо узнаёт лента переписки и путь отправки.
STEPS: dict[Kind, int] = {
    Kind.CLARIFY: CLARIFY_STEP,
    Kind.TIMER: REMINDER_STEP,
    Kind.EMPTY: EMPTY_ASK_STEP,
}

#: Слово письма вида в его ключе — как письмо называет и текст: уточнение, напоминание, переспрос.
_KEY_WORDS: dict[Kind, str] = {
    Kind.CLARIFY: "clarify",
    Kind.TIMER: "reminder",
    Kind.EMPTY: "empty-ask",
}

#: Текст письма вида — файлом шаблона.
_TEXTS: dict[Kind, Callable[[], Template]] = {
    Kind.CLARIFY: lead_letter_texts.clarify,
    Kind.TIMER: lead_letter_texts.reminder,
    Kind.EMPTY: lead_letter_texts.empty_ask,
}

#: Длина темы письма (`messages.subject`): «Re:» к длинной теме ответа в неё не уместился бы.
_SUBJECT_CHARS = 512


def approved(kind: Kind) -> bool:
    """Утверждён ли текст письма вида (`lead_letter_texts.APPROVED`): нет — лид не паркуется."""
    return lead_letter_texts.APPROVED[_KEY_WORDS[kind]]


def letter_key(host: str, kind: Kind, thread_id: int) -> str:
    """Ключ письма вида `kind` в переписке: одно на переписку — повтор прохода второго не заводит."""
    return f"{Stage.ADVERTISERS.value}:{host}:{_KEY_WORDS[kind]}:{thread_id}"


def text_of(kind: Kind, talk: Talk) -> tuple[str, str]:
    """Запасная тема и текст письма вида `kind` — шаблоном, без модели. Незаданная подпись или адрес
    — `NotReadyError` до заведения письма: отправка отказала бы так же, но письмо осталось бы в
    очереди."""
    rendered = compose.render(
        _TEXTS[kind](), compose.values_for(host=talk.host, domain_id=talk.thread.domain_id)
    )
    what = f"{kind_of(STEPS[kind]).capitalize()} в переписке №{talk.thread.id}"
    check_ready(rendered.body, what=what)
    guards.assert_no_metrics(rendered.body)
    return rendered.subject, rendered.body


async def subject_of(session: AsyncSession, talk: Talk, fallback: str) -> str:
    """Тема письма: «Re:» ответа лида — у адресата письмо ляжет одной веткой с ним; у ответа темы
    нет — первого письма переписки; нет и его — запасная тема шаблона (`fallback`)."""
    said = (talk.reply.subject or "").strip() or await thread_first.subject(session, talk.thread.id)
    return subject_for(said)[:_SUBJECT_CHARS] if said else fallback


async def letter_for(session: AsyncSession, kind: Kind, talk: Talk) -> MessageModel:
    """Письмо вида `kind` в очередь переписки ответа `talk` — или уже заведённое с тем же ключом.

    Отказ — до заведения письма: `AnswerRefusedError` — писать в переписку нечем, ящик, начавший
    её, удалён; `NotReadyError` — подпись не задана. Без фиксации."""
    key = letter_key(talk.host, kind, talk.thread.id)
    found = await session.scalar(select(MessageModel).where(MessageModel.idempotency_key == key))
    if found is not None:
        return found
    await thread_sender(session, talk.thread.id)
    fallback, body = text_of(kind, talk)
    message = MessageModel(
        campaign_id=talk.thread.campaign_id,
        thread_id=talk.thread.id,
        domain_id=talk.thread.domain_id,
        contact_id=await answering_contact(session, talk.reply, talk.thread),
        step=STEPS[kind],
        status=MessageStatus.QUEUED,
        subject=await subject_of(session, talk, fallback),
        body=body,
        idempotency_key=key,
        answers_reply_id=talk.reply.id,
    )
    session.add(message)
    await session.flush()
    return message
