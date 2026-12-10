"""Модель: ключ, выбор модели и потолки.

**Генерация ключей идёт не на дешёвой модели, и это замерено, а не выбрано
по вкусу.** Слабые дают общие фразы вместо местных терминов: выдача
по ним ловит глобальные сайты, а наше правило региона их отсеивает —
и прогон приносит мало местных доноров. Наш замер на одном рынке:
четвёрка и мини-версия пятой дают либо примесь английского, либо шаблон
«новости в таком-то месте», который дедуп выбрасывает как почти
одинаковые фразы.

**Умолчания моделей — шестое семейство.** 11.12.2026 провайдер снимает
`gpt-5` и `gpt-5-mini`, и умолчание на них отказывало бы на каждом вызове
там, где строки `.env` нет: новая установка, разовый запуск. Ступени:
sol — сильная, terra — средняя, luna — дешёвая; ступень каждой строки —
по её замеру.

Дорого это не выходит: пул генерируется редко и кэшируется, а платится
потом за выдачу — она дороже генерации на порядки.

**Судья релевантности, наоборот, дешёвый.** Его работа — отбросить явно
выдуманное, а не придумать.
"""

from __future__ import annotations

from pydantic import Field, field_validator

from backend.config._base import DomainSettings, Fallback, spared


class _Llm(DomainSettings):
    api_key: str = Field(default="", validation_alias="LLM_API_KEY")
    # Тариф вызова у провайдера, когда вызов не назвал свой (`service_tier`; Flex продаж — свой).
    # Без него провайдер берёт тариф проекта по умолчанию, а у проекта ключа это Fast — заметно
    # дороже обычного (замер 17.11.2026: ответы gpt-5* — `priority`, GPT-6 — `fast`). Наши
    # вызовы фоновые, скорость Fast им не нужна. Пусто — не слать, как было до 17.11.
    service_tier: str = Field(default="default", validation_alias="LLM_SERVICE_TIER")
    # Модель генерации. Не дешёвая ступень: проверено замером.
    keygen_model: str = Field(default="gpt-6.1-terra", validation_alias="LLM_KEYGEN_MODEL")
    # Модель проверки набора. Здесь дешёвая уместна.
    judge_model: str = Field(default="gpt-6-luna", validation_alias="LLM_JUDGE_MODEL")
    # Модель уникализации письма. Слабая примешивает чужой язык и сваливается
    # в шаблон, а письмо, похожее на тысячу других, — это и есть то, от чего
    # уникализация защищает. Дешёвая ступень шестого семейства этим не грешит —
    # проверено замером переписанных писем.
    letters_model: str = Field(default="gpt-6-luna", validation_alias="LLM_LETTERS_MODEL")
    # Модели разбора цены из ответа донора (`features/replies/extract.py`) и переадресации лида
    # (`features/replies/redirect_ask.py`). Пусто — модель писем, как было: до этих строк одна
    # `LLM_LETTERS_MODEL` переключала и откатывала три функции разом, а замер у каждой свой.
    reply_parse_model: str = Field(default="", validation_alias="LLM_REPLY_PARSE_MODEL")
    redirect_model: str = Field(default="", validation_alias="LLM_REDIRECT_MODEL")
    # Модель вида ответа рекламодателя (`features/replies/advertiser_reply.py`): метка и строгая
    # форма, а не текст, — сразу шестое семейство, замер — на ответах людей рекламодателям.
    reply_kind_model: str = Field(default="gpt-6-luna", validation_alias="LLM_REPLY_KIND_MODEL")
    # Модель агента переписки: письмо живому собеседнику, и слабая модель
    # пишет его шаблонно и путает языки — поэтому средняя ступень, не дешёвая.
    agent_model: str = Field(default="gpt-6.1-terra", validation_alias="LLM_AGENT_MODEL")
    # Модель вида ответа лида продаж (`features/sales/reply_kind.py`): от вида
    # зависит, позвонят ли человеку и закроют ли его адрес, — сильная ступень.
    sales_classify_model: str = Field(
        default="gpt-6.1-sol", validation_alias="LLM_SALES_CLASSIFY_MODEL"
    )
    # Модели агента продаж (`features/sales/agent/`), по одной на вызов: черновик —
    # средняя ступень, письмо живому человеку, как у агента переписки; ситуация письма и
    # судья черновика — дешёвая: метка и строгая форма, а не текст. Меряет прогон на
    # накопленных ответах (`scripts/sales_replay.py`).
    sales_draft_model: str = Field(
        default="gpt-6.1-terra", validation_alias="LLM_SALES_DRAFT_MODEL"
    )
    sales_situation_model: str = Field(
        default="gpt-6-luna", validation_alias="LLM_SALES_SITUATION_MODEL"
    )
    sales_judge_model: str = Field(default="gpt-6-luna", validation_alias="LLM_SALES_JUDGE_MODEL")
    # Судья сегмента сбора базы продаж (`features/sales/segment_judge.py`): дешёвая, как
    # судья площадки, — прочитать текст сайта и назвать, подходит ли он под сегмент, и
    # процитировать. Точность меряет eval на наборе (`scripts/eval_sales_segment.py`).
    sales_segment_model: str = Field(
        default="gpt-6-luna", validation_alias="LLM_SALES_SEGMENT_MODEL"
    )
    # Судья рекламодателей (`features/crawl/judge*.py`): дешёвая, как судья площадки, — прочесть
    # абзац со ссылкой и главную домена, назвать факты и процитировать; совет ставит код. Точность
    # меряет eval на наборе (`scripts/eval_advertiser_judge.py`).
    advertiser_judge_model: str = Field(
        default="gpt-6-luna", validation_alias="LLM_ADVERTISER_JUDGE_MODEL"
    )
    # Второй круг судьи рекламодателей (`features/crawl/judge_second.py`): «не понять» первой модели
    # перепроверяет сильная ступень — тот же текст, та же подсказка и таблица правил; её исход
    # принимается в осторожном режиме (`judge_rules.SECOND_CAUTIOUS`). Пусто — второго круга нет.
    advertiser_judge_second_model: str = Field(
        default="gpt-6.1-sol", validation_alias="LLM_ADVERTISER_JUDGE_SECOND_MODEL"
    )
    # Тематика сайта (`features/topics/`): дешёвая, как у судьи площадки — выбрать тему
    # из списка по тексту сайта. Точность меряет eval на наборе (`scripts/eval_topic.py`).
    topic_model: str = Field(default="gpt-6-luna", validation_alias="LLM_TOPIC_MODEL")
    timeout_s: float = Field(default=180.0, validation_alias="LLM_TIMEOUT_S")
    # Фраз за один вызов. Больше — растёт доля почти одинаковых, а ответ
    # обрывается на середине токенного лимита.
    max_phrases_per_call: int = Field(default=120, validation_alias="LLM_MAX_PHRASES_PER_CALL")
    # Запас сверх нужного на угол: часть фраз отсеют гигиена и дедуп.
    angle_buffer: int = Field(default=10, validation_alias="LLM_ANGLE_BUFFER")
    # Раундов добора. Больше трёх обычно не даёт новых фраз, только счёт.
    backfill_rounds: int = Field(default=3, validation_alias="LLM_BACKFILL_ROUNDS")
    # Потолки расхода на модель, в токенах по журналу расхода; 0 — потолка нет.
    # У Ahrefs предел стоит давно, у модели не было: ошибка в промпте или
    # зацикленный повтор тратили бы без границы (BACKLOG 28.09, решение
    # Anthony 04.10.2026). За день — по всем операциям модели; за прогон —
    # по строкам журнала с номером прогона.
    daily_token_cap: int = Field(default=0, ge=0, validation_alias="LLM_DAILY_TOKEN_CAP")
    run_token_cap: int = Field(default=0, ge=0, validation_alias="LLM_RUN_TOKEN_CAP")
    # Свой дневной потолок черновиков агента переписки — внутри общего (проверяются
    # оба). Не задан — доля общего (`AGENT_CAP_SHARE`); 0 — своего потолка нет.
    agent_daily_token_cap: int | None = Field(
        default=None, ge=0, validation_alias="AGENT_DAILY_TOKEN_CAP"
    )
    # Свой дневной потолок вызовов модели продаж вне агента — вид ответа лида и сборка
    # писем очереди — тоже внутри общего. Не задан — доля общего (`SALES_CAP_SHARE`).
    sales_daily_token_cap: int | None = Field(
        default=None, ge=0, validation_alias="SALES_DAILY_TOKEN_CAP"
    )
    # Свой дневной потолок судьи рекламодателей (`crawl/judge_pass.py`) — внутри общего: проход
    # по тысяче спорных не выберет день разбору цен и письмам. 0 — своего потолка нет.
    advertiser_judge_daily_token_cap: int = Field(
        default=2_000_000, ge=0, validation_alias="ADVERTISER_JUDGE_DAILY_TOKEN_CAP"
    )

    @field_validator("agent_daily_token_cap", "sales_daily_token_cap", mode="before")
    @classmethod
    def _unset_if_empty(cls, value: object) -> object:
        """Пустое значение в `.env` — «не задан», а не ошибка разбора числа."""
        return None if value == "" else value


#: Потолок продаж с опечаткой (`-5`, `10k`, `abc`) не роняет импорт: конфиг модели грузят все
#: процессы, и вебхуки доноров, воркер, сторож и добивки падали бы по кругу (ревью стыков
#: 12.10.2026). Продажам тогда — ноль токенов (`UNREAD_CAPS`), остальное — как задано.
_s, _unread = spared(
    _Llm,
    {
        "SALES_DAILY_TOKEN_CAP": Fallback(
            None,
            wants="целое число не меньше нуля или пусто",
            means="ноль токенов продажам — вызовы модели продаж отказывают, пока её не поправят",
        ),
        "ADVERTISER_JUDGE_DAILY_TOKEN_CAP": Fallback(
            0,
            wants="целое число не меньше нуля",
            means="ноль токенов судье рекламодателей — проход отказывает, пока её не поправят",
        ),
    },
)

API_KEY: str = _s.api_key.strip()  # хвостовой пробел из .env ломает заголовок
SERVICE_TIER: str = _s.service_tier.strip()
# Имя модели — без хвостовых пробелов, как у остальных: «gpt-6.1-terra » провайдер не знает, и
# правка одной строки `.env` при смене модели отказывала бы на каждом вызове.
KEYGEN_MODEL: str = _s.keygen_model.strip()
JUDGE_MODEL: str = _s.judge_model.strip()
LETTERS_MODEL: str = _s.letters_model.strip()
#: Пусто — модель писем: её подставляет клиент в момент вызова (`ExtractClient`, `RedirectClient`),
#: а не импорт, — подмена модели писем в тесте или разовом запуске доезжает и до них.
REPLY_PARSE_MODEL: str = _s.reply_parse_model.strip()
REDIRECT_MODEL: str = _s.redirect_model.strip()
REPLY_KIND_MODEL: str = _s.reply_kind_model.strip()
AGENT_MODEL: str = _s.agent_model.strip()
SALES_CLASSIFY_MODEL: str = _s.sales_classify_model.strip()
SALES_DRAFT_MODEL: str = _s.sales_draft_model.strip()
SALES_SITUATION_MODEL: str = _s.sales_situation_model.strip()
SALES_JUDGE_MODEL: str = _s.sales_judge_model.strip()
SALES_SEGMENT_MODEL: str = _s.sales_segment_model.strip()
ADVERTISER_JUDGE_MODEL: str = _s.advertiser_judge_model.strip()
ADVERTISER_JUDGE_SECOND_MODEL: str = _s.advertiser_judge_second_model.strip()
TOPIC_MODEL: str = _s.topic_model.strip()
TIMEOUT_S: float = _s.timeout_s
MAX_PHRASES_PER_CALL: int = _s.max_phrases_per_call
ANGLE_BUFFER: int = _s.angle_buffer
BACKFILL_ROUNDS: int = _s.backfill_rounds
DAILY_TOKEN_CAP: int = _s.daily_token_cap
RUN_TOKEN_CAP: int = _s.run_token_cap
AGENT_DAILY_TOKEN_CAP: int | None = _s.agent_daily_token_cap
#: Доля общего дневного потолка у черновиков агента, когда свой не задан. Черновики
#: на сотни лидов иначе выбрали бы день целиком, и разбор ответов доноров, судья
#: прогона, письма и ключи встали бы до завтра; черновик же подождёт завтра или
#: кнопки «написать заново».
AGENT_CAP_SHARE = 0.3
SALES_DAILY_TOKEN_CAP: int | None = _s.sales_daily_token_cap
ADVERTISER_JUDGE_DAILY_TOKEN_CAP: int = _s.advertiser_judge_daily_token_cap
#: Свои потолки, чья настройка не прочиталась (имя переменной): потолок такой части — ноль, её
#: вызовы модели отказывают (`usage.ensure_llm_within_cap`). Само значение тогда — «не задан».
UNREAD_CAPS: frozenset[str] = frozenset(_unread)
#: Доля общего дневного потолка у вызовов модели продаж вне агента, когда свой не
#: задан. Ответы лидов и сборка писем на сотни лидов выбрали бы день целиком, и разбор
#: цен доноров встал бы до завтра (решение Anthony 08.10.2026). Вместе с долей
#: черновиков — половина общего; вторая половина — разбору цен, судье, письмам и ключам.
SALES_CAP_SHARE = 0.2
