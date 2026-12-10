"""Рассылка: отправка, добивки, лимиты на отправителя."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator

from backend.config._base import DomainSettings, Fallback, spared


class _Outreach(DomainSettings):
    sendgrid_api_key: str = Field(default="", validation_alias="OUTREACH_SENDGRID_API_KEY")
    # Предохранитель первых дней: пока список не пуст, боевой транспорт
    # пишет только на эти адреса (или домены). Пустой список означает
    # «кому угодно» — и каждое письмо тогда говорит об этом в лог.
    allowed_recipients: str = Field(default="", validation_alias="OUTREACH_ALLOWED_RECIPIENTS")
    # Открытый ключ, которым платформа подписывает события доставки
    # (base64 из её кабинета). Пусто — вебхук отказывает всем:
    # непроверенное событие паркует наши домены и пишет в стоп-лист.
    events_public_key: str = Field(default="", validation_alias="OUTREACH_EVENTS_PUBLIC_KEY")
    inbound_secret: str = Field(default="", validation_alias="OUTREACH_INBOUND_SECRET")
    # Транспорт отправки: `null` ничего не шлёт и работает только
    # на выдуманных доменах, `sendgrid` шлёт по-настоящему.
    transport: str = Field(default="null", validation_alias="OUTREACH_TRANSPORT")
    # Приставка поддомена ответов у каждого домена отправки: письмо
    # с anna@mail-a.example просит отвечать на anna+метка@replies.mail-a.example
    # (docs/OUTREACH_THREADS.md). Приставка, а не домен: один общий домен
    # ответов связывал бы все домены рассылки между собой.
    reply_subdomain: str = Field(default="replies", validation_alias="OUTREACH_REPLY_SUBDOMAIN")
    # Юридический блок письма. Пусто — боевая отправка не разрешается:
    # без них рассылка нарушает законы почти во всех целевых странах.
    # Чьим именем подписаны письма. Имя человека, а не ящика: ящики
    # ротируются по остатку дневного лимита, подпись — нет.
    sender_name: str = Field(default="", validation_alias="OUTREACH_SENDER_NAME")
    # Автопилот агента переписки: ответ уходит без человека в границах настроек
    # этапа. Выключатель сервера поверх флага этапа в коде и режима на экране:
    # пока он выключен, «автопилот» не сохранить и не исполнить. На проде
    # выключен — решение владельца 04.10.2026: сначала черновики.
    agent_autopilot: bool = Field(default=False, validation_alias="OUTREACH_AGENT_AUTOPILOT")
    postal_address: str = Field(default="", validation_alias="OUTREACH_POSTAL_ADDRESS")
    unsubscribe_url: str = Field(default="", validation_alias="OUTREACH_UNSUBSCRIBE_URL")
    # Передача лида дальше (`replies/lead_handoff.py`): адрес приёма у CRM и общий
    # секрет подписи. Пусто — вебхук не уходит, лид остаётся в диалогах и в CSV.
    lead_webhook_url: str = Field(default="", validation_alias="OUTREACH_LEAD_WEBHOOK_URL")
    lead_webhook_secret: str = Field(default="", validation_alias="OUTREACH_LEAD_WEBHOOK_SECRET")
    # Лид, взятый в работу, — ещё и сделкой в Kommo через шлюз агентства (`lead_kommo/handoff.py`):
    # тег сделки и контакта, по нему Kommo своим правилом ставит ответственного. Учётка, воронка,
    # этап и источник — шлюза продаж (`SALES_KOMMO_*`): воронка та же. Пусто — в Kommo не уходит.
    lead_kommo_tag: str = Field(default="", validation_alias="OUTREACH_LEAD_KOMMO_TAG")
    # Писем на отправителя в день. Держим низким: схема на многих доменах
    # работает именно за счёт малого объёма на ящик — так в требованиях.
    daily_cap_per_sender: int = Field(default=20, validation_alias="OUTREACH_DAILY_CAP_PER_SENDER")
    # Разгон нового отправителя: ступени дневного капа по дням.
    warmup_daily_caps: str = Field(default="5,10,15,20", validation_alias="OUTREACH_WARMUP_CAPS")
    warmup_step_days: int = Field(default=2, validation_alias="OUTREACH_WARMUP_STEP_DAYS")
    # Сколько добивок в час уходит с одного ящика. Свой потолок, потому
    # что дневной кап добивки не считает (решение 21.09.2026): иначе
    # backlog первых писем голодит цепочки, а цепочки съедают квоту
    # новых доноров. Час — чтобы сотня подошедших добивок не ушла пачкой
    # за минуту: почтовая платформа смотрит на скорость.
    followup_per_sender_per_hour: int = Field(
        default=10, validation_alias="OUTREACH_FOLLOWUP_PER_SENDER_PER_HOUR"
    )
    # Сколько добивок в сутки уходит с одного ящика. Часового потолка мало:
    # добивки, чей срок выпал на выходные, все уходят в понедельник, и ящик
    # отдаёт за день больше своего дневного лимита первых писем, а
    # направление — больше обычного дня (случай
    # 09.11.2026). После такого дня почта получателей отвергает письма как
    # спам. Сверх потолка добивка ждёт следующих суток: срок переносится на
    # их начало. Потолок один для ящиков всех направлений.
    followup_per_sender_per_day: int = Field(
        default=20, ge=0, validation_alias="OUTREACH_FOLLOWUP_PER_SENDER_PER_DAY"
    )
    # Пауза между письмами ящика у прохода добивок (ящики всех этапов), минут, с разбросом
    # ±50% (`letters/followup_pace.py`). Потолки выше — верхняя граница, но не темп: часовой ящик
    # выбирал за несколько минут в начале каждого часа (16.11.2026). Пауза меряется от последнего
    # письма ящика любого вида — первого, добивки, перезапроса цены, — поэтому 15, а не «окно на
    # норму» (540 мин / 20 = 27): суточная норма добивок (20) с паузой 15 минут сходит за ~5 часов,
    # а если ящик в тот же день отдаёт и дневной кап первых писем проходом автоотправки (20 писем
    # через 10 минут, ~3,3 часа), вместе выходит ~8,3 часа — окно получателя 09:00–18:00 вмещает
    # оба. При 27 минутах та же пара не влезала бы в день, и часть добивок каждый день уезжала бы
    # на завтра. Ноль — паузы нет, как до 16.11.2026: только потолки.
    followup_gap_min: int = Field(
        default=15, ge=0, le=240, validation_alias="OUTREACH_FOLLOWUP_GAP_MIN"
    )
    # Добивки: дни от ПРЕДЫДУЩЕГО письма, по шагу (`letters/chain.py`). «7,7» — на 7-й
    # и 14-й день от первого письма. Прежнее «7,14» стояло с подписью
    # «дни от первого письма», а счёт шёл от предыдущего: вторая добивка уходила позже
    # срока (сверка ТЗ 12.10.2026). Стоп при любом ответе или отписке.
    followup_days: str = Field(default="7,7", validation_alias="OUTREACH_FOLLOWUP_DAYS")
    # Уникализация письма: целевая доля изменённых слов.
    uniqueness_target_min: float = Field(default=0.15, validation_alias="OUTREACH_UNIQ_MIN")
    uniqueness_target_max: float = Field(default=0.25, validation_alias="OUTREACH_UNIQ_MAX")
    # Уверенность разбора ответа ниже порога — в ручную очередь, не в базу.
    price_confidence_threshold: float = Field(
        default=0.80, validation_alias="OUTREACH_PRICE_CONFIDENCE"
    )
    # Сколько донор, промолчавший на всю цепочку, не возвращается в отбор.
    # Требование про повторы говорит только сроками годности данных
    # (метрик и цены), а молчание в ответ не покрывает вовсе:
    # по одной свежести домен вернулся бы сразу после срока метрик, и мы заплатили бы
    # за метрики, чтобы написать четвёртое письмо тому, кто трижды промолчал.
    # Год — как срок записи в стоп-листе поставщиков (`ADVERTISERS_SUPPLIER_TERM_MONTHS`).
    silence_days: int = Field(default=365, validation_alias="OUTREACH_SILENCE_DAYS")
    # Сколько не спрашивать донора, ответившего «не продаём размещения».
    # Год, как у молчания: ответ «нет» меняется со сменой владельца или
    # политики, а переспрашивать раньше — жалоба на спам.
    decline_days: int = Field(default=365, validation_alias="OUTREACH_DECLINE_DAYS")
    # Перезапрос цены одному донору — не чаще раза в столько дней
    # (`letters/price_recheck.py`). Перезапрос — письмо живому человеку по нажатию,
    # и второе такое же через день читалось бы как добивка ответившему.
    # Не меньше суток: ноль снял бы срок повтора вовсе — перезапрос по каждому нажатию.
    price_recheck_days: int = Field(
        default=14, ge=1, validation_alias="OUTREACH_PRICE_RECHECK_DAYS"
    )
    # Сколько писем сборка готовит разом: вызовы модели пачки уходят вместе, в очередь
    # письма ложатся по одному (`letters/building.py`). 1 — прежний порядок по одному;
    # больше — ближе к лимиту частоты провайдера модели, отказ по частоте повторяется.
    build_concurrency: int = Field(default=8, ge=1, validation_alias="OUTREACH_BUILD_CONCURRENCY")
    # Очередь доноров и рекламодателей, запущенная человеком, уходит сама каждый день
    # (`letters/autosend.py`). Рубильник, а не включатель: режим включает только человек
    # кнопкой «Отправить очередь»; выключенный — все проходы стоят одной правкой .env.
    autosend: bool = Field(default=True, validation_alias="OUTREACH_AUTOSEND")
    autosend_pass_sec: int = Field(
        default=60, ge=10, le=3600, validation_alias="OUTREACH_AUTOSEND_PASS_SEC"
    )
    # Пауза между первыми письмами ящика у прохода — с разбросом ±50%.
    autosend_gap_min: int = Field(
        default=10, ge=1, le=240, validation_alias="OUTREACH_AUTOSEND_GAP_MIN"
    )
    # Окно получателя у прохода: дни «1-5» или «1,3,5» (1 — понедельник) и часы «09:00-18:00»
    # по часам получателя. Кнопка «Отправить очередь» окна не ждёт — решает человек. То же окно и
    # тот же пояс держат добивки доноров и рекламодателей (16.11.2026, `letters/followup_window.py`).
    autosend_days: str = Field(default="1-5", validation_alias="OUTREACH_AUTOSEND_DAYS")
    autosend_hours: str = Field(default="09:00-18:00", validation_alias="OUTREACH_AUTOSEND_HOURS")
    # Пояс получателя, когда страна неизвестна: доноры и рекламодатели — в основном в Европе.
    autosend_zone: str = Field(default="Europe/Berlin", validation_alias="OUTREACH_AUTOSEND_ZONE")


_s = _Outreach()

SENDGRID_API_KEY: str = _s.sendgrid_api_key.strip()  # хвостовой пробел из .env
EVENTS_PUBLIC_KEY: str = _s.events_public_key.strip()
ALLOWED_RECIPIENTS: tuple[str, ...] = tuple(
    item.strip().lower() for item in _s.allowed_recipients.split(",") if item.strip()
)
TRANSPORT: str = _s.transport
REPLY_SUBDOMAIN: str = _s.reply_subdomain
SENDER_NAME: str = _s.sender_name
AGENT_AUTOPILOT: bool = _s.agent_autopilot
POSTAL_ADDRESS: str = _s.postal_address
UNSUBSCRIBE_URL: str = _s.unsubscribe_url
LEAD_WEBHOOK_URL: str = _s.lead_webhook_url.strip()
LEAD_WEBHOOK_SECRET: str = _s.lead_webhook_secret
LEAD_KOMMO_TAG: str = _s.lead_kommo_tag.strip()
INBOUND_SECRET: str = _s.inbound_secret
DAILY_CAP_PER_SENDER: int = _s.daily_cap_per_sender
WARMUP_DAILY_CAPS: tuple[int, ...] = tuple(int(x) for x in _s.warmup_daily_caps.split(","))
WARMUP_STEP_DAYS: int = _s.warmup_step_days
FOLLOWUP_DAYS: tuple[int, ...] = tuple(int(x) for x in _s.followup_days.split(","))
FOLLOWUP_PER_SENDER_PER_HOUR: int = _s.followup_per_sender_per_hour
FOLLOWUP_PER_SENDER_PER_DAY: int = _s.followup_per_sender_per_day
FOLLOWUP_GAP_MIN: int = _s.followup_gap_min
UNIQUENESS_TARGET_MIN: float = _s.uniqueness_target_min
UNIQUENESS_TARGET_MAX: float = _s.uniqueness_target_max
PRICE_CONFIDENCE_THRESHOLD: float = _s.price_confidence_threshold
SILENCE_DAYS: int = _s.silence_days
DECLINE_DAYS: int = _s.decline_days
PRICE_RECHECK_DAYS: int = _s.price_recheck_days
BUILD_CONCURRENCY: int = _s.build_concurrency
#: Очередь, запущенная человеком, уходит сама (`letters/autosend.py`): рубильник, проход и пауза
#: между первыми письмами ящика.
AUTOSEND: bool = _s.autosend
AUTOSEND_PASS_SEC: int = _s.autosend_pass_sec
AUTOSEND_GAP_MIN: int = _s.autosend_gap_min


def _weekdays(text: str) -> frozenset[int]:
    """«1-5» или «1,3,5» (1 — понедельник) → дни недели с нуля, как `date.weekday()`."""
    refusal = f"OUTREACH_AUTOSEND_DAYS «{text}»: дни — числа 1…7, например «1-5»"
    found: set[int] = set()
    for part in filter(None, (piece.strip() for piece in text.split(","))):
        first, _, last = part.partition("-")
        if not (first.isdigit() and (last or first).isdigit()):
            raise ValueError(refusal)
        found |= set(range(int(first) - 1, int(last or first)))
    if not found or not found <= set(range(7)):
        raise ValueError(refusal)
    return frozenset(found)


def _clock_span(text: str) -> tuple[time, time]:
    """«09:00-18:00» (час и одной цифрой) → открытие и закрытие окна; закрытие позже открытия."""
    refusal = f"OUTREACH_AUTOSEND_HOURS «{text}»: часы — «09:00-18:00», закрытие позже открытия"
    try:
        opens, closes = (time.fromisoformat(edge.strip().zfill(5)) for edge in text.split("-"))
    except ValueError as exc:
        raise ValueError(refusal) from exc
    if opens >= closes:
        raise ValueError(refusal)
    return opens, closes


def _zone(name: str) -> str:
    """Запасной пояс: имя из базы поясов, иначе окна не посчитать ни одному письму."""
    try:
        ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"OUTREACH_AUTOSEND_ZONE «{name}»: пояс базы IANA, например «Europe/Berlin»"
        ) from exc
    return name.strip()


#: Окно получателя у прохода и запасной пояс (`letters/autosend_window.py`): разбор при старте —
#: опечатка в `.env` не ждёт первого прохода.
AUTOSEND_DAYS: frozenset[int] = _weekdays(_s.autosend_days)
AUTOSEND_OPENS, AUTOSEND_CLOSES = _clock_span(_s.autosend_hours)
AUTOSEND_ZONE: str = _zone(_s.autosend_zone)


class _OwnAccount(DomainSettings):
    """Своя учётка почтовой платформы у направления — переменные с приставкой
    `OUTREACH_<ЭТАП>_`: `OUTREACH_SALES_SENDGRID_API_KEY`,
    `OUTREACH_SALES_EVENTS_PUBLIC_KEY`, `OUTREACH_SALES_ALLOWED_RECIPIENTS`.
    Не задано — `None`, и берётся общее."""

    sendgrid_api_key: str | None = None
    events_public_key: str | None = None
    allowed_recipients: str | None = None


@dataclass(frozen=True, slots=True)
class MailAccount:
    """Учётка почтовой платформы, через которую пишет направление (этап).

    У направления бывает своя: у «Продаж» — свой субаккаунт и свои домены,
    и письма продаж через наш ключ платформа не примет (домены отправителя
    подтверждены в их учётке). Чего своего нет — берётся общее: ключ, ключ
    подписи событий, предохранитель. Предохранитель так безопаснее всего:
    направление без своего списка пишет только туда же, куда и общее.
    """

    api_key: str
    events_public_key: str
    allowed_recipients: tuple[str, ...]
    #: Откуда взяты ключ и предохранитель — имена переменных для отказов:
    #: «не задан OUTREACH_SALES_SENDGRID_API_KEY» отправляет в нужную строку.
    key_setting: str = "OUTREACH_SENDGRID_API_KEY"
    allowlist_setting: str = "OUTREACH_ALLOWED_RECIPIENTS"
    #: Учётка собрана не до конца — транспорт с ней не собирается, и отказ
    #: говорит, какую строку дописать.
    refusal: str | None = None


def _recipients(raw: str) -> tuple[str, ...]:
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


def mail_account(stage: str | None = None) -> MailAccount:
    """Учётка направления. Без этапа или без своих настроек — общая.

    Читается при каждом вызове, а не один раз при запуске: общие значения
    берутся из констант модуля, и подмена их в тестах (и правка `.env` с
    перезапуском) видна сразу. Пробелы по краям ключей срезаются: хвостовой
    перевод строки из `.env` ломает заголовок запроса.
    """
    shared = MailAccount(
        api_key=SENDGRID_API_KEY,
        events_public_key=EVENTS_PUBLIC_KEY,
        allowed_recipients=ALLOWED_RECIPIENTS,
    )
    if not stage:
        return shared
    prefix = f"OUTREACH_{stage.upper()}_"
    own = _OwnAccount(_env_prefix=prefix)
    if own.sendgrid_api_key is None:
        return _on_shared_key(own, shared, prefix)
    return _own_account(own, shared, prefix)


def _on_shared_key(own: _OwnAccount, shared: MailAccount, prefix: str) -> MailAccount:
    """Своего ключа нет — письма этапа уходят общей учёткой и под общим списком."""
    return MailAccount(
        api_key=shared.api_key,
        events_public_key=_own_or(own.events_public_key, shared.events_public_key),
        allowed_recipients=(
            shared.allowed_recipients
            if own.allowed_recipients is None
            else _recipients(own.allowed_recipients)
        ),
        # Ключа нет ни своего, ни общего — назвать обе строки: этапу можно
        # дать свой ключ, а можно жить на общем.
        key_setting=f"{prefix}SENDGRID_API_KEY (или общий {shared.key_setting})",
        allowlist_setting=(
            shared.allowlist_setting
            if own.allowed_recipients is None
            else f"{prefix}ALLOWED_RECIPIENTS"
        ),
    )


def _own_account(own: _OwnAccount, shared: MailAccount, prefix: str) -> MailAccount:
    """Своя учётка — и предохранитель только свой (ревью «Продаж» 05.10.2026).

    Общий список снимают по своим причинам — когда доноры начнут писать по-
    настоящему, — и направление со своим ключом молча осталось бы без
    защиты. Не задан свой список — отказ собрать транспорт, а не общий.
    """
    allowlist = f"{prefix}ALLOWED_RECIPIENTS"
    return MailAccount(
        api_key=(own.sendgrid_api_key or "").strip(),
        events_public_key=_own_or(own.events_public_key, shared.events_public_key),
        allowed_recipients=_recipients(own.allowed_recipients or ""),
        key_setting=f"{prefix}SENDGRID_API_KEY",
        allowlist_setting=allowlist,
        refusal=(
            None
            if own.allowed_recipients is not None
            else (
                f"{allowlist} не задан: у направления своя учётка платформы, и "
                "предохранитель у неё свой — впишите свои адреса или оставьте "
                "строку пустой (без предохранителя)"
            )
        ),
    )


def _own_or(own: str | None, shared: str) -> str:
    return shared if own is None else own.strip()


class _Directions(DomainSettings):
    """Дневной лимит направления — первых писем в сутки со всех ящиков этапа
    (Ф4, 4.5a). Не задан — у направления своего лимита нет, как было всегда."""

    donors: int | None = Field(default=None, validation_alias="OUTREACH_DONORS_DAILY_LIMIT")
    advertisers: int | None = Field(
        default=None, validation_alias="OUTREACH_ADVERTISERS_DAILY_LIMIT"
    )
    sales: int | None = Field(default=None, ge=0, validation_alias="OUTREACH_SALES_DAILY_LIMIT")

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value


#: Лимит направления по этапу (`stage.value`); разбирается при старте. Лимит продаж с опечаткой
#: (`-5`, `10k`, `abc`) не роняет импорт — продажам ноль первых писем и громкая строка журнала
#: (`_base.spared`): конфиг почты грузят все процессы (ревью стыков 12.10.2026). Доноры и
#: рекламодатели — как были: их опечатка по-прежнему останавливает старт.
_directions, _unread = spared(
    _Directions,
    {
        "OUTREACH_SALES_DAILY_LIMIT": Fallback(
            0,
            wants="целое число не меньше нуля или пусто",
            means="0 — первых писем продаж в сутки ноль, пока её не поправят",
        )
    },
)
DIRECTION_LIMITS: dict[str, int | None] = _directions.model_dump()
#: Лимиты направлений, чья настройка не прочиталась (имя переменной): лимит такого направления —
#: ноль, и отказ отправки с экраном «Домены рассылки» называют настройку (`direction_unread`).
#: «0 из 0 первых писем» опечатку не выдаёт: читается как выбранный лимит (ревью продаж 13.10.2026).
UNREAD_LIMITS: frozenset[str] = frozenset(_unread)


def direction_limit(stage: str) -> int | None:
    """Дневной лимит направления `stage`. `None` — своего лимита нет."""
    return DIRECTION_LIMITS.get(stage)


def direction_unread(stage: str) -> str | None:
    """Имя переменной лимита направления `stage`, если она не прочиталась (`UNREAD_LIMITS`);
    `None` — прочиталась или такого направления нет. Имя — у поля `_Directions`: второй список
    имён разошёлся бы с ним при первой правке."""
    field = _Directions.model_fields.get(stage)
    name = None if field is None else field.validation_alias
    return name if isinstance(name, str) and name in UNREAD_LIMITS else None


def events_public_keys(stages: Iterable[str]) -> tuple[str, ...]:
    """Ключи подписи событий: общий и свои у направлений — без пустых и повторов.

    События каждой учётки подписаны её ключом, а адрес вебхука один: событие
    принимается, если сошлось с любым из них.
    """
    keys = [mail_account().events_public_key, *(mail_account(s).events_public_key for s in stages)]
    return tuple(dict.fromkeys(key for key in keys if key))
