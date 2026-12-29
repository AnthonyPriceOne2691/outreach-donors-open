"""Строка 56. Разбор очереди продаж перед включением без отправки писем.

Пример запуска из корня проекта:
python -m backend.features.sales.resume_queue --date 2027-01-12 \
    --hypothesis 12 --output resume.csv

Дата без времени означает полночь UTC. Для остатка дня можно указать
момент ISO 8601 с часовым поясом. Без --hypothesis видна вся очередь.
Общие лимиты распределяются до отбора гипотезы. Шаг 0 — первое письмо.
Для обычной добивки указан номер письма с назначенным сроком.
При прерывании после создания добивки указан номер самой добивки,
а в подсказке — номер переписки для ручной сверки. Она не входит в план дня.
CSV содержит только номера, значения классификатора и срок ожидания.
Готовый файл не заменяется. Проверки — tests/test_sales_resume_queue.py.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import SQLAlchemyError

from backend.features.sales import kpi_export, resume_day, resume_reasons
from backend.features.sales.resume_reasons import Decision, Reason
from backend.shared.database.base import SessionFactory, engine
from backend.shared.spreadsheet import inert

HEADER = ("Письмо", "Лид", "Гипотеза", "Шаг", "Причина", "Дней ждёт", "Что делать")


def _moment(value: str) -> datetime:
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            if day.isoformat() != value:
                raise ValueError
            return datetime.combine(day, time.min, tzinfo=UTC)
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise ValueError
        return moment.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError(
            "Укажите дату ГГГГ-ММ-ДД или момент с часовым поясом"
        ) from exc


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Очередь продаж перед включением")
    parser.add_argument("--date", required=True, type=_moment, help="Дата включения в UTC")
    parser.add_argument("--hypothesis", type=int, help="Номер гипотезы")
    parser.add_argument("--output", required=True, type=Path, help="Путь к новому CSV")
    args = parser.parse_args(argv)
    if args.hypothesis is not None and args.hypothesis < 1:
        parser.error("Для --hypothesis нужен положительный номер")
    return args


async def _read(now: datetime, hypothesis: int | None) -> tuple[list[Decision], resume_day.Day]:
    async with SessionFactory() as session, kpi_export.snapshot(session) as reader:
        decisions = await resume_reasons.reasons(reader, now=now)
        day = await resume_day.plan(reader, now=now, decisions=decisions)
    if hypothesis is not None:
        decisions = [item for item in decisions if item.row.hypothesis_id == hypothesis]
    return decisions, day


def _cells(item: Decision) -> tuple[object, ...]:
    row = item.row
    values = (
        row.message_id,
        row.lead_id,
        row.hypothesis_id,
        row.step,
        item.reason.value,
        row.waiting_days,
        item.next_step,
    )
    return tuple(inert(value) for value in values)


def _write_csv(path: Path, decisions: Sequence[Decision]) -> None:
    """Публикуем закрытый файл одной операцией без перезаписи при гонке."""
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / "queue.csv"
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(HEADER)
            writer.writerows(_cells(item) for item in decisions)
        path.hardlink_to(temporary)


def _group(items: Sequence[Decision], planned: set[int]) -> None:
    first = sum(item.row.first for item in items)
    ready = sum(item.reason is Reason.READY for item in items)
    print(f"Ожидают первых — {first}, добивок — {len(items) - first}")
    print(f"Готово — {ready}")
    reasons = Counter(
        (item.reason, item.row.step, item.next_step)
        for item in items
        if item.reason is not Reason.READY
    )
    for (reason, step, action), count in sorted(reasons.items()):
        print(f"{reason.value} — {count}, шаг {step}. {action}")
    today = [item.row for item in items if item.row.message_id in planned]
    initial = sum(row.first for row in today)
    print(f"Первый день — первых {initial}, добивок {len(today) - initial}")


def _screen(decisions: Sequence[Decision], day: resume_day.Day) -> None:
    print(f"Включение — {day.now.isoformat()}")
    if day.blocked:
        print("Прогноз ограничен. Проверьте настройки рассылки и доступность лимитов.")
    if not decisions:
        print("Нет ожидающих писем")
        return
    groups: defaultdict[int | None, list[Decision]] = defaultdict(list)
    for item in decisions:
        groups[item.row.hypothesis_id].append(item)
    planned = {letter.row.message_id for letter in day.letters}
    for key in sorted(groups, key=lambda number: (number is None, number)):
        print(f"Гипотеза №{key}" if key is not None else "Без гипотезы")
        _group(groups[key], planned)


async def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        decisions, day = await _read(args.date, args.hypothesis)
    except (SQLAlchemyError, RuntimeError, OSError, OverflowError, ValueError):
        print("Не удалось прочитать очередь или рассчитать первый день.", file=sys.stderr)
        return 1
    try:
        _write_csv(args.output, decisions)
    except FileExistsError:
        print("Файл уже существует. Укажите новый путь для CSV.", file=sys.stderr)
        return 1
    except OSError:
        print("Не удалось записать CSV. Проверьте путь и права на запись.", file=sys.stderr)
        return 1
    _screen(decisions, day)
    return 0


if __name__ == "__main__":
    engine.echo = False
    raise SystemExit(asyncio.run(main()))
