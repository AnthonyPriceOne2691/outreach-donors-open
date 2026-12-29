"""№2610, строка 62, этап 2. Сверка передачи лидов в CSV.

Запуск из корня проекта
python -m backend.features.sales.handoff_csv --output handoff.csv

Команда и файл используют одну выборку handoff_review в снимке только для
чтения. Одна строка на лида, последняя передача по обновлению и номеру.
Пустой номер передачи означает сбой запуска, пустой номер сделки — отсутствие
сохранённого номера. Дни считаются по календарю UTC. Приём сообщения Telegram
не подтверждает прочтение. Повтор групповой копии указан отдельно.

Недельный отчёт считает все передачи по дате создания, включая несколько
передач одного лида. Недоставки он относит к неделе последнего обновления.
Сверка показывает текущее состояние без недельной границы и учитывает
сохранённый handoff_error у лида без передачи с явной связью диалога.

CSV в UTF-8 заменяется после полной записи. При неизменных данных и дате
повтор оставляет совпадающий файл на месте. Проверка на синтетических данных
описана в tests/test_sales_handoff_review.py.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from filecmp import cmp
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import SQLAlchemyError

from backend.features.sales import handoff_review, kpi_export
from backend.shared.database.base import SessionFactory, engine

COLUMNS = (
    "Лид",
    "Диалог",
    "Передача",
    "Сделка",
    "Kommo",
    "Telegram лично",
    "Повтор копии в группу",
    "Дней",
    "Действие",
)
WEEKLY_NOTE = (
    "Сверка показывает по одной строке на лида за всё время, включая сбои запуска. "
    "Недельный отчёт считает все передачи по дате создания, "
    "а недоставки — по дате последнего обновления."
)


def _write_csv(path: Path, items: Sequence[handoff_review.ReviewRow]) -> None:
    with TemporaryDirectory(dir=path.parent) as directory:
        temp = Path(directory) / "handoff.csv"
        with temp.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(COLUMNS)
            for item in items:
                writer.writerow(
                    (
                        item.lead_id,
                        item.thread_id,
                        item.handoff_id,
                        item.deal_id,
                        item.kommo_label,
                        item.telegram_label,
                        "да" if item.group_retry else "нет",
                        item.days,
                        item.action,
                    )
                )
        if not path.is_symlink() and path.is_file() and cmp(temp, path, shallow=False):
            return
        temp.replace(path)


async def main(argv: Sequence[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сверка передачи лидов телемаркетологу")
    parser.add_argument("--output", type=Path, required=True, help="Путь к файлу CSV")
    args = parser.parse_args(argv)
    current = datetime.now(UTC) if now is None else now
    try:
        async with SessionFactory() as session, kpi_export.snapshot(session) as reader:
            items = await handoff_review.rows(reader, now=current)
    except (SQLAlchemyError, RuntimeError, OSError):
        print("Не удалось прочитать передачи. Проверьте доступ к базе.", file=sys.stderr)
        return 1
    try:
        _write_csv(args.output, items)
    except OSError:
        print("Не удалось записать CSV. Проверьте путь и права на запись.", file=sys.stderr)
        return 1
    print(WEEKLY_NOTE)
    print(handoff_review.render(items))
    return 0


async def _run() -> int:
    try:
        return await main()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    engine.echo = False
    raise SystemExit(asyncio.run(_run()))
