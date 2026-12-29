"""Группировка тревог одного прохода с сохранением порядка первых наблюдений."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable

from backend.features.ops.alarms import Alarm


def batches[T](items: Iterable[T], key: Callable[[T], Hashable | None]) -> list[list[T]]:
    """Сообщения прохода: у кого ключ рода один — одно сообщение, без ключа — по одному; порядок —
    по первой тревоге сообщения."""
    found: list[list[T]] = []
    kinds: dict[Hashable, list[T]] = {}
    for item in items:
        mark = key(item)
        if mark is None:
            found.append([item])
        elif mark in kinds:
            kinds[mark].append(item)
        else:
            kinds[mark] = [item]
            found.append(kinds[mark])
    return found


def kind_of(alarm: Alarm) -> tuple[str, str] | None:
    """Ключ сообщения «тревоги» — род и пометка: пометка одна строка, последняя, и тревоги рода с
    разной пометкой идут разными сообщениями. Без рода — сообщение на тревогу."""
    if alarm.kind is None:
        return None
    return alarm.kind.title, "" if alarm.concern is None else alarm.concern.words
