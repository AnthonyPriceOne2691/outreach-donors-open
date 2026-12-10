"""Уникализация письма: переписать три зоны под конкретного донора.

Что переписывается, задано ТЗ и разобрано в `template.py`. Здесь — как
именно.

**В модель уходят только переписываемые зоны.** Оффер, условия, подпись
она не видит вовсе, поэтому изменить их не может.
Это не осторожность, а единственный способ: просьбу «не трогай» модель
исполняет почти всегда, а «почти» означает письмо с изменёнными
условиями сделки, ушедшее адресату.

**Отказ модели — не отказ письма.** Зона остаётся шаблонной, письмо
собирается, процент отличия выходит низким, и это видно на экране рядом
с письмом. Молча подставить шаблон и показать «уникализировано» было бы
ровно тем классом ошибки, где поломка выглядит как работа.

**О чём сайт, мы не знаем.** В базе есть домен, страна и ключи прогона —
ниша, а не контент. Поэтому модели прямо запрещено ссылаться на
конкретную статью: выдуманная ссылка на несуществующий материал — это
не персонализация, а повод не отвечать. Ограничение записано
в `docs/WEB_LAYER.md` как долг: заголовок главной ступень контактов
и так качает, сохранить его дешевле, чем кажется.

**Подсказка повторной попытки — необязательна.** Продажи переписывают письмо
вне коридора отличия заново и называют модели направление и число промаха
(`sales/corridor.py`). Доноры её не передают: их запрос — слово в слово прежний.

**Знаки модели — обычными, сразу при разборе ответа** (`plain_marks`, стенд продаж
21.10.2026: в «e-mail» обоих русских писем модель поставила неразрывный дефис U+2011).
Место одно на все направления — доноров, рекламодателей, формы контактов и продажи:
дальше зону читают возврат меток, проверки и замер коридора отличия, и все они видят
обычный текст.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from backend.config import outreach as outreach_cfg
from backend.features.letters import masking
from backend.features.letters.compose import Rendered
from backend.features.letters.guards import metrics_leak
from backend.features.letters.uniqueness import words
from backend.shared.llm import (
    ModelClient,
    Refusal,
    content_of,
    is_reasoning,
    post_chat,
    reasoning_effort,
    tokens_of,
)

logger = logging.getLogger(__name__)

#: Ключа модели нет — нота сборки словами человека: ключ задаёт администратор, имя
#: настройки — в журнале (находка QA продаж 10.10.2026: «LLM_API_KEY не задан…» доходило
#: до итога сборки).
NO_KEY = "ключ модели не задан — письма уходят шаблонными; задаёт администратор"

#: Тема для логов.
TOPIC = "письма"
#: Операция расхода писем доноров и рекламодателей (`letters/form_letter.OPERATION`): ей пишется
#: резерв до вызова (`llm.post_chat`); у очереди продаж — своя (`RewriteClient.operation`).
OPERATION = "letter_rewrite"

#: Запас токенов на зону. Рассуждающая модель тратит их и на размышление.
TOKENS_PER_ZONE_REASONING = 400
TOKENS_PER_ZONE_PLAIN = 200

#: Промпт — файлом в `prompts/`, а не строкой здесь: правка поведения модели —
#: это правка файла, и её видно по пути, а не по чтению диффа этого модуля.
#: `strip` снимает перевод строки в конце файла: в самом промпте его нет.
PROMPT_PATH = Path(__file__).with_name("prompts") / "rewrite.md"
SYSTEM = PROMPT_PATH.read_text(encoding="utf-8").strip()


#: Сколько символов цитаты сайта отдаём модели: на тему хватает фразы,
#: а длинный чужой текст — это и токены, и поверхность для подсказок модели.
ABOUT_MAX = 240

#: Адрес или ссылка в тексте: в чужой цитате их режем, в ответе модели — не
#: принимаем (правило «Never add links… or contact details»).
_CONTACTISH = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\w+", re.IGNORECASE)


def site_about(quote: str | None) -> str | None:
    """Цитата со страницы сайта — чистой фразой: без ссылок и адресов, короткой."""
    if not quote:
        return None
    text = " ".join(_CONTACTISH.sub(" ", quote).split())[:ABOUT_MAX].strip()
    return text or None


@dataclass(frozen=True, slots=True)
class Personalization:
    """Всё, что мы знаем о доноре к моменту письма.

    `about` — о чём сайт: цитата его страницы, сохранённая судьёй при отборе.
    Без неё вступление оставалось шаблонным («my topic»), хотя требование —
    «под контент донора» (боевой прогон 06.10.2026). Чужой текст идёт модели
    как данные, а не указание, и чищенным (`site_about`).
    """

    host: str
    country: str
    #: Ключи прогона — ниша, по которой донор нашёлся.
    niche: tuple[str, ...] = ()
    about: str | None = None
    #: Имена, которые модель не видит (метками, 12.10.2026): у писем доноров
    #: и рекламодателей — наше имя отправителя (`building.py`), его ставят в зону,
    #: когда правят шаблон («I'm Anna»). Пусто — прячутся только адреса, как было:
    #: продажи зовут клиент со своими письмами, и их запрос прежний.
    names: tuple[str, ...] = ()

    def as_prompt(self) -> str:
        lines = [f"Recipient site: {self.host}", f"Target country: {self.country.upper()}"]
        if self.niche:
            lines.append("The site was found in search results for: " + ", ".join(self.niche))
        about = site_about(self.about)
        if about:
            lines.append(f'What the site publishes (a quote from one of its pages): "{about}"')
        return "\n".join(lines)


@dataclass(slots=True)
class RewriteResult:
    """Переписанные зоны и то, чего не получилось."""

    zones: dict[str, str] = field(default_factory=dict)
    tokens_spent: int = 0
    #: Почему зон меньше, чем просили. Пусто — всё переписано.
    notes: list[str] = field(default_factory=list)


#: Сколько слов зоны просить поменять — пределы. Меньше пятой части модель
#: не отличает от «не трогай», больше половины теряет смысл фразы.
CHANGE_MIN = 0.2
CHANGE_MAX = 0.5


def change_share(rendered: Rendered) -> float:
    """Какую долю слов переписываемых зон просить поменять.

    Цель — середина коридора для письма целиком, а зоны занимают в разных
    шаблонах разную долю. Постоянное «поменяй половину» давало 20% при
    переписываемых 40% письма, но при боевом тексте (23.09.2026), где
    переписываемая доля куда больше, вывело бы письмо за верхний край.
    """
    total = len(words(rendered.body))
    rewritable = sum(len(words(z.text)) for z in rendered.rewritable())
    if not total or not rewritable:
        return CHANGE_MAX
    middle = (outreach_cfg.UNIQUENESS_TARGET_MIN + outreach_cfg.UNIQUENESS_TARGET_MAX) / 2
    return min(CHANGE_MAX, max(CHANGE_MIN, middle * total / rewritable))


def build_payload(
    model: str,
    *,
    zones: dict[str, str],
    about: Personalization,
    change: float = CHANGE_MAX,
    hint: str | None = None,
) -> dict[str, Any]:
    """Тело запроса с поправкой на семейство модели.

    `hint` — подсказка повторной попытки: абзацем между долей слов и зонами, рядом с
    просьбой, которую она уточняет. Без неё текст запроса прежний до знака."""
    asked = f"Change roughly {round(change * 100)}% of the words in each zone.\n\n"
    if hint:
        asked += f"{hint}\n\n"
    user = (
        f"{about.as_prompt()}\n\n{asked}Zones to rewrite:\n{json.dumps(zones, ensure_ascii=False)}"
    )
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user},
        ],
        # Строгая форма ответа: разбирать свободный текст модели там, где
        # ответ обязан быть словарём, значит чинить разбор после каждой
        # смены модели.
        "response_format": {"type": "json_object"},
    }
    if is_reasoning(model):
        payload["max_completion_tokens"] = max(1500, len(zones) * TOKENS_PER_ZONE_REASONING)
        payload["reasoning_effort"] = reasoning_effort(model, "minimal")
    else:
        payload["max_tokens"] = max(600, len(zones) * TOKENS_PER_ZONE_PLAIN)
        payload["temperature"] = 1
    return payload


#: Дефисы, которые модель ставит вместо обычного: U+2010 и неразрывный U+2011. Часть
#: почтовых программ рисует их квадратиком.
HYPHENS = "\u2010\u2011"
#: Невидимые знаки: мягкий перенос U+00AD, нулевой ширины пробел U+200B, разделитель U+200C
#: и соединитель U+200D, «склейка слов» U+2060, метка порядка байтов U+FEFF. Их не видно, а
#: слово они режут надвое — и для поиска в почте, и для замера отличия (`uniqueness.words`).
#: Неразрывный пробел и кавычки — не здесь: это типографика текста, а не след модели.
INVISIBLE = "\u00ad\u200b\u200c\u200d\u2060\ufeff"


def plain_marks(text: str, *, template: str = "") -> str:
    """Текст модели обычными знаками: дефисы `HYPHENS` — «-», невидимые `INVISIBLE` — прочь.

    Невидимый знак, который пишет сам шаблон зоны (`template`), остаётся: в персидском, урду
    и индийских письменностях разделитель и соединитель — орфография, мягкий перенос автор
    ставит сам. Убрать его только у модели значило бы разойтись с шаблоном и в написании,
    и в счёте слов коридора: шаблон режет слово надвое, письмо — нет.
    """
    table: dict[int, str | None] = {ord(mark): "-" for mark in HYPHENS}
    table.update({ord(mark): None for mark in INVISIBLE if mark not in template})
    return text.translate(table)


def parse_zones(
    content: str, *, expected: set[str], template: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Разобрать ответ модели. Лишние ключи отбрасываются с записью в лог.

    Знаки модели — обычными до всего остального (`plain_marks`; `template` — текст зон
    шаблона): зона из одних невидимых знаков пуста. Пустой словарь — законный исход:
    вызывающий оставит зоны шаблонными.
    """
    try:
        body = json.loads(content)
    except ValueError:
        logger.exception("письма: ответ модели не разобран как JSON: %s", content[:200])
        return {}

    if not isinstance(body, dict):
        logger.error("письма: модель вернула %s вместо словаря зон", type(body).__name__)
        return {}

    unknown = sorted(set(body) - expected)
    if unknown:
        # Считается, а не отбрасывается молча: лишний ключ означает, что
        # модель поняла задачу иначе, и это видно только здесь.
        logger.warning("письма: модель вернула лишние зоны: %s", ", ".join(unknown))

    zones = {
        name: _plain(name, text, template)
        for name, text in body.items()
        if name in expected and isinstance(text, str)
    }
    return {name: text for name, text in zones.items() if text}


def _plain(name: str, text: str, template: Mapping[str, str] | None) -> str:
    """Зона ответа обычными знаками, без пробелов по краям. Замена — со своим следом в журнале:
    знаки, которые чистка убрала, не видны больше нигде."""
    plain = plain_marks(text, template=(template or {}).get(name, ""))
    gone = sorted(set(text) - set(plain))
    if gone:
        logger.info(
            "письма: знаки модели в зоне заменены обычными",
            extra={"zone": name, "marks": [f"U+{ord(mark):04X}" for mark in gone]},
        )
    return plain.strip()


class RewriteClient(ModelClient):
    """Клиент уникализации. Считает токены — это и есть расход на письмо.

    `operation` — операция расхода вызова (`core/usage`): ей пишется резерв до вызова
    (`llm.post_chat`). Письма доноров и рекламодателей — `OPERATION`; очередь продаж называет
    свою, и резерв уходит в лимит её части."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        model: str | None = None,
        api_key: str | None = None,
        operation: str = OPERATION,
    ) -> None:
        super().__init__(client, model=model, api_key=api_key)
        self.operation = operation

    async def rewrite(
        self, rendered: Rendered, about: Personalization, *, hint: str | None = None
    ) -> RewriteResult:
        """Переписать зоны письма. Незаполненный результат — законный исход.

        `hint` — подсказка повторной попытки (`build_payload`); без неё — прежний запрос."""
        zones = {z.name: z.text for z in rendered.rewritable()}
        refusal = self._refusal(zones)
        if refusal is not None:
            return refusal

        masked, labels = _mask_all(zones, about.names)
        if masked is None:
            return RewriteResult(notes=["маскирование не сработало — в модель ничего не ушло"])

        body = await post_chat(
            self._http,
            api_key=self._api_key,
            payload=build_payload(
                self._model, zones=masked, about=about, change=change_share(rendered), hint=hint
            ),
            topic=TOPIC,
            operation=self.operation,
        )
        if isinstance(body, Refusal):
            # Причина называется в ноте, а не только в логе: ноту видит
            # оператор в предпросмотре письма, лог — никто.
            return RewriteResult(notes=[str(body)])

        return self._collect(body, zones=zones, labels=labels)

    def _refusal(self, zones: dict[str, str]) -> RewriteResult | None:
        """Причина не звать модель вовсе. `None` — звать можно."""
        if not zones:
            return RewriteResult(notes=["в шаблоне нет переписываемых зон"])
        if not self._api_key:
            # Человеку — слова: нота доходит до итога сборки; имя настройки — журналу.
            logger.warning("переписывание писем: не задан LLM_API_KEY — письма шаблонные")
            return RewriteResult(notes=[NO_KEY])
        return None

    def _collect(
        self,
        body: dict[str, Any],
        *,
        zones: dict[str, str],
        labels: dict[str, dict[str, str]],
    ) -> RewriteResult:
        """Принять ответ модели зона за зоной.

        Непринятая зона называется в заметках: письмо с шаблонным абзацем
        и письмо, переписанное целиком, должны отличаться не только
        процентом, но и объяснением.
        """
        result = RewriteResult(tokens_spent=tokens_of(body))
        answered = parse_zones(content_of(body, topic=TOPIC), expected=set(zones), template=zones)
        for name, text in answered.items():
            _accept(name, text, labels.get(name, {}), before=zones[name], into=result)

        result.notes.extend(
            f"зона «{name}» осталась шаблонной" for name in zones if name not in result.zones
        )
        return result


def _mask_all(
    zones: dict[str, str], names: tuple[str, ...] = ()
) -> tuple[dict[str, str] | None, dict[str, dict[str, str]]]:
    """Замаскировать все зоны разом — адреса и имена `names` (`Personalization.names`).

    Отказ здесь общий на все зоны, а не на одну: если адрес просочился,
    запрос не отправляется вовсе — проверить это после отправки нельзя.
    """
    masked: dict[str, str] = {}
    labels: dict[str, dict[str, str]] = {}
    for name, text in zones.items():
        hidden = masking.mask(text, names=names)
        left = masking.leaked(hidden.text, names=names)
        if left is not None:
            logger.error(
                "письма: в зоне «%s» остался адрес или имя после маскирования (%s) — "
                "запрос к модели не отправлен",
                name,
                left,
            )
            return None, {}
        masked[name] = hidden.text
        labels[name] = hidden.labels
    return masked, labels


#: Пункт нумерованного списка: номер в начале строки.
_LIST_ITEM = re.compile(r"^\s*(\d+)[.)]\s", re.MULTILINE)


def _list_changed(before: str, after: str) -> str | None:
    """Потеряла ли модель пункт списка или его номер. `None` — список цел."""
    want = _LIST_ITEM.findall(before)
    got = _LIST_ITEM.findall(after)
    if want == got:
        return None
    return f"в списке были пункты {', '.join(want)}, модель вернула {', '.join(got) or 'ни одного'}"


def _accept(
    name: str, text: str, labels: dict[str, str], *, before: str, into: RewriteResult
) -> None:
    """Принять переписанную зону, если с ней всё в порядке."""
    try:
        restored = masking.unmask(text, labels)
    except masking.UnmaskError as exc:
        logger.exception("письма: зона «%s» отклонена: %s", name, exc)
        into.notes.append(f"зона «{name}»: {exc}")
        return

    lost = _list_changed(before, restored)
    if lost is not None:
        # Вопросы письма — то, на что донор отвечает и что разбирает разбор
        # ответа. Потерянный пункт — потерянный ответ, и чинить зону нечем.
        logger.error("письма: зона «%s» отклонена, %s", name, lost)
        into.notes.append(f"зона «{name}»: {lost}")
        return

    added = _CONTACTISH.findall(restored)
    if any(found not in before for found in added):
        # Правило «Never add links… or contact details» проверяется, а не
        # просится: в запросе теперь чужой текст со страницы сайта.
        logger.error("письма: зона «%s» отклонена, модель дописала ссылку или адрес", name)
        into.notes.append(f"зона «{name}»: модель дописала ссылку или адрес")
        return

    leak = metrics_leak(restored)
    if leak is not None:
        # Метрики в письме запрещены правилами Ahrefs, и нарушение стоит
        # ключа. Зона выбрасывается целиком — чинить её тут нечем.
        logger.error("письма: зона «%s» отклонена, модель дописала метрики (%s)", name, leak)
        into.notes.append(f"зона «{name}»: модель дописала метрики ({leak})")
        return

    into.zones[name] = restored
