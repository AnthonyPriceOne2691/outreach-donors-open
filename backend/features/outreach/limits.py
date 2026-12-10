"""Лимиты домена и направления — фильтр ящиков до выбора ящика (Ф4, срез 4.5a).

`senders.pick` знает только ящик, а репутация живёт выше — у домена (несколько ящиков
на одном домене) и у направления. Фильтр отдаёт годные ящики и
причину словами для каждого отсеянного; `pick` выбирает среди годных по прежнему
правилу. Счёт — тот же, что у разгона (первые письма, сутки по UTC), сложенный по
домену и этапу. Фильтр — только для первого письма: добивка и ответ уходят с ящика
своей переписки (`letters/mailbox.py`). Нет строки `sending_domains` и лимита
`OUTREACH_<ЭТАП>_DAILY_LIMIT` — всё как было (у доноров их нет).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import Stage
from backend.features.core.models.outreach import SenderModel, SendingDomainModel

DIRECTION_SPENT = "у направления кончился дневной лимит"
#: Настройка лимита направления не прочиталась (`config/outreach.direction_unread`): лимит — ноль,
#: и «кончился дневной лимит (0 из 0)» спрятал бы опечатку — отказ называет настройку.
DIRECTION_UNREAD = "настройка лимита направления не прочитана"
DOMAIN_SPENT = "домен исчерпан на сегодня"
DOMAIN_PAUSED = "домен на паузе"
DOMAIN_YOUNG = "домен на выдержке"
DOMAIN_ELSEWHERE = "домен записан за другим направлением"
BOX_CUT = "ящику снижен лимит на сутки (мягкие отказы)"
#: Отказ коротко — значком у ящика на экране доменов (`api/letters/forecast_schemas`): адрес ящика
#: и счёт там стоят своими колонками, а слова целиком — по нажатию. Ключ — начало слов отказа.
#: Не длиннее двух-трёх слов: колонка значка — по самому длинному. Сниженный лимит — «выбран», а не
#: «снижен»: что он снижен, строка говорит у счёта.
SHORT = {
    BOX_CUT: "лимит ящика выбран",
    DOMAIN_SPENT: "домен исчерпан",
    DOMAIN_PAUSED: "домен на паузе",
    DOMAIN_YOUNG: "домен на выдержке",
    DOMAIN_ELSEWHERE: "другое направление",
    DIRECTION_SPENT: "направление исчерпано",
    DIRECTION_UNREAD: "лимит не прочитан",
}
#: Отказ, начала которого `SHORT` не знает: значок не выдумывает причину и не растёт в абзац.
SHORT_UNKNOWN = "не пишет"


@dataclass(frozen=True, slots=True)
class Screened:
    """Ящики этапа после фильтра: годные и причина словами для каждого отсеянного."""

    fit: tuple[SenderModel, ...]
    refused: dict[int, str] = field(default_factory=dict)

    def why(self) -> str | None:
        """Причины отсева без повторов — для отказа «писать некому». `None` — не было."""
        return "; ".join(dict.fromkeys(self.refused.values())) or None


def screen(
    senders: Sequence[SenderModel],
    *,
    stage: Stage,
    sent_today: Mapping[int, int],
    domains: Mapping[str, SendingDomainModel],
    direction_limit: int | None,
    now: datetime,
    cuts: Mapping[int, int] | None = None,
    direction_unread: str | None = None,
) -> Screened:
    """Кто из включённых ящиков этапа сегодня проходит лимиты домена и направления.
    `direction_unread` — имя настройки лимита направления, если она не прочиталась
    (`config/outreach.direction_unread`): отказ тогда называет её."""
    own = [sender for sender in senders if sender.enabled and sender.stage is stage]
    spent = sum(sent_today.get(sender.id, 0) for sender in senders if sender.stage is stage)
    if direction_limit is not None and spent >= direction_limit:
        why = _direction_refusal(spent, direction_limit, direction_unread)
        return Screened(fit=(), refused=dict.fromkeys((sender.id for sender in own), why))

    by_domain: Counter[str] = Counter()
    for sender in senders:
        by_domain[sender.domain] += sent_today.get(sender.id, 0)
    fit: list[SenderModel] = []
    refused: dict[int, str] = {}
    for sender in own:
        cut, sent = (cuts or {}).get(sender.id), sent_today.get(sender.id, 0)
        verdict = (
            f"{BOX_CUT}: {sender.email} — {sent} из {cut}"
            if cut is not None and sent >= cut
            else _domain_refusal(domains.get(sender.domain), stage, by_domain[sender.domain], now)
        )
        if verdict is None:
            fit.append(sender)
        else:
            refused[sender.id] = verdict
    return Screened(fit=tuple(fit), refused=refused)


def _direction_refusal(spent: int, limit: int, unread: str | None) -> str:
    """Почему направление сегодня не пишет: выбрало лимит — или его настройка не прочиталась,
    и лимит тогда ноль до правки `.env`."""
    if unread is not None:
        return unread_words(unread)
    return f"{DIRECTION_SPENT} ({spent} из {limit} первых писем)"


def short(words: str) -> str:
    """Отказ коротко — по началу слов: фильтр строит их из постоянных выше (`SHORT`)."""
    return next((label for kind, label in SHORT.items() if words.startswith(kind)), SHORT_UNKNOWN)


def unread_words(name: str) -> str:
    """Почему у направления ноль первых писем: настройка его лимита `name` не прочиталась. Одни
    слова у отказа выбора ящика и у прогноза рассылки (`outreach/capacity.py`)."""
    return f"{DIRECTION_UNREAD}: {name} — первых писем ноль, пока её не поправят в .env"


def domain_shut(row: SendingDomainModel, stage: Stage, now: datetime) -> str | None:
    """Чем домен закрыт для этапа помимо дневного счёта — или `None`, если открыт.

    Чужое направление, пауза, выдержка — одно правило у фильтра отправки и у сторожа
    почты (`ops/mail_watch._shut`): закрытый домен — поломка, исчерпанный на сегодня — нет.
    """
    if row.stage is not stage:
        return f"{DOMAIN_ELSEWHERE}: {row.domain} — {row.stage.value}"
    if row.paused_at is not None:
        return f"{DOMAIN_PAUSED}: {row.domain} — {row.pause_reason or 'без причины'}"
    if row.young_until is not None and now < row.young_until:
        return f"{DOMAIN_YOUNG}: {row.domain} — до {row.young_until:%d.%m %H:%M} UTC"
    return None


def _domain_refusal(
    row: SendingDomainModel | None, stage: Stage, sent: int, now: datetime
) -> str | None:
    """Почему домен сегодня не пишет — или `None`, если пишет."""
    if row is None:
        return None
    if (shut := domain_shut(row, stage, now)) is not None:
        return shut
    if sent >= row.daily_limit:
        return f"{DOMAIN_SPENT}: {row.domain} — {sent} из {row.daily_limit}"
    return None


async def sending_domains(session: AsyncSession) -> dict[str, SendingDomainModel]:
    """Строки доменов рассылки по имени домена — таблица маленькая, читается целиком."""
    rows = await session.execute(select(SendingDomainModel))
    return {row.domain: row for row in rows.scalars().all()}
