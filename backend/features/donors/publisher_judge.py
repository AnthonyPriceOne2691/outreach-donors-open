"""Площадка или бренд: судья по тексту выдачи.

**Вердикт по порогам не может ответить на этот вопрос.** DR, трафик, ключи
и гео у букмекера отличные — по построению. Замер 22.09 на нише ставок:
заметная часть годных доноров оказалась самими букмекерами. Цена двойная:
юниты за метрики невозможного донора и репутация отправителя на письме
бренду с предложением купить у него же размещение.

**Различается не «бренд против не-бренда», а способ заработка:** продаёт
своё или пишет про чужое. Первое зависит от ниши, второе — нет, поэтому
списками брендов это не закрывается, а судится по тексту, который сайт сам
о себе написал.

**Текст берётся из выдачи, а не с сайта.** Заметная часть доменов не отдаёт
страницу вовсе — закрываются в основном крупные бренды, то есть ровно те,
кого важнее всего опознать. Сниппет приходит из индекса поиска, есть и
у них, и уже оплачен вместе с выдачей.

**Цитата обязательна.** Модель возвращает дословный кусок исходного текста,
и он проверяется вхождением. Не нашлось — вердикт понижается до «посмотри»,
а не принимается на веру: это тот же приём, что у разбора ответов, где
названное число обязано встречаться в письме.

**Отказ модели не отбрасывает домен.** Сбой, пустой ответ, нечитаемый
формат — всё это «посмотри», а не «не подходит»: хоронить домен за то, что
у нас не сработала модель, дороже, чем показать его человеку. Но если
модель не ответила вовсе (`Judgement.unanswered`), это «посмотри» — не
вердикт: на домен оно не ложится, и в следующий раз домен судится снова.
У ключа нет кредитов (`Judgement.no_credits`) — проход дальше модель не зовёт
(`judging.judge_candidates`, слово владельца 20.10.2026).

**Граница, найденная дымовым прогоном 23.09.** Сайт, который и публикует,
и торгует своим (например, сайт пекарни: рецепты плюс собственный магазин
муки), по букве правила получает `sells_own`: главная страница говорит
«купи у нас». Для линкбилдинга это, скорее всего, ошибка — статьи там
принимают. Отсюда два следствия: судить надо по СНИППЕТУ СТАТЬИ из выдачи,
а не по заглавной странице магазина, и такие случаи обязаны доезжать до
человека, а не резаться молча. Оба уже соблюдены: текст берётся из выдачи,
а включать судью в `enforce` до замера нельзя.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx

from backend.config import judge as cfg
from backend.config import llm as llm_cfg
from backend.features.donors.home_signals import HomeSignals, looks_denied
from backend.shared.llm import (
    Refusal,
    content_of,
    is_reasoning,
    post_chat,
    reasoning_effort,
    tokens_of,
)

logger = logging.getLogger(__name__)

#: Тема для логов: по ней видно, что именно осталось несделанным.
TOPIC = "судья площадки"
#: Операция расхода вызова (судья площадки, `runs/judge_stage.JUDGE_OPERATION`): ей пишется резерв до вызова (`llm.post_chat`).
OPERATION = "site_judge"


class Intent(StrEnum):
    """Способ заработка сайта — то, что спрашивается у модели."""

    SELLS_PLACEMENT = "sells_placement"  # продаёт статьи и ссылки У СЕБЯ — донор
    LINK_VENDOR = "link_vendor"  # продаёт размещение на ЧУЖИХ сайтах — посредник
    SELLS_OWN = "sells_own"  # у себя покупают, бронируют, вносят депозит
    REFERS_OUT = "refers_out"  # обозревает чужих и уводит к ним
    EDITORIAL_ADS = "editorial_ads"  # публикует статьи, живёт с рекламы
    NON_COMMERCIAL = "non_commercial"  # по уставу не продаёт ни рекламы, ни места
    NONE = "none"  # форум, личная страница, справочник без рекламы
    UNKNOWN = "unknown"  # судить было не по чему


class Recommendation(StrEnum):
    """Что судья советует сделать. Полос три, и средняя — не вежливость:
    спорное и безданное обязаны попадать к человеку, а не в отказ."""

    ACCEPT = "accept"
    REVIEW = "review"
    REJECT = "reject"


class Decider(StrEnum):
    """Кто вынес вердикт. Точность считается по каждому отдельно.

    Без этой отметки у замера одно число на всех, и не видно, какой слой
    ошибается: правило, которому можно верить без взгляда человека, или
    модель, которой нельзя.
    """

    RULE = "rule"  # денилист или модель, подтверждённая структурой главной
    MODEL = "model"  # модель по выдаче, главная не спорила или не открылась
    ARBITER = "arbiter"  # выдача и главная спорили, решала модель по обеим


#: Намерение → совет. Площадка отсылает наружу или живёт с рекламы;
#: всё остальное — либо продаёт себя, либо не площадка вовсе.
ADVICE: dict[Intent, Recommendation] = {
    # Продажа размещения у себя — ровно то, что ищем, и она сильнее всего
    # остального, что сайт продаёт. В одном из прогонов сайт писал «paid
    # guest post publishing», а отрезан был за `/pricing` своего сервиса.
    Intent.SELLS_PLACEMENT: Recommendation.ACCEPT,
    # Посредник: статья уйдёт не к нему, а цену он перепродаёт с наценкой.
    Intent.LINK_VENDOR: Recommendation.REJECT,
    Intent.REFERS_OUT: Recommendation.ACCEPT,
    Intent.EDITORIAL_ADS: Recommendation.ACCEPT,
    Intent.SELLS_OWN: Recommendation.REJECT,
    # ⚠ «Посмотри», а не отказ. Госорган и общественный вещатель пишут
    # статьи и по тексту неотличимы от издания; различает их только знание
    # модели о том, кто это. Резать по одному знанию нельзя — разметки
    # такие сайты не несут (замер 23.09: ни у одного), подтвердить
    # нечем, и ошибка стоила бы годного донора.
    Intent.NON_COMMERCIAL: Recommendation.REVIEW,
    Intent.NONE: Recommendation.REJECT,
    Intent.UNKNOWN: Recommendation.REVIEW,
}

#: Версия обоих промптов. Ложится на домен рядом с моделью: точность против
#: человека считается по версии, иначе старые вердикты смешаются с новыми.
PROMPT_VERSION = "judge-v2-placement"

#: Промпты судьи и арбитра — файлами в `prompts/`, а не строками здесь:
#: правка поведения модели — это правка файла там, и её видно по пути,
#: а не по чтению диффа этого модуля.
PROMPTS_DIR = Path(__file__).with_name("prompts")


def _prompt(name: str) -> str:
    """Промпт из `prompts/<name>.md` — ровно тот текст, что уходит модели.

    `strip` снимает перевод строки в конце файла: в самом промпте его нет.
    """
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


#: Продажа размещения — первым пунктом и с оговоркой «важнее остального».
#: v1 знал только «продаёт своё», и сайт, продающий гостевые статьи у себя,
#: попадал туда же: платная публикация — тоже продажа. В одном из прогонов
#: так отрезали большую часть сайтов, найденных на странице для авторов.
#: ⚠ Пункты sells_placement и link_vendor и абзацы «Где окажется оплаченная
#: статья…» и «Приглашение писать для сайта…» у судьи и арбитра общие:
#: правятся в обоих файлах сразу, расхождение ловит
#: `test_judge_and_arbiter_describe_placement_with_one_text`.
SYSTEM = _prompt("judge")

# ⚠ В промпте нет ни одного слова ниши, и это стережёт тест
# `test_prompt_has_no_niche_words`. Первая же подсказка вида
# «казино — это оператор» чинит один рынок и ломает перенос на соседний:
# там такой подсказки нет, а судья на неё уже опирается. Пример в промпте
# («похвала себе…») про ФОРМУ вывода, а не про предмет.


@dataclass(frozen=True, slots=True)
class Judgement:
    """Вердикт судьи и то, чем он подтверждён."""

    intent: Intent
    recommendation: Recommendation
    quote: str | None
    reason: str
    model: str | None = None
    #: Токены вызова. Ноль у вердиктов, которые модель не стоили:
    #: платформа из денилиста и домен без текста выдачи.
    tokens: int = 0
    decided_by: Decider = Decider.MODEL
    #: Модель не ответила (отказ, сбой, пустой ответ): вердикта нет. На домен
    #: не ложится, кэшем не становится — иначе сбой одного вечера держит домен
    #: без суда полгода (так было 24.09.2026: прогон на сервере без ключа модели).
    unanswered: bool = False
    #: Судить было не по чему: ни текста выдачи, ни главной (`judging.by_home`). Вердикта
    #: нет, как у неответа: на домен не ложится, кэшем не становится — прогон по ключам,
    #: нашедший домен с текстом, судит его сразу, а не через полгода (ревью 20.10.2026).
    blind: bool = False
    #: У ключа модели нет кредитов: неответ, после которого проход модель не зовёт.
    no_credits: bool = False

    @property
    def would_cut(self) -> bool:
        """Отрезал бы в `enforce`. В наблюдении именно это и считается."""
        return self.recommendation is Recommendation.REJECT


def dns_labels(host: str) -> list[str]:
    """Метки домена без порта и хвоста пути."""
    clean = host.strip().lower().split("/")[0].split(":")[0]
    return [label for label in clean.split(".") if label]


#: Метки государственных, учебных и военных зон. Стоят ПРЕДПОСЛЕДНЕЙ меткой
#: перед страной (`gov.in`, `gob.es`, `ac.uk`, `go.jp`) или последней (`.gov`).
PUBLIC_ZONE_LABELS: frozenset[str] = frozenset(
    {"gov", "gob", "gouv", "govt", "gv", "go", "mil", "edu", "ac", "gc"}
)
PUBLIC_ZONE_TLDS: frozenset[str] = frozenset({"gov", "mil", "edu"})


def is_public_zone(host: str) -> bool:
    """Государственный, учебный или военный домен.

    Размещений такие сайты не продают, а коммерческая страница на них почти
    всегда паразитная — взломанный сайт, на котором чужой контент ловит
    трафик. 23.09 модель приняла `region.gov.in` со статьёй о букмекерах
    Южной Африки: по тексту это обзор, по зоне — взлом.

    ⚠ `go` считается только перед двухбуквенной страной: `go.jp` — зона,
    а `go.com` — обычный сайт.
    """
    labels = dns_labels(host)
    if len(labels) < 2:
        return False
    if labels[-1] in PUBLIC_ZONE_TLDS:
        return True
    return len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in PUBLIC_ZONE_LABELS


def is_platform(host: str) -> bool:
    """Платформа из денилиста.

    ⚠ Совпадение по ЦЕЛОЙ метке. Вхождение строки денило бы
    `google-maps-sample.co.ke` — сайт, к платформе отношения не имеющий.
    """
    return any(label in cfg.PLATFORM_LABELS for label in dns_labels(host))


def source_text(title: str | None, description: str | None) -> str:
    """Текст, который увидит модель. Пусто — судить не по чему."""
    parts = [part.strip() for part in (title, description) if part and part.strip()]
    return "\n".join(parts)[: cfg.MAX_TEXT_CHARS]


def build_payload(
    model: str, host: str, text: str, *, system: str = SYSTEM, label: str = "Текст выдачи"
) -> dict[str, Any]:
    """Тело запроса с поправкой на семейство модели."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"Домен: {host}\n{label}:\n{text}"},
        ],
    }
    if is_reasoning(model):
        # Потолок включает рассуждение, а на `low` его больше, чем на
        # `minimal`: обрезанный ответ пришёл бы пустым и ушёл в «посмотри».
        payload["max_completion_tokens"] = 2000
        payload["reasoning_effort"] = reasoning_effort(model, cfg.REASONING_EFFORT)
    else:
        payload["max_tokens"] = 300
        payload["temperature"] = 0
    return payload


def _quote_found(quote: str, text: str) -> bool:
    """Цитата обязана встречаться в исходном тексте.

    Сравнение по свёрнутым пробелам и без регистра: модель переносит строки
    иначе, чем провайдер, и на этом честная цитата иначе не прошла бы.
    """

    def squeeze(value: str) -> str:
        return " ".join(value.lower().split())

    return squeeze(quote) in squeeze(text)


def parse(content: str, text: str) -> Judgement:
    """Ответ модели → вердикт. Непонятный ответ — «посмотри», не отказ."""
    try:
        body = json.loads(content[content.find("{") : content.rfind("}") + 1])
    except (ValueError, TypeError):
        logger.info("%s: ответ модели не разобрать: %r", TOPIC, content[:120])
        return Judgement(Intent.UNKNOWN, Recommendation.REVIEW, None, "ответ модели не разобрать")
    if not isinstance(body, dict):
        return Judgement(Intent.UNKNOWN, Recommendation.REVIEW, None, "ответ модели не объект")

    raw_intent = str(body.get("intent", "")).strip().lower()
    try:
        intent = Intent(raw_intent)
    except ValueError:
        logger.info("%s: намерение не из списка: %r", TOPIC, raw_intent[:40])
        return Judgement(
            Intent.UNKNOWN,
            Recommendation.REVIEW,
            None,
            f"намерение не из списка: {raw_intent[:40]!r}",
        )

    quote = body.get("quote")
    quote = quote.strip() if isinstance(quote, str) and quote.strip() else None
    why = str(body.get("why", "")).strip()[:200]

    if quote is None:
        return Judgement(intent, Recommendation.REVIEW, None, "модель не дала цитаты")
    if not _quote_found(quote, text):
        # Цитата, которой нет в тексте, — признак того, что модель сочинила,
        # а не прочитала. Вердикт при этом сохраняется: он уедет человеку.
        return Judgement(intent, Recommendation.REVIEW, quote, "цитата не найдена в тексте выдачи")

    return Judgement(intent, ADVICE[intent], quote, why or "по тексту выдачи")


#: Почему вердикта нет: судить было не по чему.
NO_TEXT = "выдача не дала ни заголовка, ни описания"


def before_model(host: str, text: str) -> Judgement | None:
    """Всё, что решается без модели и не стоит ни одного токена.

    Порядок — от окончательного к осторожному: платформа и госзона режутся
    правилом, пустой текст и страница-отказ идут человеку.
    """
    if is_platform(host):
        return Judgement(
            Intent.NONE, Recommendation.REJECT, None, "платформа из денилиста",
            decided_by=Decider.RULE,
        )  # fmt: skip
    if is_public_zone(host):
        return Judgement(
            Intent.NON_COMMERCIAL,
            Recommendation.REJECT,
            None,
            "государственная или учебная зона: размещений не продаёт, "
            "коммерческая страница на ней — чужой контент",
            decided_by=Decider.RULE,
        )
    if not text:
        return Judgement(
            Intent.UNKNOWN, Recommendation.REVIEW, None, NO_TEXT,
            decided_by=Decider.RULE, blind=True,
        )  # fmt: skip
    if looks_denied(text):
        # Судить отказ доступа нельзя даже когда получается: правильный
        # ответ здесь был бы угадан, а не прочитан.
        return Judgement(
            Intent.UNKNOWN,
            Recommendation.REVIEW,
            None,
            f"вместо страницы пришёл отказ доступа: {text[:60]!r}",
            decided_by=Decider.RULE,
        )
    return None


async def judge_host(
    http: httpx.AsyncClient,
    *,
    host: str,
    title: str | None,
    description: str | None,
    model: str | None = None,
    api_key: str | None = None,
) -> Judgement:
    """Вердикт по одному домену. Не бросает: любой сбой — «посмотри»."""
    text = source_text(title, description)
    ruled = before_model(host, text)
    if ruled is not None:
        return ruled

    chosen = model or llm_cfg.JUDGE_MODEL
    answer = await post_chat(
        http,
        api_key=api_key if api_key is not None else llm_cfg.API_KEY,
        payload=build_payload(chosen, host, text),
        topic=TOPIC,
        operation=OPERATION,
    )
    if isinstance(answer, Refusal):
        logger.warning("%s: %s (%s)", TOPIC, answer, host)
        return Judgement(
            Intent.UNKNOWN,
            Recommendation.REVIEW,
            None,
            str(answer),
            unanswered=True,
            no_credits=answer.no_credits,
        )

    content = content_of(answer, topic=TOPIC)
    if not content:
        # Оплачен: рассуждение съело потолок и до ответа не дошло.
        empty = "пустой ответ модели"
        tokens = tokens_of(answer)
        return Judgement(
            Intent.UNKNOWN, Recommendation.REVIEW, None, empty, chosen, tokens, unanswered=True
        )

    verdict = parse(content, text)
    return Judgement(
        verdict.intent,
        verdict.recommendation,
        verdict.quote,
        verdict.reason,
        chosen,
        tokens_of(answer),
    )


# --- арбитр: выдача и главная спорят --------------------------------------

ARBITER_SYSTEM = _prompt("arbiter")


def arbiter_text(serp: str, home: HomeSignals) -> str:
    """Обе стороны одним текстом: по нему же проверяется цитата."""
    return f"Страница из выдачи:\n{serp}\n\nГлавная:\n{home.as_text()}"


async def arbitrate(
    http: httpx.AsyncClient,
    *,
    host: str,
    serp: str,
    home: HomeSignals,
    model: str | None = None,
    api_key: str | None = None,
) -> Judgement:
    """Вердикт по спорному домену. Не бросает: сбой — «посмотри».

    Отдельный вызов, а не второй круг того же промпта: вопрос другой. Судья
    спрашивает, что это за страница; арбитр — чем живёт сайт, у которого
    страница и витрина говорят разное.
    """
    text = arbiter_text(serp, home)
    chosen = model or llm_cfg.JUDGE_MODEL
    answer = await post_chat(
        http,
        api_key=api_key if api_key is not None else llm_cfg.API_KEY,
        payload=build_payload(chosen, host, text, system=ARBITER_SYSTEM, label="Текст"),
        topic=TOPIC,
        operation=OPERATION,
    )
    if isinstance(answer, Refusal):
        logger.warning("%s, арбитр: %s (%s)", TOPIC, answer, host)
        return Judgement(
            Intent.UNKNOWN,
            Recommendation.REVIEW,
            None,
            f"арбитр: {answer}",
            decided_by=Decider.ARBITER,
            unanswered=True,
            no_credits=answer.no_credits,
        )
    content = content_of(answer, topic=TOPIC)
    silent = Judgement(
        Intent.UNKNOWN, Recommendation.REVIEW, None, "арбитр: пустой ответ модели", unanswered=True
    )
    verdict = parse(content, text) if content else silent
    return Judgement(
        verdict.intent,
        verdict.recommendation,
        verdict.quote,
        verdict.reason,
        chosen,
        tokens_of(answer),
        Decider.ARBITER,
        unanswered=verdict.unanswered,
    )
