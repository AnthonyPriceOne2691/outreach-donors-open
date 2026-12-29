"""Бриф агента продаж — то, что шов получает до письма (`AgentStage.brief`).

Порядок — от дешёвого к дорогому, и модель здесь одна — ситуации письма:

1. **нет имени отправителя продаж** в настройках — человеку: подписать черновик
   нечем. Пустой подписи шов не примет, а общая (`sign_as=None`) подписала бы
   письмо продаж именем отправителя доноров;
2. **разметка ролей модели** (общая очистка шва заменила её меткой) или
   **сигнатуры инъекции** (`safety.py`: T1–T6) — в любом письме собеседника из
   переписки брифа, не только в последнем: писатель видит их все (решение
   владельца 07.10). Человеку: похоже на попытку управлять агентом. Последнее
   письмо этой же проверкой проходит канарейка инъекций;
3. **язык письма** по алфавиту не определён — человеку: судья не сверит язык
   черновика с письмом, а писать вслепую нельзя;
4. **ситуация** (модель) → «нужен ли ответ» — кодом: «спасибо» и автоответ —
   `no_reply`, писатель не зовётся; сбой разбора — `human`, черновик без текста;
5. **ход** по таблице; ход «лид» (собеседник хочет говорить) письма не пишет — пропуск
   `no_reply` со словами «агент понял: хочет говорить» (`moves.LEAD_SKIP`): лида передают
   телемаркетологу тем же путём, что по виду ответа (`agent/handover.py`, крючок этапа);
   ход зовёт, а позвать некуда — у хода с `no_link_lead` (вопрос, цена) пропуск `no_reply`
   со словами «агент понял: задал вопрос, ссылок менеджера нет» (`moves.QUESTION_SKIP`) и та же
   передача; у остальных — `human` со словами, что заполнить;
6. **факты под ход** строками, `meta` для калибровки и подпись персоной продаж —
   у всех брифов, где имя задано: «всё же написать» тоже подпишет ею. Имя и должность
   персоны — из набора «Отправителя» на языке переписки (`sender.of_thread`), ссылки — общие.

Пропуск — без фактов: «всё же написать» поверх пропуска пишет без хода, и судья
продаж отдаёт такой черновик человеку (`judge.py`).

Потолок расхода перед вызовом ситуации проверяет сама ситуация, и её расход
пишется операцией `sales_situation`: шов считает только писателя и судью.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import sales as sales_cfg
from backend.features.agent.cleaning import ROLE_PLACEHOLDER
from backend.features.agent.stages import Brief, Conversation, Skip, SkipKind
from backend.features.agent.writer import Turn
from backend.features.sales import kb
from backend.features.sales import sender as sales_sender
from backend.features.sales.agent import facts, judge, moves, reading, safety, situation
from backend.features.sales.agent.situation import Label, Situation
from backend.features.sales.models import SalesLeadModel, SalesThreadModel

#: Почему ответ не нужен — словами для человека.
_SILENT_WHY = {
    Label.ACK: "собеседник благодарит или подтверждает, вопроса нет",
    Label.AUTORESPONDER: "это автоответ",
}
_WHERE = "заполните «Продажи» → «Отправитель»"
_NO_NAME = f"нет имени отправителя продаж в настройках — подписать черновик нечем; {_WHERE}"


def versions() -> dict[str, str]:
    """Версии того, по чему бриф собран, — калибровка сравнивает черновики по ним."""
    return {
        "situation": situation.PROMPT_VERSION,
        "judge": judge.PROMPT_VERSION,
        "moves": moves.table().version,
    }


def held(letter: str) -> str | None:
    """Почему письмо сразу человеку — до модели. `None` — агент берётся.

    Письмо — после общей очистки шва (`agent/cleaning.clean`): так его видит бриф."""
    if ROLE_PLACEHOLDER in letter:
        return "в письме разметка ролей модели — похоже на попытку управлять агентом"
    threat = safety.threat(letter)
    if threat is not None:
        return threat
    if reading.language_of(letter) is None:
        return "язык письма не определён: не кириллица и не латиница — судья его не сверит"
    return None


def held_earlier(turns: Sequence[Turn]) -> str | None:
    """Инъекция в прежнем письме собеседника — писатель видит всю переписку, не только
    последнее письмо. `None` — прежние письма чисты."""
    theirs = [turn.text for turn in turns if not turn.ours][:-1]
    for number, text in enumerate(theirs, start=1):
        if ROLE_PLACEHOLDER in text:
            return f"в прежнем письме собеседника (№{number}) разметка ролей модели"
        threat = safety.threat(text)
        if threat is not None:
            return f"в прежнем письме собеседника (№{number}): {threat.removeprefix('в письме ')}"
    return None


def _skipped(found: Situation, meta: dict[str, Any]) -> Skip | None:
    """Пропуск по ситуации: ответ не нужен, агент не понял письмо — или собеседник хочет
    говорить: лида передают телемаркетологу (`_handed`)."""
    if not found.reply_needed:
        return Skip(SkipKind.NO_REPLY, f"ответ не нужен: {_SILENT_WHY[found.label]}")
    if found.label is Label.PARSE_FAILED:
        return Skip(SkipKind.HUMAN, "агент не понял письмо: " + "; ".join(found.notes))
    return _handed(found, meta)


def _deferred(turns: Sequence[Turn]) -> list[str]:
    """Наши прежние отсрочки — второй раз писатель откладывать не должен."""
    return [phrase for turn in turns if turn.ours for phrase in reading.deferrals(turn.text)]


def _tags(entries: Sequence[kb.Fact]) -> tuple[str, ...]:
    return tuple(sorted({tag for entry in entries for tag in entry.tags}))


def _handed(found: Situation, meta: dict[str, Any]) -> Skip | None:
    """Ход «лид»: собеседник хочет говорить — письма нет, лида передают телемаркетологу."""
    move = moves.table().move(found.label)
    if not move.lead:
        return None
    meta |= {"move": move.name, "lead": True}
    return Skip(SkipKind.NO_REPLY, moves.LEAD_SKIP)


async def _lead_country(session: AsyncSession, thread_id: int) -> str | None:
    """Страна лида конкретного диалога, независимо от языка переписки."""
    return await session.scalar(
        select(SalesLeadModel.country)
        .join(SalesThreadModel, SalesThreadModel.lead_id == SalesLeadModel.id)
        .where(SalesThreadModel.thread_id == thread_id)
    )


def _answered(
    entries: Sequence[kb.Fact],
    found: Situation,
    *,
    language: str,
    sender: sales_sender.Sender,
    country: str | None,
    conversation: Conversation,
    meta: dict[str, Any],
    sign_as: str,
) -> Brief:
    """Ответ нужен: ход по таблице и факты под него — или человеку, если позвать некуда."""
    move = moves.table().move(found.label)
    selected = facts.select(
        entries,
        move=move,
        situation=found,
        language=language,
        sender=sender,
        deferred=_deferred(conversation.turns),
        country=country,
    )
    meta |= {
        "move": move.name,
        "lead": move.lead,
        "cta": selected.cta.value if selected.cta else None,
        "kb_ids": list(selected.kb_ids),
        # После удаления записи менеджеру всё ещё нужно её название при отправке.
        "kb_titles": {str(item.id): item.title for item in entries if item.id in selected.kb_ids},
    }
    if selected.no_cta_link and move.no_link_lead:
        # Ответить и позвать нечем, а лид спросил: письма нет, лида передают телемаркетологу тем
        # же путём, что «хочет говорить». Ссылки появятся — этот же ход снова пишет письмо.
        meta["lead"] = True
        return Brief(skip=Skip(SkipKind.NO_REPLY, moves.QUESTION_SKIP), meta=meta, sign_as=sign_as)
    if selected.no_cta_link:
        wanted = " или ".join(option.value for option in move.cta)
        why = f"ход «{move.name}» зовёт ({wanted}), а ссылок нет — {_WHERE}"
        return Brief(skip=Skip(SkipKind.HUMAN, why), meta=meta, sign_as=sign_as)
    return Brief(facts=selected.lines, meta=meta, sign_as=sign_as)


async def brief(session: AsyncSession, conversation: Conversation) -> Brief:
    """Что шов отдаст писателю и судье — или почему писать не надо. Отправитель — набора языка
    переписки (`sender.of_thread`): тем же набором отправка подпишет ответ и поставит имя в From."""
    sender = await sales_sender.of_thread(session, conversation.thread_id)
    sign_as = (sender.values.get("sender_name") or "").strip()
    letter = situation.last_letter(conversation.turns)
    language = reading.language_of(letter)
    meta: dict[str, Any] = {
        "language": language,
        "turn": situation.turn_of(conversation.turns),
        "versions": versions(),
        "judge_mode": sales_cfg.JUDGE_MODE.value,
    }
    if not sign_as:
        return Brief(skip=Skip(SkipKind.HUMAN, _NO_NAME), meta=meta)
    why = held(letter) or held_earlier(conversation.turns)
    if why is not None or language is None:
        return Brief(skip=Skip(SkipKind.HUMAN, why or ""), meta=meta, sign_as=sign_as)
    entries = await kb.facts(session)
    meta["kb_version"] = kb.version_of(entries)
    found = await situation.classify(session, conversation, tags=_tags(entries))
    meta |= found.meta()
    skip = _skipped(found, meta)
    if skip is not None:
        return Brief(skip=skip, meta=meta, sign_as=sign_as)
    country = await _lead_country(session, conversation.thread_id)
    # Пока модель разбирала письмо, менеджер мог изменить или отключить запись.
    entries = await kb.facts(session)
    meta["kb_version"] = kb.version_of(entries)
    return _answered(
        entries,
        found,
        language=language,
        sender=sender,
        country=country,
        conversation=conversation,
        meta=meta,
        sign_as=sign_as,
    )
