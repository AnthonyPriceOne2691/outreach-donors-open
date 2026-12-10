"""Письма лиду без человека по ответам, уже ждущим человека: `outreach lead-letters`.

Новые ответы «их прайс» и «позже» паркует сам проход вида ответа (`replies/reply_kind_pass._park`),
если ответ свежий (`OUTREACH_LEAD_LETTER_FRESH_HOURS`). Ответы старше — хвост, ждавший человека до
включения писем, — проход не трогает: его берёт эта команда, по слову человека.

**По умолчанию — предпросмотр**: по каждому ждущему человека ответу, у которого в снимке прохода
вид «их прайс» или «позже», — какое письмо встанет и когда уйдёт, а если не встанет — почему. Без
модели (вид — из снимка, `Read.of_snapshot`) и без записи. Парковка — только `--write`, и только для
названных переписок (`--threads`) или для всех (`--all`).

    outreach lead-letters                          предпросмотр по всем ждущим
    outreach lead-letters --threads 12,15          предпросмотр этих переписок
    outreach lead-letters --write --threads 12,15  припарковать эти
    outreach lead-letters --write --all            припарковать все, кому письмо встаёт

Условия — те же, что у прохода (`reply_kind_pass.letter_for`), кроме свежести: рубильник письма
включён, текст утверждён, вид уверенный, в переписке не было уточнения и такого же письма, раньше
никто не ждёт человека, правило снятия письма молчит. Рубильник выключен — письмо не встаёт и здесь:
строку снял бы разбор мёртвых. Письмо отправит проход писем лиду (`letters/lead_letter_send.py`) —
в рабочие часы получателя и в лимитах ящика переписки. Кто припарковал хвост — в снимке ответа
(`letter_by`).
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from backend.cli import lead_waiting
from backend.cli.lead_waiting import Waiting
from backend.cli.prune import in_session
from backend.config import lead_letters as cfg
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import advertiser_reply, lead_park, reply_kind_pass
from backend.features.replies.advertiser_reply import Read
from backend.features.replies.repository import LeadError

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_MISUSED = 2

#: Сколько ответов команда берёт за раз.
PREVIEW_LIMIT = 200

#: Кто припарковал — в снимке ответа: проход этой отметки не ставит.
BY_COMMAND = "outreach lead-letters"

#: Виды ответа в снимке, по которым письмо встаёт (`reply_kind_pass.PARKS`), — словами строки.
KIND_WORDS = {
    advertiser_reply.Kind.THEIR_PRICE.value: "их прайс",
    advertiser_reply.Kind.LATER.value: "«позже»",
}
LETTER_WORDS = {lead_park.Kind.CLARIFY: "уточнение", lead_park.Kind.TIMER: "таймер"}


def add_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    command = sub.add_parser(
        "lead-letters",
        help="письма лиду без человека по ответам, уже ждущим человека: предпросмотр, "
        "с --write — парковка",
    )
    lead_waiting.add_arguments(
        command,
        write="припарковать: строка письма и метка; без него — только предпросмотр, ничего не пишет",
        limit=PREVIEW_LIMIT,
    )


async def waiting(
    session: AsyncSession, thread_ids: Sequence[int] = (), *, limit: int = PREVIEW_LIMIT
) -> list[Waiting]:
    """Ждущие ответы с видом «их прайс» или «позже» в снимке прохода — переписок `thread_ids`
    или все."""
    return await lead_waiting.waiting(
        session,
        ReplyModel.model_parse["kind"].astext.in_(list(KIND_WORDS)),
        thread_ids=thread_ids,
        limit=limit,
    )


@dataclass(frozen=True, slots=True)
class Look:
    """Что встанет по ответу: письмо — или почему нет."""

    found: Waiting
    kind: lead_park.Kind | None
    why: str | None


async def look(session: AsyncSession, found: Waiting, now: datetime) -> Look:
    """Предпросмотр одного ответа — проверками прохода без свежести. Только чтение."""
    read = Read.of_snapshot(found.reply.model_parse or {})
    kind, why = await reply_kind_pass.letter_for(session, found.reply, read, now, tail=True)
    return Look(found, kind, why)


def when(seen: Look, now: datetime) -> str:
    """Когда уйдёт письмо: уточнение — ближайшим проходом, напоминание — в срок таймера от ответа."""
    if seen.kind is lead_park.Kind.CLARIFY:
        return "уйдёт ближайшим проходом писем, в часы получателя"
    due = seen.found.reply.created_at + timedelta(days=cfg.TIMER_DAYS)
    if due <= now:
        return "срок таймера прошёл — напоминание уйдёт ближайшим проходом писем"
    return f"напоминание — {due:%d.%m.%Y}, если с сайта не ответят раньше"


async def write(
    session: AsyncSession, found: Sequence[Waiting], *, now: datetime
) -> list[tuple[Look, bool]]:
    """Припарковать тех, кому письмо встаёт: по ответу — своя фиксация. Решили, пока команда
    смотрела, — та же проверка, что у кнопок (`lead_park.park`), и ответ остаётся ждать."""
    done: list[tuple[Look, bool]] = []
    for one in found:
        seen = await look(session, one, now)
        parked = False
        kind = seen.kind
        if kind is not None:
            try:
                await lead_park.park(session, one.reply, kind, now=now)
            except LeadError as exc:
                logger.info(
                    "письма лиду: ответ №%s — решили, пока команда смотрела: %s", one.reply.id, exc
                )
                seen = Look(one, None, str(exc))
            else:
                one.reply.model_parse = {
                    **(one.reply.model_parse or {}),
                    "letter": kind.value,
                    "letter_held": None,
                    "letter_by": BY_COMMAND,
                }
                parked = True
        await session.commit()
        done.append((seen, parked))
    return done


def _threads(raw: str) -> list[int]:
    return [int(part) for part in raw.replace(" ", "").split(",") if part]


def _print(looks: Sequence[Look], now: datetime) -> None:
    for one in looks:
        reply = one.found.reply
        said = KIND_WORDS.get(str((reply.model_parse or {}).get("kind")), "?")
        print(
            f"Переписка №{one.found.thread_id} · {one.found.host} · ответ №{reply.id} "
            f"от {reply.created_at:%d.%m.%Y} — {said}"
        )
        if one.kind is not None:
            print(f"  → {LETTER_WORDS[one.kind]}: {when(one, now)}")
        else:
            print(f"  → не встанет: {one.why}")


def _print_preview(looks: Sequence[Look], now: datetime) -> None:
    if not looks:
        print("Ждущих человека ответов рекламодателей с видом «их прайс» или «позже» нет.")
        return
    _print(looks, now)
    going = [one for one in looks if one.kind is not None]
    clarify = sum(one.kind is lead_park.Kind.CLARIFY for one in going)
    print(
        f"\nОтветов: {len(looks)}, письмо встанет: {len(going)} (уточнений {clarify}, "
        f"таймеров {len(going) - clarify}). Ничего не записано."
    )
    if going:
        listed = ",".join(str(one.found.thread_id) for one in going)
        print(f"Припарковать: outreach lead-letters --write --threads {listed}")


async def _run(session: AsyncSession, threads: Sequence[int], args: argparse.Namespace) -> int:
    now = datetime.now(UTC)
    found = await waiting(session, threads, limit=args.limit)
    if not args.write:
        _print_preview([await look(session, one, now) for one in found], now)
        return EXIT_OK
    done = await write(session, found, now=now)
    _print([seen for seen, _ in done], now)
    print(f"\nПрипарковано: {sum(parked for _, parked in done)} из {len(done)}.")
    return EXIT_OK


async def cmd_lead_letters(args: argparse.Namespace) -> int:
    """Предпросмотр по умолчанию; `--write` — с `--threads` или `--all`."""
    threads = _threads(args.threads)
    if args.write and not (threads or args.all):
        print("С --write назовите переписки (--threads 12,15) или возьмите все (--all).")
        return EXIT_MISUSED
    return await in_session(lambda session: _run(session, threads, args))
