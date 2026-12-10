"""Письма лиду рекламодателя без человека: рубильники и сроки (`replies/lead_park.py`, 02.12.2026).

Три письма, все неизменяемым текстом и ответом в ту же переписку (`letters/lead_letter_texts.py`):

- **уточнение предложения** — вид ответа «их прайс»: прислали цену размещения у себя или не поняли,
  что мы предлагаем. Письмо объясняет предложение проще, лид не ждёт человека;
- **напоминание по таймеру** — вид ответа «позже»: «передали команде, вернёмся». Лид ждёт ответа
  `TIMER_DAYS` дней, потом одно напоминание; ещё `REMINDER_WAIT_DAYS` дней без ответа — лид снова
  ждёт человека;
- **переспрос пустого ответа** (10.12.2026) — ответ пришёл без текста и вложений
  (`replies/empty_reply.py`): одно письмо на переписку с просьбой прислать ответ ещё раз. Узнаёт
  такой ответ проход вида ответа до модели — модель его не читает.

Свой модуль, как у вида ответа (`config/reply_kind.py`): настройки читают только проход писем, его
проводка и парковка лида в проходе вида ответа (`replies/reply_kind_pass.py`).

**Все рубильники выключены по умолчанию.** Включать — после согласования текстов писем
(`lead_letter_texts.APPROVED`); уточнение и таймер — ещё и при включённом виде ответа
(`OUTREACH_ADVERTISER_REPLY_KIND`): припарковать лид может только уверенный вид ответа. Выключенный
рубильник — новые лиды своего вида ждут человека, как ждали.

**Свежесть** (`FRESH_HOURS`): сам проход паркует только ответы не старше этого срока — хвост лидов,
ждавших человека до включения, писем без человека не получает.

Опечатка в значении не роняет процессы (`_base.spared`): берётся «выключен» (или умолчание числа),
и при старте — громкая строка журнала с именем переменной.
"""

from __future__ import annotations

from pydantic import Field

from backend.config._base import DomainSettings, Fallback, spared

#: Дней ждём ответа после «позже» до напоминания — и после напоминания до «не ответил».
DEFAULT_TIMER_DAYS = 7
DEFAULT_REMINDER_WAIT_DAYS = 7
#: Ответ старше стольких часов сам проход не паркует.
DEFAULT_FRESH_HOURS = 48
DEFAULT_PASS_SEC = 60
DEFAULT_BATCH = 20


class _LeadLetters(DomainSettings):
    clarify_enabled: bool = Field(default=False, validation_alias="OUTREACH_ADVERTISER_CLARIFY")
    reminder_enabled: bool = Field(default=False, validation_alias="OUTREACH_ADVERTISER_REMINDER")
    empty_ask_enabled: bool = Field(default=False, validation_alias="OUTREACH_ADVERTISER_EMPTY_ASK")
    timer_days: int = Field(
        default=DEFAULT_TIMER_DAYS, ge=1, le=60, validation_alias="OUTREACH_LEAD_TIMER_DAYS"
    )
    reminder_wait_days: int = Field(
        default=DEFAULT_REMINDER_WAIT_DAYS,
        ge=1,
        le=60,
        validation_alias="OUTREACH_LEAD_REMINDER_WAIT_DAYS",
    )
    fresh_hours: int = Field(
        default=DEFAULT_FRESH_HOURS,
        ge=1,
        le=720,
        validation_alias="OUTREACH_LEAD_LETTER_FRESH_HOURS",
    )
    #: Как часто проход смотрит строки и сколько берёт за раз.
    pass_sec: int = Field(
        default=DEFAULT_PASS_SEC, ge=10, validation_alias="OUTREACH_LEAD_LETTER_PASS_SEC"
    )
    batch: int = Field(
        default=DEFAULT_BATCH, ge=1, le=200, validation_alias="OUTREACH_LEAD_LETTER_BATCH"
    )


_s, _unread = spared(
    _LeadLetters,
    {
        "OUTREACH_ADVERTISER_CLARIFY": Fallback(
            False,
            wants="true или false",
            means="уточнение предложения лиду выключено, пока значение не поправят",
        ),
        "OUTREACH_ADVERTISER_REMINDER": Fallback(
            False,
            wants="true или false",
            means="таймер лида с напоминанием выключен, пока значение не поправят",
        ),
        "OUTREACH_ADVERTISER_EMPTY_ASK": Fallback(
            False,
            wants="true или false",
            means="переспрос пустого ответа выключен, пока значение не поправят",
        ),
        "OUTREACH_LEAD_TIMER_DAYS": Fallback(
            DEFAULT_TIMER_DAYS,
            wants="целое число дней от 1 до 60",
            means=f"напоминание — через {DEFAULT_TIMER_DAYS} дней после ответа",
        ),
        "OUTREACH_LEAD_REMINDER_WAIT_DAYS": Fallback(
            DEFAULT_REMINDER_WAIT_DAYS,
            wants="целое число дней от 1 до 60",
            means=f"лид снова ждёт человека через {DEFAULT_REMINDER_WAIT_DAYS} дней после "
            "напоминания",
        ),
        "OUTREACH_LEAD_LETTER_FRESH_HOURS": Fallback(
            DEFAULT_FRESH_HOURS,
            wants="целое число часов от 1 до 720",
            means=f"проход паркует ответы не старше {DEFAULT_FRESH_HOURS} часов",
        ),
        "OUTREACH_LEAD_LETTER_PASS_SEC": Fallback(
            DEFAULT_PASS_SEC, wants="целое число секунд не меньше 10", means="проход раз в минуту"
        ),
        "OUTREACH_LEAD_LETTER_BATCH": Fallback(
            DEFAULT_BATCH, wants="целое число от 1 до 200", means="двадцать строк за проход"
        ),
    },
)

CLARIFY_ENABLED: bool = _s.clarify_enabled
REMINDER_ENABLED: bool = _s.reminder_enabled
EMPTY_ASK_ENABLED: bool = _s.empty_ask_enabled
TIMER_DAYS: int = _s.timer_days
REMINDER_WAIT_DAYS: int = _s.reminder_wait_days
FRESH_HOURS: int = _s.fresh_hours
PASS_SEC: int = _s.pass_sec
BATCH: int = _s.batch


def any_enabled() -> bool:
    """Включён ли хоть один рубильник писем лиду — читается при вызове, а не при импорте."""
    return CLARIFY_ENABLED or REMINDER_ENABLED or EMPTY_ASK_ENABLED
