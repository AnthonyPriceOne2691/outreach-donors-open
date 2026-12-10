"""Вид ответа рекламодателя моделью: рубильник прохода (`replies/reply_kind_pass.py`, 01.12.2026).

Свой модуль, как у переадресации: настройку читают только проход и его проводка.

**Выключен по умолчанию.** Включённый — проход сам спрашивает модель о ждущих человека ответах
людей в диалогах рекламодателей и ставит «в отказ» ответ, где модель уверенно назвала отказ и
привела его дословные слова (`advertiser_reply.Read.refuses`). Включать — после прогона на
лежащих ответах и записи его точности. Выключенный — проход не идёт, модель не зовётся.

**Автопередача в Kommo — свой рубильник, тоже выключен** (`OUTREACH_LEAD_KOMMO_AUTO`, 07.12.2026):
включённый — уверенный «интерес» модели берёт лид в работу и заводит сделку тем же путём, что кнопка
(`replies/lead_auto.py`). Без тега сделки (`OUTREACH_LEAD_KOMMO_TAG`) не уходит ничего. Включать —
словом владельца: это запись в Kommo без человека.

Опечатка в значении не роняет процессы (`_base.spared`): берётся «выключен», и при старте —
громкая строка журнала с именем переменной.
"""

from __future__ import annotations

from pydantic import Field

from backend.config._base import DomainSettings, Fallback, spared


class _ReplyKind(DomainSettings):
    enabled: bool = Field(default=False, validation_alias="OUTREACH_ADVERTISER_REPLY_KIND")
    #: Как часто проход смотрит ждущие ответы и сколько берёт за раз.
    pass_sec: int = Field(default=60, ge=10, validation_alias="OUTREACH_REPLY_KIND_PASS_SEC")
    batch: int = Field(default=20, ge=1, le=200, validation_alias="OUTREACH_REPLY_KIND_BATCH")
    lead_kommo_auto: bool = Field(default=False, validation_alias="OUTREACH_LEAD_KOMMO_AUTO")


_s, _unread = spared(
    _ReplyKind,
    {
        "OUTREACH_ADVERTISER_REPLY_KIND": Fallback(
            False,
            wants="true или false",
            means="вид ответа рекламодателя моделью выключен, пока значение не поправят",
        ),
        "OUTREACH_REPLY_KIND_PASS_SEC": Fallback(
            60, wants="целое число секунд не меньше 10", means="проход раз в минуту"
        ),
        "OUTREACH_REPLY_KIND_BATCH": Fallback(
            20, wants="целое число от 1 до 200", means="двадцать ответов за проход"
        ),
        "OUTREACH_LEAD_KOMMO_AUTO": Fallback(
            False,
            wants="true или false",
            means="автопередача лидов в Kommo выключена, пока значение не поправят",
        ),
    },
)

ENABLED: bool = _s.enabled
PASS_SEC: int = _s.pass_sec
BATCH: int = _s.batch
LEAD_KOMMO_AUTO: bool = _s.lead_kommo_auto
