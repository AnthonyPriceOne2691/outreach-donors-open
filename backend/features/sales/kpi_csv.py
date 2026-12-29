"""Строка 56. Выгрузка одной единицы KPI 1 Продаж для Статистики.

Пример запуска из корня проекта:
python -m backend.features.sales.kpi_csv --month 2027-01 --unit сайт \
    --project Продажи --output sales.csv

Файл заменяется после успешного чтения и записи одной строки UTF-8.
Черновики агента остаются справочным показателем и в CSV не попадают.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import SQLAlchemyError

from backend.features.sales import kpi_export, kpi_units
from backend.shared.database.base import SessionFactory, engine
from backend.shared.spreadsheet import FORMULA_START

UNITS = ("сайт", "письмо", "ответ")


def _arguments(argv: Sequence[str] | None, now: datetime) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Единицы Продаж за месяц для Статистики")
    parser.add_argument("--month", required=True, metavar="ГГГГ-ММ")
    parser.add_argument("--unit", required=True, choices=UNITS)
    parser.add_argument("--project", required=True, help="Имя проекта в Статистике")
    parser.add_argument("--output", required=True, type=Path, help="Путь к файлу CSV")
    args = parser.parse_args(argv)
    if args.project.startswith(FORMULA_START):
        parser.error(
            "Измените имя проекта. Оно начинается со знака формулы или служебного символа таблицы."
        )
    if not args.project.strip() or "\r" in args.project or "\n" in args.project:
        parser.error("Укажите непустое имя проекта в одну строку")
    try:
        args.incomplete = kpi_export.month_period(args.month, now=now).incomplete
    except ValueError as exc:
        parser.error(str(exc))
    return args


def _write_csv(path: Path, project: str, month: str, count: int) -> None:
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / "units.csv"
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream, lineterminator="\n").writerow((project, month, count))
        temporary.replace(path)


async def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
) -> int:
    current = now if now is not None else datetime.now(kpi_export.MOSCOW)
    args = _arguments(argv, current)
    try:
        async with SessionFactory() as session:
            units = await kpi_units.read_units(session, args.month, now=current)
    except (SQLAlchemyError, RuntimeError, OSError):
        print("Не удалось прочитать показатели. Проверьте доступ к базе.", file=sys.stderr)
        return 1
    counts = {"сайт": units.sites, "письмо": units.letters, "ответ": units.replies}
    try:
        _write_csv(args.output, args.project, args.month, counts[args.unit])
    except OSError:
        print("Не удалось записать CSV. Проверьте путь и права на запись.", file=sys.stderr)
        return 1
    if args.incomplete:
        print("Текущий месяц неполный")
    print(f"Проверено сайтов — {units.sites}")
    print(f"Отправлено писем — {units.letters}")
    print(f"Разобрано ответов — {units.replies}")
    print(f"Единица в CSV — {args.unit}")
    return 0


if __name__ == "__main__":
    engine.echo = False
    raise SystemExit(asyncio.run(main()))
