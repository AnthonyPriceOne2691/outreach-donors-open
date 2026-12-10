"""Один запрос к модели и разбор её отказов.

Здесь нет ни одного решения про то, что просить, — только про то, как пережить ответ. Вынесено
из генерации ключей, когда та же работа понадобилась уникализации письма: два экземпляра разбора
отказов разъезжаются на первой же правке, и тише всех расходится тот, который реже вызывают.

**Отказ не рушит вызывающего.** Возвращается `Refusal`, а решение
о повторе принимает вызывающий: у пула ключей и у одного письма оно разное.

**Причина едет вместе со значением, а не только в лог.** Раньше здесь возвращался голый `None`,
и по нему нельзя было отличить протухший ключ от честно пустого ответа. Генерация ключей на этом
и погорела: `None` превращался в `[]`, добор крутил углы вхолостую и записывал в отчёт «модель
исчерпала уникальные фразы» — называл неработающий ключ исчерпанной фантазией. Лог был полон,
но читают отчёт.

**Нет кредитов — свой вид отказа, без повторов** (слово владельца 20.10.2026). У OpenAI 429 —
и частота, и пустой счёт; различает их только тело: признак или слова (`no_credits`). Пустой счёт
повторялся как частота, а прогон с ним стартовал, покупал выдачу и уводил сайты «на проверку: сбой».
Теперь прогон до первой траты спрашивает модель (`probe`, `unready`): любой отказ — прогон не
начинается, причина — словами оператору (`words_of`). Остаток счёта обычным ключом не узнать.

**Вызов, который мог дойти, не повторяется вслепую и не бесплатен** (слово владельца 28.11.2026).
Таймаут чтения, обрыв посреди ответа и 5xx посредника случаются, когда запрос уже дошёл: провайдер
мог досчитать ответ и взять деньги. До этого дня такой вызов повторялся до трёх раз, и ни одна
попытка без ответа не оставляла в расходе ничего. Теперь повтор — только когда соединения не было
или провайдер заведомо не начинал работу (429 частоты, 503 перегрузки: `_passes`); а до каждого
вызова в расход пишется резерв худшего случая (`worst_tokens`, `llm_spend`): ответ пришёл — резерв
становится счётом (`tokens_of`, 30.11.2026: счёт пишет сам вызов, а не вызывающий), отказ заведомо
бесплатен (`paid`) — снимается, иначе остаётся оценкой. Решать, звать ли модель ещё раз, остаётся
вызывающему, и следующий вызов посчитается так же. У каждого вызова своя метка
(`X-Client-Request-Id`): по ней провайдер найдёт вызов, ответ которого потерян.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from typing import Any

import httpx

from backend.config import llm as llm_cfg
from backend.shared import llm_marks, llm_spend
from backend.shared.llm_refusal import (
    KEY_STATUSES,
    KEY_WORDS,
    NO_CREDITS_MARKS,
    NO_CREDITS_WORDS,
    OUTPUT_LIMIT_MARK,
    PERMANENT_STATUSES,
    REGION_MARK,
    SILENT_WORDS,
    Refusal,
    RefusalKind,
    marks_of,
    message_of,
    no_credits,
    out_of_room,
    paid,
    unreached,
    unusable_key,
    words_of,
)
from backend.shared.net.retry import (
    MAX_DELAY_SEC,
    unpaid,
    unsent,
    unstarted,
    with_retries,
)

logger = logging.getLogger(__name__)

#: Разбор отказов живёт в `llm_refusal.py`; его имена — и отсюда, как до переезда (28.11.2026).
__all__ = [
    "KEY_STATUSES",
    "KEY_WORDS",
    "NO_CREDITS_MARKS",
    "NO_CREDITS_WORDS",
    "OUTPUT_LIMIT_MARK",
    "PERMANENT_STATUSES",
    "REGION_MARK",
    "SILENT_WORDS",
    "Refusal",
    "RefusalKind",
    "no_credits",
    "words_of",
]

#: Сколько раз пробуем один вызов модели. Повторяется только то, что точно не оплачено:
#: соединения не было (`net.retry.unpaid`) или провайдер не начинал работу (`_passes`).
#: Ответ, потерянный после отправки, не повторяется: запрос мог дойти и быть оплачен.
ATTEMPTS = 3

#: Метка вызова (`X-Client-Request-Id`): по ней провайдер найдёт вызов, ответ которого потерян.
#: Только ASCII и не длиннее 512 знаков — иначе отказ 400.
CALL_ID_PREFIX = "od-"
CALL_ID_HEADER = "X-Client-Request-Id"
#: Запас срока резерва сверх попыток и пауз (`deadline_sec`): сторож не должен опередить расчёт.
HOLD_MARGIN_SEC = 120.0

API_URL = "https://api.openai.com/v1/chat/completions"

#: Шестое семейство — замена пятого: 11.12.2026 провайдер снимает `gpt-5` и `gpt-5-mini`.
GPT6_PREFIX = "gpt-6"
#: Семейства, которые считают токены рассуждений отдельно и не принимают
#: температуру. Перепутать нельзя: провайдер отвечает отказом, а не догадкой.
#: Шестое — тоже: потолок только `max_completion_tokens`, температуру sol не принимает
#: вовсе, terra и luna — при любом усилии, кроме `none` (документация провайдера,
#: сверено 17.11.2026). Без префикса `gpt-6.1-…` ушла бы в обычную ветку — `max_tokens`
#: и `temperature` на каждом вызове.
REASONING_PREFIXES = ("gpt-5", GPT6_PREFIX, "o1", "o3", "o4")


def is_reasoning(model: str) -> bool:
    return model.startswith(REASONING_PREFIXES)


#: Ступени усилия рассуждения снизу вверх — шкала общая, семейство принимает её часть.
EFFORT_SCALE = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: Ступени шестого семейства (документация провайдера, сверено 17.11.2026): `minimal` нет ни у
#: одной модели, `none` нет у sol. Ступень, которой у модели нет, — отказ 400 на каждом вызове.
#: Живой прогон того же дня: `low` и `medium` приняли все три модели.
GPT6_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
GPT6_SOL_EFFORTS = GPT6_EFFORTS - {"none"}


def reasoning_effort(model: str, wanted: str) -> str:
    """Усилие, которое модель примет: ступени, которой у семейства нет, — ближайшая выше.

    Что просить, решает вызывающий (ключам и письму — `minimal`: нужен ответ, а не размышление);
    здесь — только чем просьба становится у семейства без такой ступени. Пятое семейство и прочие —
    как просили: тело их запроса не меняется ни на байт. Шестое: `minimal` → `low` (совет
    провайдера: «If your existing request uses `minimal`, start with `low`»), у sol и `none` →
    `low`. Вверх, а не вниз: ниже `minimal` только «без рассуждения», а у sol ниже нет ничего.
    Ступень не со шкалы — как есть: опечатку в `.env` назовёт отказ провайдера, а не догадка здесь.
    """
    if not model.startswith(GPT6_PREFIX) or wanted not in EFFORT_SCALE:
        return wanted
    steps = GPT6_SOL_EFFORTS if "sol" in model.split("-") else GPT6_EFFORTS
    return next(step for step in EFFORT_SCALE[EFFORT_SCALE.index(wanted) :] if step in steps)


class ModelClient:
    """Каркас клиента одного вида вызовов модели: модель, ключ и HTTP-клиент.

    Общий у уникализации письма, разбора ответа и агента переписки: три копии одного
    конструктора разъехались бы на первой правке — откуда ключ, чей HTTP-клиент закрывать.
    Свой клиент закрывается, данный снаружи — нет: его закрывает тот, кто дал.
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self._model = model or self._default_model()
        self._api_key = api_key if api_key is not None else llm_cfg.API_KEY
        self._own_client = client is None
        self._http = client or httpx.AsyncClient(timeout=llm_cfg.TIMEOUT_S)

    def _default_model(self) -> str:
        """Модель вида вызовов, если её не назвали явно (`config/llm.py`)."""
        return llm_cfg.LETTERS_MODEL

    @property
    def model(self) -> str:
        return self._model

    async def aclose(self) -> None:
        if self._own_client:
            await self._http.aclose()


def _passes(response: httpx.Response) -> bool:
    """Повторять ли ответ модели: провайдер работу не начинал (`net.retry.unstarted` — частота и
    перегрузка), и это не «нет кредитов» — повтор пустого счёта втрое дольше ведёт к тому же
    отказу. 500, 502 и 504 не повторяются: запрос мог дойти до модели (шапка модуля)."""
    return unstarted(response) and not no_credits(response)


def tiered(payload: dict[str, Any]) -> dict[str, Any]:
    """Тело запроса с тарифом вызова (`LLM_SERVICE_TIER`), если вызов не назвал свой.

    Без `service_tier` провайдер берёт тариф проекта по умолчанию — у проекта ключа это Fast,
    дороже обычного (17.11.2026). Тариф, названный вызовом (Flex судьи продаж), — его;
    пустая настройка — тело как есть."""
    if not llm_cfg.SERVICE_TIER or "service_tier" in payload:
        return payload
    return {**payload, "service_tier": llm_cfg.SERVICE_TIER}


async def post_chat(
    http: httpx.AsyncClient,
    *,
    api_key: str,
    payload: dict[str, Any],
    topic: str,
    operation: str,
) -> dict[str, Any] | Refusal:
    """Запрос к модели. `Refusal` — не получилось, и он говорит почему.

    `operation` — операция расхода вызывающего (`core/usage.OPERATION_PROVIDERS`): ей пишется
    резерв, и по ней резерв видит лимит своей части потолка. Обязательна: место вызова без
    операции не соберётся, и резерв не уйдёт в чужую часть. Прогон и этап — из области вызова
    (`llm_spend.scope`). До вызова — резерв худшего случая (`llm_spend.reserve`); не записан —
    вызова нет, отказ `LEDGER`; не помещается в потолок — `LlmCapExceededError` ядра исключением.
    После — расчёт: ответ пришёл — резерв становится счётом (`tokens_of`), отказ заведомо
    бесплатен — снимается, иначе остаётся оценкой (`paid`).

    Исход — в общий след (`llm_marks`): сторож модели живёт в другом процессе (23.11.2026).
    Частота — не в след: 429 без «нет кредитов» проходит сам."""
    model = str(payload.get("model") or "")
    refusal = unusable_key(api_key, topic)
    if refusal is not None:
        await _trace(model, refusal)
        return refusal
    area = llm_spend.current()
    hold = llm_spend.Hold(
        call_id=f"{CALL_ID_PREFIX}{uuid.uuid4().hex}",
        model=model,
        operation=operation,
        tokens=worst_tokens(payload),
        topic=topic,
        deadline_sec=deadline_sec(http),
        run_id=area.run_id,
        stage=area.stage,
    )
    ticket = await llm_spend.reserve(hold)
    if ticket.hold_id is None:
        return Refusal(RefusalKind.LEDGER, ticket.why, permanent=ticket.permanent)

    answer = await _chat(http, api_key=api_key, payload=payload, topic=topic, call_id=hold.call_id)
    if not isinstance(answer, Refusal):
        await llm_spend.fact(ticket, tokens_of(answer))
    elif paid(answer):
        await llm_spend.keep(ticket)
        answer = replace(answer, tokens=hold.tokens)
        logger.warning(
            "%s: модель могла взять деньги без счёта (%s) — в расходе оценка %s токенов",
            topic,
            answer,
            hold.tokens,
            extra={"call_id": hold.call_id, "operation": operation},
        )
    else:
        await llm_spend.release(ticket)
    await _trace(model, answer)
    return answer


async def _trace(model: str, answer: dict[str, Any] | Refusal) -> None:
    """Исход вызова — в след сторожа модели (`llm_marks`); 429 без «нет кредитов» — не в след."""
    if not isinstance(answer, Refusal):
        await llm_marks.answered(model)
    elif answer.no_credits:
        await llm_marks.broke(model, answer.detail)
    elif answer.status != 429:
        await llm_marks.refused(model, answer.detail)


async def _chat(
    http: httpx.AsyncClient,
    *,
    api_key: str,
    payload: dict[str, Any],
    topic: str,
    call_id: str,
) -> dict[str, Any] | Refusal:
    """Запрос и разбор отказа — без следа и расчёта: их пишет `post_chat`. Метка вызова
    (`CALL_ID_HEADER`) — одна на все попытки: провайдер видит повторы одного вызова."""
    # Повторы общие на все внешние сервисы: до них один обрыв связи означал письмо, оставшееся
    # шаблонным, или неразобранный ответ — и оба выглядели как «модель отказала».
    try:
        response = await with_retries(
            lambda: http.post(
                API_URL,
                headers={"Authorization": f"Bearer {api_key}", CALL_ID_HEADER: call_id},
                json=tiered(payload),
            ),
            attempts=ATTEMPTS,
            topic=topic,
            retry_when=_passes,
            retry_error=unpaid,
        )
    except httpx.HTTPError as exc:
        refusal = unreached(exc)
        if unsent(exc):
            logger.error("%s: %s", topic, refusal)  # noqa: TRY400 — в трассировке был бы ключ
        else:
            logger.exception("%s: %s", topic, refusal, extra={"call_id": call_id})
        return refusal

    if response.status_code >= 400:
        # Отказ называется целиком: «плохой запрос» без текста провайдера отлаживается вслепую.
        # Сырое тело — JSON и в ноте оператору обрывается на первой скобке; внятная фраза
        # провайдера — в `error.message`, и она прямо говорит, что чинить.
        detail = f"HTTP {response.status_code}: {message_of(response)}"
        marks = marks_of(response)  # в журнал: по ним видно, чем провайдер назвал отказ
        logger.error("%s: модель отказала (%s)", topic, detail, extra={"marks": sorted(marks)})
        broke = no_credits(response)
        return Refusal(
            RefusalKind.NO_CREDITS if broke else RefusalKind.REFUSED,
            detail,
            permanent=broke or response.status_code in PERMANENT_STATUSES,
            status=response.status_code,
            marks=marks,
        )

    try:
        body = response.json()
    except ValueError:
        logger.exception("%s: ответ модели не разобран как JSON", topic)
        return Refusal(RefusalKind.FORMAT, "ответ не разобран как JSON", permanent=False)

    if not isinstance(body, dict):
        logger.error("%s: ждали объект, пришло %s", topic, type(body).__name__)
        return Refusal(
            RefusalKind.FORMAT, f"ждали объект, пришло {type(body).__name__}", permanent=False
        )
    return body


def content_of(body: dict[str, Any], *, topic: str) -> str:
    """Текст ответа из первой альтернативы. Пусто — значит, разбирать нечего."""
    choices = body.get("choices") or []
    if not choices:
        logger.error("%s: модель вернула ответ без вариантов", topic)
        return ""
    return str(((choices[0] or {}).get("message") or {}).get("content") or "")


#: Ввод и вывод — в ответе без итога: у OpenAI `prompt`/`completion`, у прочих `input`/`output`.
TOKEN_PAIRS = (("prompt_tokens", "completion_tokens"), ("input_tokens", "output_tokens"))


def tokens_of(body: dict[str, Any]) -> int:
    """Сколько токенов стоил вызов. Единственный честный измеритель расхода: им счёт вызова
    пишет `post_chat`. **Без итога — суммой, а не нулём** (19.10.2026): ответ без
    `usage.total_tokens` шёл мимо потолка модели. Итога нет — сумма ввода и вывода; нет и её —
    ноль, но строкой в журнал: неизмеренный вызов виден. Значение не числом (строка, `True`,
    отрицательное) — как не названное: `int()` от него ронял бы удачный ответ модели."""
    usage = body.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    total = token_count(usage.get("total_tokens"))
    if total:
        return total
    for pair in TOKEN_PAIRS:
        counted = sum(token_count(usage.get(name)) for name in pair)
        if counted:
            return counted
    logger.warning(
        "модель: в ответе нет расхода токенов — вызов посчитан бесплатным",
        extra={"usage_fields": sorted(usage)},
    )
    return 0


def token_count(value: object) -> int:
    """Токены из поля `usage`: целое не меньше нуля, а прочее — ноль, как не названное.
    Одно правило на весь расход: им же считается кэш подсказки (`llm_cache`)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


#: Потолок вывода, если вызов его не назвал (`worst_tokens`): худший случай — самый длинный
#: ответ модели семейства. Все вызовы сервиса свой потолок называют; это запас на новый.
UNCAPPED_OUTPUT_TOKENS = 128_000
#: Служебные токены вызова сверх тела: разметка сообщений и начало ответа у провайдера.
CALL_OVERHEAD_TOKENS = 64


def worst_tokens(payload: dict[str, Any]) -> int:
    """Цена вызова без счёта — худший случай в токенах (слово владельца 28.11.2026: верхняя
    граница, а не догадка): ею пишется резерв до вызова (`post_chat`).

    Ввод — байты тела, которое уходит в сеть (тот же сборщик, что у `http.post`): токен не короче
    байта, а тело несёт весь ввод — сообщения, схему ответа, тариф — и сверху разметку JSON, которой
    в счёте нет; плюс служебные токены вызова (`CALL_OVERHEAD_TOKENS`). Вывод — потолок вывода,
    который назвал сам вызов (`max_completion_tokens`, у прочих моделей `max_tokens`; у модели с
    рассуждением в него входит и рассуждение), на число вариантов ответа (`n`); не назвал —
    `UNCAPPED_OUTPUT_TOKENS`. Ввод так завышается в 3–5 раз: оценка — граница сверху, а не прогноз
    счёта. Граница держится, пока ввод идёт текстом: вложение ссылкой (картинка, файл, прежний
    ответ) стоит больше своих байт — его в запросах сервиса нет, и тест-ловушка
    (`test_model_lost_answer`) упадёт, когда оно появится."""
    body = httpx.Request("POST", API_URL, json=tiered(payload)).content
    cap = token_count(payload.get("max_completion_tokens")) or token_count(
        payload.get("max_tokens")
    )
    choices = token_count(payload.get("n")) or 1
    return len(body) + CALL_OVERHEAD_TOKENS + (cap or UNCAPPED_OUTPUT_TOKENS) * choices


def deadline_sec(http: httpx.AsyncClient) -> float:
    """Срок резерва (`llm_spend.Hold`): все попытки до конца своих сроков, паузы между ними
    и запас (`HOLD_MARGIN_SEC`). Позже резерв закрыт уже не будет — процесс упал посреди вызова или
    не записал расчёт, — и сторож переводит его в оценку. Срок попытки — сумма сроков клиента
    (соединение, запись, чтение, пул); клиент без сроков — по четыре `LLM_TIMEOUT_S`."""
    timeout = getattr(http, "timeout", None)
    parts = (
        (timeout.connect, timeout.write, timeout.read, timeout.pool)
        if isinstance(timeout, httpx.Timeout)
        else ()
    )
    attempt = sum(part for part in parts if part) or 4 * llm_cfg.TIMEOUT_S
    pauses = (ATTEMPTS - 1) * (MAX_DELAY_SEC + 0.5)
    return ATTEMPTS * attempt + pauses + HOLD_MARGIN_SEC


# --- проверка модели до прогона -------------------------------------------------------------------

#: Потолок вывода проверки. У модели с рассуждением он вмещает и рассуждение, и 64 не хватало:
#: gpt-5-mini с усилием `low` не успевала ответить, и OpenAI отвечал не обрезанным 200, а отказом
#: 400 «Could not finish the message because max_tokens or model output limit was reached» — смета
#: закрывала запуск при живых ключе и счёте (прод 21.10.2026). С запасом: модель останавливается,
#: ответив «ok», а не по потолку, — платится то, что она потратила.
PROBE_TOKENS_REASONING = 1024
PROBE_TOKENS_PLAIN = 8
#: Усилие рассуждения проверки — нижнее из тех, что принимает любая модель с рассуждением: `minimal`
#: знает только пятое семейство, и отказ 400 у другой закрыл бы запуск исправной модели.
PROBE_EFFORT = "low"
#: Срок попытки: проверку ждёт запрос экрана, а не задача (`LLM_TIMEOUT_S` — минуты).
PROBE_TIMEOUT_S = 20.0
PROBE_TOPIC = "проверка модели до прогона"
#: Операция расхода проверки (`core/usage`): резерв и счёт пишет сам вызов (`post_chat`).
PROBE_OPERATION = "model_probe"


class ModelUnreadyError(RuntimeError):
    """Модель прогона не ответила проверке (`ensure_model`): словами `words_of`. Повтор задачи
    не поможет — пополнить счёт или поправить ключ может только человек
    (`runs/failures.is_permanent`)."""

    permanent = True


def probe_payload(model: str) -> dict[str, Any]:
    """Тело проверки: слово в ответ, потолок вывода — по семейству модели."""
    limits: dict[str, Any] = (
        {
            "max_completion_tokens": PROBE_TOKENS_REASONING,
            "reasoning_effort": reasoning_effort(model, PROBE_EFFORT),
        }
        if is_reasoning(model)
        else {"max_tokens": PROBE_TOKENS_PLAIN}
    )
    return {"model": model, "messages": [{"role": "user", "content": "Ответь: ok"}], **limits}


async def probe(http: httpx.AsyncClient, *, api_key: str, model: str) -> Refusal | None:
    """Жива ли модель: крошечный вызов той же модели тем же ключом — через `post_chat`, с его
    повторами (один обрыв связи запуск не закрывает) и разбором отказов. `None` — модель ответила:
    любой ответ 200, пустой и обрезанный потолком тоже, и отказ «упёрлась в потолок вывода»
    (`OUTPUT_LIMIT_MARK`); `Refusal` — что не так."""
    answer = await post_chat(
        http,
        api_key=api_key,
        payload=probe_payload(model),
        topic=PROBE_TOPIC,
        operation=PROBE_OPERATION,
    )
    if isinstance(answer, Refusal):
        if not out_of_room(answer):
            return answer
        logger.info("%s: %s отвечала до потолка вывода — ключ и счёт живы", PROBE_TOPIC, model)
        return None
    logger.info("%s: %s ответила", PROBE_TOPIC, model, extra={"tokens": tokens_of(answer)})
    return None


def probe_client() -> httpx.AsyncClient:
    """Клиент проверки — свой, со сроком `PROBE_TIMEOUT_S`; тест подставляет транспорт здесь."""
    return httpx.AsyncClient(timeout=PROBE_TIMEOUT_S)


async def unready(*models: str) -> str | None:
    """Почему прогону, который позовёт эти модели, не начинать — словами (`words_of`; нет места в
    потолке — его словами); `None` — все ответили проверке (`probe`) или моделей нет. Модель — раз."""
    if not models:
        return None
    async with probe_client() as http:
        for model in dict.fromkeys(models):
            try:
                refusal = await probe(http, api_key=llm_cfg.API_KEY, model=model)
            except llm_spend.RefusedError as exc:  # проверке нет места в потолке — прогону тоже
                logger.warning("%s: %s", PROBE_TOPIC, exc, extra={"model": model})
                return str(exc)
            if refusal is not None:
                return words_of(refusal)
    return None


async def ensure_model(*models: str) -> None:
    """Перед первой тратой задачи прогона: модель не ответила — `ModelUnreadyError` словами."""
    words = await unready(*models)
    if words is not None:
        raise ModelUnreadyError(words)
