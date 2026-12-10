"""Ход агента продаж: что делать в ситуации письма — таблицей данными.

Таблица — `moves.toml` в пакете (package-data): ситуация → ход, виды записей
базы под него и куда позвать лида. Правка поведения — правка файла, а не кода,
и версия таблицы ложится в `meta` черновика: калибровка сравнивает версии.

**Нужен ли ответ, решает код, а не таблица** (`situation.reply_needed`). В
таблице только ситуации, где ответ нужен: молчание и сбой разбора бриф решает
до неё, и строка «ack → ход» здесь была бы вторым ответом на тот же вопрос.

**Таблица проверяется при чтении целиком.** Каждая ситуация, где нужен ответ,
стоит ровно раз; виды записей — из набора базы, призыв — из известных. Ошибка
в файле — отказ словами при первом чтении и в шаге CI «промпты читаются», а не
ход по умолчанию в живой переписке.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from backend.features.sales.agent.situation import SILENT, Label
from backend.features.sales.models import KbKind

TABLE = Path(__file__).with_name("moves.toml")
#: Ход «лид» (`Move.lead`) письма не пишет: лида передают телемаркетологу (`agent/handover.py`).
#: Пропуск брифа с этими словами — знак передачи для крючка этапа (`parts.on_skip`).
LEAD_SKIP = "агент понял: хочет говорить — лида передаём телемаркетологу, черновика нет"
#: Ход зовёт, а позвать некуда, и таблица велит передать лида (`Move.no_link_lead`): ответить
#: на вопрос и позвать агент не может — лида передают телемаркетологу тем же путём.
QUESTION_SKIP = (
    "агент понял: задал вопрос, ссылок менеджера нет — лида передаём телемаркетологу, черновика нет"
)
#: Имя хода — метка строки брифа `[move <имя>]`: другие знаки судья назад не прочтёт.
_NAME = re.compile(r"[a-z_]+")
#: Ситуации, где ответ нужен и агент пишет: остальное бриф решает до таблицы.
ANSWERED = frozenset(Label) - SILENT - {Label.PARSE_FAILED}


@dataclass(frozen=True, slots=True)
class Handover:
    """Передача лида по пропуску брифа — что о ней сказать."""

    #: Начало причины в снимке ответа и в строках журнала: «агент понял: хочет говорить».
    words: str
    #: Причина передачи для телемаркетолога — строкой сообщения и примечания к сделке; пусто —
    #: строки нет, сообщение — в прежнем формате.
    told: str = ""


#: Пропуск брифа → передача. Только эти причины пропуска передают лида; остальные — молчание
#: или человек.
HANDOVERS: Mapping[str, Handover] = MappingProxyType(
    {
        LEAD_SKIP: Handover("агент понял: хочет говорить"),
        QUESTION_SKIP: Handover(
            "агент понял: задал вопрос, ссылок менеджера нет",
            told="задал вопрос, ссылок менеджера нет",
        ),
    }
)


def handed_over(reason: str | None) -> bool:
    """Пропуск брифа по этой причине — передача лида телемаркетологу, а не молчание. Одно правило
    у крючка пропуска (`handover.queue_hand_over`), прогона версии (`replay.Outcome.HANDED`,
    «передан») и экрана калибровки (`calibration.agent_of`: отдано человеку)."""
    return reason is not None and reason in HANDOVERS


class Cta(StrEnum):
    """Куда агент зовёт лида — ссылкой из настроек отправителя."""

    CALL = "call"
    TELEGRAM = "telegram"


class MovesTableError(ValueError):
    """Таблица ходов не годится. Текст — что поправить в файле."""


@dataclass(frozen=True, slots=True)
class Move:
    """Что агент делает в ситуации."""

    name: str
    #: Что сделать — словами: строкой брифа уходит писателю.
    does: str
    #: Виды записей базы под ход — сверх тех, что нужны каждому письму.
    kinds: tuple[KbKind, ...] = ()
    #: Куда звать, по порядку: берётся первая ссылка, заданная в настройках.
    #: Пусто — ход без призыва.
    cta: tuple[Cta, ...] = ()
    #: Разговор становится лидом: черновика нет, лида передают телемаркетологу тем же путём,
    #: что по виду ответа «хочет говорить» (бриф — `LEAD_SKIP`, передача — `agent/handover.py`).
    lead: bool = False
    #: Ход зовёт, а позвать некуда (ни одной ссылки из `cta` в настройках): письма нет, лида
    #: передают телемаркетологу (бриф — `QUESTION_SKIP`). Без флага такой ход — человеку.
    no_link_lead: bool = False


@dataclass(frozen=True, slots=True)
class Table:
    version: str
    #: Виды записей под каждое письмо.
    always: tuple[KbKind, ...]
    #: Виды, которые сужаются до тегов письма.
    by_tags: frozenset[KbKind]
    moves: Mapping[Label, Move]

    def move(self, label: Label) -> Move:
        """Ход ситуации. Ситуация без хода — ответ на неё не пишется."""
        found = self.moves.get(label)
        if found is None:
            raise LookupError(f"у ситуации «{label.value}» хода нет: ответ на неё не пишется")
        return found


def _strings(raw: object, where: str) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise MovesTableError(f"{where}: ждём список строк")
    return [str(item) for item in raw]


def _kinds(raw: object, where: str) -> tuple[KbKind, ...]:
    values = _strings(raw, where)
    known = [kind.value for kind in KbKind]
    if bad := [value for value in values if value not in known]:
        raise MovesTableError(f"{where}: вида «{bad[0]}» в базе нет; есть: {', '.join(known)}")
    return tuple(KbKind(value) for value in values)


def _ctas(raw: object, where: str) -> tuple[Cta, ...]:
    values = _strings(raw, where)
    known = [cta.value for cta in Cta]
    if bad := [value for value in values if value not in known]:
        raise MovesTableError(f"{where}: призыва «{bad[0]}» нет; есть: {', '.join(known)}")
    return tuple(Cta(value) for value in values)


def _move(code: str, raw: object) -> Move:
    where = f"ситуация «{code}»"
    if not isinstance(raw, dict):
        raise MovesTableError(f"{where}: ждём раздел [situations.{code}]")
    name, does = raw.get("move"), raw.get("does")
    if (
        not isinstance(name, str)
        or not isinstance(does, str)
        or not (name.strip() and does.strip())
    ):
        raise MovesTableError(f"{where}: нет хода (move) или что он делает (does)")
    if not _NAME.fullmatch(name.strip()):
        raise MovesTableError(
            f"{where}: имя хода «{name.strip()}» — латиница строчными и «_»: оно метка строки "
            "брифа, и судья читает его назад (`facts.read`)"
        )
    return _no_link_checked(
        Move(
            name=name.strip(),
            does=" ".join(does.split()),
            kinds=_kinds(raw.get("kinds", []), where),
            cta=_ctas(raw.get("cta", []), where),
            lead=raw.get("lead") is True,
            no_link_lead=raw.get("no_link_lead") is True,
        ),
        where,
    )


def _no_link_checked(move: Move, where: str) -> Move:
    """`no_link_lead` — только у хода, который зовёт и пишет письмо: у хода без призыва и у
    передачи «позвать некуда» не бывает, и флаг там молча ничего бы не значил."""
    if move.no_link_lead and (move.lead or not move.cta):
        raise MovesTableError(
            f"{where}: no_link_lead — только у хода, который зовёт (cta) и пишет письмо (без lead): "
            "иначе «позвать некуда» у него не бывает"
        )
    return move


#: Коды меток: все и те, где ответ нужен.
_LABELS = frozenset(label.value for label in Label)
_ANSWERED = frozenset(label.value for label in ANSWERED)


def _codes_checked(codes: set[str]) -> None:
    """Каждая ситуация, где нужен ответ, — ровно раз, и ничего сверх них."""
    if unknown := sorted(codes - _LABELS):
        known = ", ".join(sorted(_LABELS))
        raise MovesTableError(f"ситуации «{unknown[0]}» нет среди меток: {known}")
    if silent := sorted(codes - _ANSWERED):
        raise MovesTableError(
            f"у ситуации «{silent[0]}» ответа нет — нужен ли ответ, решает код, а не таблица"
        )
    if missing := sorted(_ANSWERED - codes):
        raise MovesTableError(f"нет хода для ситуаций: {', '.join(missing)}")


def _situations(raw: object) -> dict[Label, Move]:
    if not isinstance(raw, dict):
        raise MovesTableError("нет разделов [situations.<метка>]")
    _codes_checked(set(raw))
    return {Label(code): _move(code, value) for code, value in raw.items()}


def build(raw: Mapping[str, Any]) -> Table:
    """Прочитанный файл → проверенная таблица. Отказ — первой причиной, словами."""
    version = raw.get("version")
    if not isinstance(version, str) or not version.strip():
        raise MovesTableError("нет версии таблицы (version) — по ней калибровка сравнивает ходы")
    return Table(
        version=version.strip(),
        always=_kinds(raw.get("always", []), "always"),
        by_tags=frozenset(_kinds(raw.get("by_tags", []), "by_tags")),
        moves=MappingProxyType(_situations(raw.get("situations"))),
    )


@lru_cache(maxsize=1)
def table() -> Table:
    """Таблица ходов из пакета — читается один раз за запуск."""
    return build(tomllib.loads(TABLE.read_text(encoding="utf-8")))
