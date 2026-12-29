"""Добивки продаж тоже разные: тексты шагов 2–3 готовит сборка первого письма, каждый в своём
коридоре отличия.

Пока добивки продаж были только зонами `fixed`, их текст у всех лидов был один, кроме
подстановок; теперь шаг с зонами `rewrite` переписывается под каждого лида, как первое
письмо.

**Текст — при сборке первого письма, а не при отправке.** В проходе добивок модели нет:
отправка по расписанию не ждёт модель и не падает от неё. Сборка лида (`queue._prepare`) —
когда первое письмо легло в коридор и сходится с подписью — готовит и тексты шагов с зонами
`rewrite`; шаг без них уходит текстом шаблона, как раньше: модели в нём нечего делать.

**Каждый шаг — свой коридор против своего шаблона** — тем же циклом, что первое письмо
(`corridor.Writer`): подбор принятых зон, зерно — номер лида и шаг (`corridor.seed`), проверки
по собранному тексту шага — метрики, коридор.

**Вызов модели — один на все добивки лида.** Зоны шагов уходят одним запросом с приставкой
шага в имени (`step2_intro`), ответ делится по приставке. Системный запрос переписывания —
сотни токенов на каждый вызов, а зоны добивки — десятки: один запрос на два шага стоит заметно
меньше двух. Доля слов в просьбе (`rewrite.change_share`) считается по добивкам вместе — у
коротких писем с близкой долей переписываемого она та же, а в коридор письмо кладёт подбор
зон. Шаг, ни один набор которого не лёг, зовёт модель заново сам — со своей подсказкой
(`corridor.hint`), до `SALES_REWRITE_ATTEMPTS` вызовов, как первое письмо. Первое письмо в
общий запрос не идёт: его запрос — свой, уже выверенный, а не легло оно — лид ждёт, и
добивки модели не стоят.

**Не легла — шаблоном**: добивка уходит текстом шаблона, первое письмо из-за неё не держим;
счёт — в отчёте сборки («добивок шаблоном»), по письму — в его строке. **Потолок модели встал
посреди** — сборка встаёт словами потолка, как у первого письма, а лид ждёт следующей сборки
целиком (`CAPPED`): письмо в очереди с добивками без переписки сборка больше не тронула бы.

**Хранение — у переписки лида** (`sales_threads.followups`): текст шага, отличие, принятые зоны
и отличие каждой попытки — с версией цепочки, которой собраны (`Built.stored`). Пересборка письма
в очереди собирает и добивки заново; после ухода первого письма сборка лида не трогает — тексты
добивок не меняются.

**Собранная добивка уходит своим текстом — и после правки цепочки** (`text_of`, 16.12.2026). Раньше
сохранённый текст шёл, только пока версия цепочки та же; правка любого шага меняет версию
(`chain.version_of`), и все собранные добивки уходили шаблоном — одним текстом у всех, кроме
подстановок, то есть тем, от чего их переписывали. Теперь правка цепочки — для писем, которые
соберут после неё. Шаг, текст которого с письмом не собирали (без зон `rewrite`, или переписка
старше переписки добивок), — шаблоном нынешней цепочки, как раньше.

**Имя сайта в сохранённом тексте — правилом подстановки** (`compose.shown_sites`): текст,
собранный до 18.11.2026, хранит домен IDN в ASCII (`xn--…`) и в тексте письма. Хранится он как
есть, а на выходе — отправке и экрану очереди — имя в тексте письменностью сайта, в ссылке и в
адресе почты — ASCII.

**Сохранённый текст не пускает проверка отправки — шаблоном нынешней цепочки** (`choose`):
например, подпись «Отправителя» сменили на слово, которое в тексте уже стоит. Не собрать и
шаблоном — проверка добивку не пускает (`mail.check`), и проход добивок кончает цепочку с причиной
словами (решение владельца 13.10). До решения такая добивка откладывалась на час — каждый час,
без конца и без тревоги.

**Видно там, где смотрят очередь перед отправкой** — на экране «Очередь писем», под строкой
письма сборки (`ahead`): добивки, которые ещё уйдут, — тем же правилом, что у отправки, и
словами, почему такой текст (`planned`).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import compose, guards
from backend.features.letters.chain import ANSWER_STEP
from backend.features.letters.compose import Rendered
from backend.features.letters.rewrite import RewriteResult
from backend.features.letters.template import Zone, ZoneKind
from backend.features.letters.uniqueness import percent_text
from backend.features.sales import chain, corridor, letter, sender
from backend.features.sales.chain_text import FIRST_STEP, STEP_TITLES, STEPS, UNFILLED, StepTemplate
from backend.features.sales.models import SalesLeadModel, SalesThreadModel

#: Почему лид ждёт, когда потолок модели встал на его добивках, — ключ сводки причин.
CAPPED = "потолок модели встал на добивках — письмо ждёт следующей сборки"

#: Заметка клиента модели о зоне шага в общем запросе: «зона «step2_intro» …».
_OF_STEP = re.compile(r"«step(\d+)_")


def _prefix(step: int) -> str:
    """Приставка шага в имени зоны общего запроса. Имена зон — латиница строчными и «_»
    (`template.HEADER_RE`): приставка с номером шага делит ответ однозначно."""
    return f"step{step}_"


@dataclass(frozen=True, slots=True)
class Written:
    """Текст добивки, собранный с первым письмом: строка отчёта и сам текст — зоны без подписи
    и адреса (их допишет отправка, `letter.signed`)."""

    line: corridor.FollowupLine
    body: str


@dataclass(frozen=True, slots=True)
class Built:
    """Добивки письма лида: тексты шагов с зонами `rewrite`, заметки — почему зоны остались
    шаблонными, и встал ли потолок модели посреди (`capped` — лид ждёт целиком)."""

    written: tuple[Written, ...] = ()
    notes: tuple[str, ...] = ()
    capped: bool = False

    @property
    def lines(self) -> tuple[corridor.FollowupLine, ...]:
        """Строки отчёта добивок — по порядку шагов."""
        return tuple(item.line for item in self.written)

    def unfilled(self, found: chain.Chain, values: Mapping[str, str]) -> str | None:
        """Проверить итоговые тексты добивок до записи первого письма в очередь."""
        stored = self.stored(found.version)
        for step in sorted(found.steps):
            if step == FIRST_STEP:
                continue
            body = text_of(stored, found, step, values)
            if (left := UNFILLED.search(body)) is not None:
                return f"{STEP_TITLES[step]}: подстановка без значения: {left.group(0)}"
        return None

    def stored(self, version: str) -> dict[str, Any] | None:
        """Тексты для переписки лида с версией цепочки; хранить нечего — `None`."""
        if not self.written:
            return None
        steps = {
            str(item.line.step): {
                "body": item.body,
                "difference": item.line.difference,
                "zones": list(item.line.zones),
                "differences": list(item.line.differences),
            }
            for item in self.written
        }
        return {"version": version, "steps": steps}


@dataclass(slots=True)
class _Cap:
    """Потолок модели до каждого следующего вызова — и встал ли он: тогда лид ждёт."""

    check: Callable[[], Awaitable[bool]]
    hit: bool = False

    async def __call__(self) -> bool:
        if await self.check():
            return True
        self.hit = True
        return False


async def build(writer: corridor.Writer, found: chain.Chain, values: Mapping[str, str]) -> Built:
    """Тексты добивок лида с зонами `rewrite`: один общий вызов модели, затем свой коридор у
    каждого шага. Шагов с такими зонами нет — модели не стоят (`Built()`)."""
    steps = [
        (number, letter.rendered(template, values))
        for number, template in sorted(found.steps.items())
        if number != FIRST_STEP and template.letter.of_kind(ZoneKind.REWRITE)
    ]
    if not steps:
        return Built()
    cap = _Cap(writer.within_cap)
    if not await cap():
        return Built(capped=True)
    together = await writer.rewriter.rewrite(_joined(steps), writer.about)
    writer.spend.add(together.tokens_spent)
    capped = replace(writer, within_cap=cap)
    written: list[Written] = []
    notes: list[str] = []
    for number, rendered in steps:
        tried = await capped.write(rendered, step=number, first=_part(together, number))
        if cap.hit:
            return Built(capped=True)
        written.append(_written(number, rendered, tried))
        notes += [f"{STEP_TITLES[number]}: {note}" for note in tried.notes]
    return Built(tuple(written), tuple(notes))


def _joined(steps: Sequence[tuple[int, Rendered]]) -> Rendered:
    """Добивки одним запросом: зоны всех шагов с приставкой шага. Модели уходят переписываемые,
    неизменные считаются в долю слов просьбы (`rewrite.change_share`)."""
    zones = tuple(
        Zone(f"{_prefix(number)}{zone.name}", zone.kind, zone.text)
        for number, rendered in steps
        for zone in rendered.zones
    )
    return Rendered(subject="", zones=zones)


def _part(together: RewriteResult, number: int) -> RewriteResult:
    """Доля общего ответа у шага: его зоны без приставки и его заметки. Токены уже в строке
    расхода письма — у доли их нет."""
    prefix = _prefix(number)
    zones = {
        name.removeprefix(prefix): text
        for name, text in together.zones.items()
        if name.startswith(prefix)
    }
    return RewriteResult(zones=zones, notes=list(_notes_of(together.notes, number)))


def _notes_of(notes: Sequence[str], number: int) -> Iterator[str]:
    """Заметки общего ответа для шага: о его зоне — без приставки, общие (ключа модели нет,
    отказ) — каждому шагу, о зоне другого шага — мимо."""
    prefix = _prefix(number)
    for note in notes:
        found = _OF_STEP.search(note)
        if found is None:
            yield note
        elif int(found.group(1)) == number:
            yield note.replace(f"«{prefix}", "«")


def _written(number: int, rendered: Rendered, tried: corridor.Tried) -> Written:
    """Добивка в коридоре — переписанный текст; не легла — текст шаблона, проверенный тем же
    правилом: метрики — по собранному тексту шага."""
    attempts = len(tried.differences)
    if tried.letter is not None:
        line = corridor.FollowupLine(
            number, attempts, tried.difference, tried.zones, tried.differences
        )
        return Written(line, tried.letter.body)
    body = compose.assemble(rendered, {}).body
    guards.assert_no_metrics(body)
    return Written(corridor.FollowupLine(number, attempts, None, (), tried.differences), body)


@dataclass(frozen=True, slots=True)
class Kept:
    """Добивка, сохранённая у переписки: текст, отличие (`None` — шаблоном), принятые зоны и
    отличие каждой попытки."""

    body: str
    difference: float | None
    zones: tuple[str, ...]
    differences: tuple[float, ...]


def kept(stored: Mapping[str, Any] | None) -> dict[int, Kept]:
    """Тексты добивок переписки, собранные с первым письмом, — какой версией цепочки ни собраны:
    шаг шаблона → текст. Переписка, собранная до переписки добивок, — пусто: они уйдут шаблоном."""
    return {
        int(step): Kept(
            str(item["body"]),
            item.get("difference"),
            tuple(item.get("zones", ())),
            tuple(item.get("differences", ())),
        )
        for step, item in dict((stored or {}).get("steps", {})).items()
    }


def _template_text(template: StepTemplate, values: Mapping[str, str]) -> str:
    """Текст шага шаблоном: подстановки лида, зоны `rewrite` — текстом шаблона."""
    return compose.assemble(letter.rendered(template, values), {}).body


def text_of(
    stored: Mapping[str, Any] | None, found: chain.Chain, step: int, values: Mapping[str, str]
) -> str:
    """Текст добивки шага `step` (шаг шаблона) на отправку, без подписи и адреса: собранный с
    первым письмом (имя сайта — `compose.shown_sites`) — или, если его не собирали, шаблон шага
    нынешней цепочки."""
    item = kept(stored).get(step)
    if item is None:
        return _template_text(found.steps[step], values)
    return compose.shown_sites(item.body, values)


#: Почему текст добивки с подписью и адресом «Отправителя» не уйдёт — словами; `None` — уйдёт.
Check = Callable[[str], str | None]
#: Добивка, которую не собрать: так её называют проверка отправки и экран очереди.
NOT_BUILT = "не собрать ни нынешней цепочкой, ни сохранённым прежним текстом"


def unbuilt(found: sender.Sender) -> Check:
    """Проверка текста добивки тем же правилом, что у отправки (`letter.problem` над текстом с
    подписью и адресом). «Отправитель» не заполнен — не вопрос текста: добивка ждёт подключения
    продаж (`connection.check`), и текст тогда не судится."""
    if found.missing:
        return lambda _text: None
    return lambda text: letter.problem(letter.signed(text, found), found)


@dataclass(frozen=True, slots=True)
class Chosen:
    """Текст добивки на отправку — без подписи и адреса — и откуда он. `problem` — почему
    `text_of` не уйдёт (`None` — уйдёт); тогда текст — шаблон нынешней цепочки (`replaced`), а не
    уйдёт и он — прежний как есть: проверка отправки его не пустит."""

    body: str
    problem: str | None = None
    replaced: bool = False


def choose(
    stored: Mapping[str, Any] | None,
    found: chain.Chain,
    step: int,
    values: Mapping[str, str],
    check: Check,
) -> Chosen:
    """Текст добивки шага `step` (шаг шаблона): `text_of`, а его проверка отправки не пускает —
    шаблон шага нынешней цепочки, если пускает его."""
    body = text_of(stored, found, step, values)
    problem = check(body)
    if problem is None:
        return Chosen(body)
    template = _template_text(found.steps[step], values)
    if template != body and check(template) is None:
        return Chosen(template, problem, replaced=True)
    return Chosen(body, problem)


@dataclass(frozen=True, slots=True)
class Planned:
    """Добивка, какой она уйдёт: шаг шаблона, текст без подписи и адреса (`None` — шага в
    цепочке нет) и как он получен — словами; отличие и принятые зоны — у переписанной."""

    step: int
    body: str | None
    words: str
    difference: float | None = None
    zones: tuple[str, ...] = ()


#: К словам добивки, собранной до правки цепочки: правка её не меняет.
EDITED = "; цепочку правили после сборки — текст остаётся тем, что собран с письмом"


def planned(
    stored: Mapping[str, Any] | None,
    found: chain.Chain,
    step: int,
    values: Mapping[str, str],
    check: Check,
) -> Planned:
    """Добивка шага `step` — тем же правилом, что у отправки (`choose`), и словами — почему
    такой текст: переписана при сборке, текст шаблона и почему — или не уйдёт."""
    template = found.steps.get(step)
    if template is None:
        return Planned(step, None, "шага нет в цепочке — добивка ждёт, пока цепочку дополнят")
    chosen = choose(stored, found, step, values, check)
    if chosen.replaced:
        words = f"текстом шаблона нынешней цепочки — собранный с письмом не уйдёт: {chosen.problem}"
        return Planned(step, chosen.body, words)
    if chosen.problem is not None:
        words = f"не уйдёт — {NOT_BUILT}: {chosen.problem}; проход добивок остановит цепочку"
        return Planned(step, None, words)
    # Текст — тот, что уйдёт (`choose` → `text_of`), а не сохранённый как есть: имя сайта в нём
    # приведено, как у отправки (`compose.shown_sites`).
    item = kept(stored).get(step)
    if item is None:
        rewrites = bool(template.letter.of_kind(ZoneKind.REWRITE))
        return Planned(step, chosen.body, _template_words(stored, rewrites=rewrites))
    edited = EDITED if (stored or {}).get("version") != found.version else ""
    if item.difference is None:
        return Planned(step, chosen.body, f"{corridor.template_reason(item.differences)}{edited}")
    words = f"переписана при сборке — отличие {percent_text(item.difference)}{edited}"
    return Planned(step, chosen.body, words, item.difference, item.zones)


def _template_words(stored: Mapping[str, Any] | None, *, rewrites: bool) -> str:
    """Почему добивка, текст которой с письмом не собирали, уйдёт шаблоном — словами."""
    if not rewrites:
        return "текст шаблона — зон rewrite в шаге нет"
    if stored:
        return "текст шаблона нынешней цепочки — при сборке письма зон rewrite в шаге не было"
    return "текст шаблона — письмо собрано, когда добивки ещё не переписывались"


async def ahead(
    session: AsyncSession, link: SalesThreadModel, lead: SalesLeadModel, host: str
) -> list[Planned]:
    """Добивки переписки лида, которые ещё уйдут, — какими они уйдут (`planned`). Добивка,
    письмо которой уже есть, — в переписке, а не впереди; у кончившейся цепочки (ответ,
    отписка, стоп-лист гасят срок) впереди ничего."""
    last = await session.scalar(
        select(MessageModel)
        .where(MessageModel.thread_id == link.thread_id, MessageModel.step < ANSWER_STEP)
        .order_by(MessageModel.step.desc())
        .limit(1)
    )
    if last is None or (last.status is not MessageStatus.QUEUED and last.next_action_at is None):
        return []
    current = await chain.of_set(session, link.chain_hypothesis_id, link.language)
    signer = (await sender.read(session)).in_language(link.language)  # как у отправки добивки
    values, check = letter.values_of(lead, host), unbuilt(signer)
    after = letter.template_step(last.step)
    return [planned(link.followups, current, step, values, check) for step in STEPS if step > after]
