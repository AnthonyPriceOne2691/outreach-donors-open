"""KPI 4 продаж, строка 33. Этап 5 — выгрузка номеров, дат, кодов и показателей JSON.

Основа 73e7fe938635. Категории и даты сверены с f7ba48a06a10.
Запуск из корня проекта без установки дополнительного модуля:
python - --from 2026-12-01 --to 2026-12-27 < backend/features/sales/kpi_export.py
Для календарного месяца вместо --from и --to передайте --month ГГГГ-ММ.
Границы месяца — полночь Москвы, текущий месяц помечен как неполный.
Без --month сохраняется прежний декабрьский режим UTC.
Исключения: --exclude agent:12,first_letter:34 или --exclude 56.
Номер без категории исключается во всех категориях.

Порядок — время результата в UTC, затем его ID. Берём каждый N-й,
начиная с N-го, максимум десять. Для резерва повторяем на остатке.
Границы периода включительны в UTC. Для агента отсчёт с 10 декабря.
Подключение приложения через SessionFactory, снимок REPEATABLE READ, READ ONLY.
В stdout поступает один JSON. Запросы не загружают тексты и контакты.
При ошибке схемы имена отсутствующих объектов сообщаются в stderr.
Счётчик total учитывает исключения, shortage показывает недобор основной десятки.
Проверка — tests/test_sales_kpi_export.py и tests/test_sales_kpi_index.py.
Сверяются порядок, резерв, исключения, отсутствие текстовых полей и отказ
при неполной схеме. Коды замечаний определяются только по метаданным.
Рабочие данные в журнал не пишутся.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from backend.features.core.domain import DraftStatus, Stage
from backend.features.core.models.agent import AgentDraftModel, AgentSettingsModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.letters.chain import FIRST_STEP, MAX_STEPS
from backend.features.sales.reply_kind import MODEL_KINDS
from backend.features.sales.segment_models import Lane, SalesSegmentVerdictModel
from backend.shared.database.base import SessionFactory, engine

START = datetime(2026, 12, 1, tzinfo=UTC)
AGENT_START = datetime(2026, 12, 10, tzinfo=UTC)
STOP = datetime(2026, 12, 28, tzinfo=UTC)
SIZE = 10
# Значение AgentDraftModel.decided_by из agent/drafts.py.
AUTOPILOT = "autopilot"


class Group(StrEnum):
    SEGMENT_JUDGE = "segment_judge"
    FIRST_LETTER = "first_letter"
    FOLLOWUP = "followup"
    CLASSIFIER = "classifier"
    AGENT = "agent"


VERDICTS = frozenset((Lane.ACCEPT, Lane.REVIEW, Lane.REJECT))


class Issue(StrEnum):
    NOT_SENT = "not_sent"
    MISSING_MESSAGE = "missing_message"
    UNVERIFIED_REPLY = "unverified_reply"
    UNVERIFIED_DELIVERY = "unverified_delivery"


@dataclass(frozen=True, slots=True)
class Period:
    start: datetime = START
    stop: datetime = STOP
    incomplete: bool = False

    @property
    def agent_start(self) -> datetime:
        return max(self.start, AGENT_START)

    @property
    def last_day(self) -> date:
        return self.stop.date() - timedelta(days=1)


DEFAULT_PERIOD = Period()
MOSCOW = ZoneInfo("Europe/Moscow")


def month_period(month: str, *, now: datetime | None = None) -> Period:
    """Календарный месяц Москвы с исключённой правой границей."""
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month) or month.startswith("0000"):
        raise ValueError("Укажите существующий месяц в формате ГГГГ-ММ")
    year, number = map(int, month.split("-"))
    current = datetime.now(MOSCOW) if now is None else now.astimezone(MOSCOW)
    if (year, number) > (current.year, current.month):
        raise ValueError("Будущий месяц недоступен для выгрузки KPI")
    start = datetime(year, number, 1, tzinfo=MOSCOW)
    stop = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=MOSCOW)
    return Period(start, stop, incomplete=current < stop)


def month_query(query: str, period: Period, *, prefix: str = "") -> TextClause:
    """Связываем границы в копии согласованного SQL. Дата запуска агента остаётся прежней."""
    start = f"{prefix}'2026-12-01 00:00+00'"
    stop = f"{prefix}'2026-12-28 00:00+00'"
    if query.count(start) != 1 or query.count(stop) != 1:
        raise ValueError("Не найдены однозначные границы периода в запросе KPI")
    sql = query.replace(start, ":period_start").replace(stop, ":period_stop")
    return text(sql).bindparams(period_start=period.start, period_stop=period.stop)


@dataclass(frozen=True, slots=True)
class KpiRow:
    group: Group
    result_id: int
    at: datetime
    verdict: str | None = None
    kind: str | None = None
    issues: tuple[Issue, ...] = ()


@dataclass(frozen=True, slots=True)
class Sample:
    available: int
    excluded: int
    duplicates: int
    primary: tuple[KpiRow, ...]
    reserve: tuple[KpiRow, ...]

    @property
    def missing(self) -> int:
        return SIZE - len(self.primary)

    @property
    def reserve_missing(self) -> int:
        return SIZE - len(self.reserve)


Exclusions = frozenset[tuple[Group | None, int]]


def parse_exclusions(values: Iterable[str]) -> Exclusions:
    result: set[tuple[Group | None, int]] = set()
    for value in values:
        for item in value.split(","):
            prefix, separator, number = item.strip().rpartition(":")
            group = Group(prefix) if separator else None
            if not number.isascii() or not number.isdecimal() or int(number) < 1:
                raise ValueError("Для --exclude нужен положительный ID или категория:ID")
            result.add((group, int(number)))
    return frozenset(result)


def _stride(total: int) -> int:
    return max(1, total // SIZE)


def _draw(rows: list[KpiRow]) -> tuple[KpiRow, ...]:
    stride = _stride(len(rows))
    return tuple(rows[stride - 1 :: stride][:SIZE])


def _sample(rows: list[KpiRow], exclude: Exclusions) -> Sample:
    unique: dict[int, KpiRow] = {}
    for row in sorted(rows, key=lambda item: (item.at, item.result_id)):
        unique.setdefault(row.result_id, row)
    eligible = [
        row
        for row in unique.values()
        if (row.group, row.result_id) not in exclude and (None, row.result_id) not in exclude
    ]
    primary = _draw(eligible)
    taken = {row.result_id for row in primary}
    reserve = _draw([row for row in eligible if row.result_id not in taken])
    return Sample(
        available=len(eligible),
        excluded=len(unique) - len(eligible),
        duplicates=len(rows) - len(unique),
        primary=primary,
        reserve=reserve,
    )


def select_samples(
    rows: Iterable[KpiRow],
    exclude: Exclusions = frozenset(),
    period: Period = DEFAULT_PERIOD,
) -> dict[Group, Sample]:
    groups: dict[Group, list[KpiRow]] = {group: [] for group in Group}
    for row in rows:
        if row.at.utcoffset() is None:
            raise ValueError("Для отбора KPI требуется часовой пояс")
        start = period.agent_start if row.group == Group.AGENT else period.start
        if start <= row.at < period.stop:
            groups[row.group].append(row)
    return {group: _sample(items, exclude) for group, items in groups.items()}


@asynccontextmanager
async def snapshot(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Занимаем новую транзакцию до первого чтения. Завершаем откатом."""
    if session.in_transaction():
        raise RuntimeError("Для выгрузки нужна сессия без открытой транзакции")
    await session.begin()
    try:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        readonly = await session.scalar(text("SHOW transaction_read_only"))
        isolation = await session.scalar(text("SHOW transaction_isolation"))
        if readonly != "on" or isolation != "repeatable read":
            raise RuntimeError("Не подтверждён единый снимок только для чтения")
        yield session
    finally:
        await session.rollback()


async def _judges(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    verdict = SalesSegmentVerdictModel
    query = select(verdict.id, verdict.created_at, verdict.verdict).where(
        verdict.created_at >= period.start,
        verdict.created_at < period.stop,
        verdict.verdict.in_(VERDICTS),
    )
    return [
        KpiRow(Group.SEGMENT_JUDGE, key, at, verdict=decision)
        for key, at, decision in (await session.execute(query)).tuples()
    ]


async def _letters(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    message = MessageModel
    query = (
        select(message.id, message.sent_at, message.step)
        .join(CampaignModel, CampaignModel.id == message.campaign_id)
        .where(
            CampaignModel.stage == Stage.SALES,
            message.sent_at >= period.start,
            message.sent_at < period.stop,
            message.answers_reply_id.is_(None),
            message.step >= FIRST_STEP,
            message.step < MAX_STEPS,
        )
    )
    return [
        KpiRow(Group.FIRST_LETTER if step == FIRST_STEP else Group.FOLLOWUP, key, at)
        for key, at, step in (await session.execute(query)).tuples()
        if at is not None
    ]


async def _replies(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    reply = ReplyModel
    kind = reply.model_parse["kind"].as_string()
    query = select(reply.id, reply.created_at, kind).where(
        reply.created_at >= period.start,
        reply.created_at < period.stop,
        reply.model_parse["stage"].as_string() == Stage.SALES.value,
        kind.in_(MODEL_KINDS),
    )
    return [
        KpiRow(Group.CLASSIFIER, key, at, kind=code)
        for key, at, code in (await session.execute(query)).tuples()
    ]


def _delivery_issues(
    status: DraftStatus,
    reply_id: int,
    message_id: int | None,
    answers_reply_id: int | None,
    sent_at: datetime | None,
    stage: Stage | None,
    period: Period,
    *,
    created_at: datetime,
) -> tuple[Issue, ...]:
    if status != DraftStatus.SENT:
        return (Issue.NOT_SENT,)
    if message_id is None:
        return (Issue.MISSING_MESSAGE,)
    if stage != Stage.SALES or answers_reply_id is None or answers_reply_id != reply_id:
        return (Issue.UNVERIFIED_REPLY,)
    if sent_at is None or sent_at < created_at or sent_at >= period.stop:
        return (Issue.UNVERIFIED_DELIVERY,)
    return ()


async def _agents(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    draft = AgentDraftModel
    query = (
        select(
            draft.id,
            draft.created_at,
            draft.status,
            draft.reply_id,
            MessageModel.id,
            MessageModel.answers_reply_id,
            MessageModel.sent_at,
            CampaignModel.stage,
        )
        .select_from(draft)
        .join(AgentSettingsModel, AgentSettingsModel.id == draft.settings_id)
        .outerjoin(MessageModel, MessageModel.id == draft.sent_message_id)
        .outerjoin(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .where(
            AgentSettingsModel.stage == Stage.SALES,
            draft.created_at >= period.agent_start,
            draft.created_at < period.stop,
            (draft.status != DraftStatus.SENT) | (draft.decided_by == AUTOPILOT),
        )
    )
    rows = []
    for key, at, status, reply, message, answer, sent, stage in (
        await session.execute(query)
    ).tuples():
        issues = _delivery_issues(
            status, reply, message, answer, sent, stage, period, created_at=at
        )
        rows.append(KpiRow(Group.AGENT, key, at, issues=issues))
    return rows


class SchemaError(RuntimeError):
    """В видимой схеме отсутствуют объекты, необходимые запросам."""


async def _check_schema(session: AsyncSession) -> None:
    required = {
        "sales_segment_verdicts": {"id", "created_at", "verdict"},
        "campaigns": {"id", "stage"},
        "messages": {"id", "campaign_id", "step", "sent_at", "answers_reply_id"},
        "replies": {"id", "created_at", "model_parse"},
        "agent_settings": {"id", "stage"},
        "agent_drafts": {
            "id",
            "created_at",
            "settings_id",
            "status",
            "decided_by",
            "reply_id",
            "sent_message_id",
        },
    }
    query = text(
        """SELECT c.relname, a.attname
           FROM pg_catalog.pg_class AS c
           LEFT JOIN pg_catalog.pg_attribute AS a
             ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
           WHERE c.relname = ANY(CAST(:names AS text[]))
             AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
             AND pg_catalog.pg_table_is_visible(c.oid)"""
    )
    visible: dict[str, set[str]] = {}
    result = await session.execute(query, {"names": list(required)})
    for table, column in result.tuples():
        columns = visible.setdefault(table, set())
        if column is not None:
            columns.add(column)
    missing = []
    for table, columns in required.items():
        if table not in visible:
            missing.append(f"таблица {table}")
        else:
            for column in sorted(columns - visible[table]):
                missing.append(f"столбец {table}.{column}")
    if missing:
        raise SchemaError("Отсутствуют объекты схемы: " + ", ".join(missing))


async def read_samples(
    session: AsyncSession,
    exclude: Exclusions = frozenset(),
    period: Period = DEFAULT_PERIOD,
) -> dict[Group, Sample]:
    """Все источники читаются последовательно в одном снимке PostgreSQL."""
    async with snapshot(session) as reader:
        await _check_schema(reader)
        rows = await _judges(reader, period)
        rows.extend(await _letters(reader, period))
        rows.extend(await _replies(reader, period))
        rows.extend(await _agents(reader, period))
        return select_samples(rows, exclude, period)


def summary(samples: dict[Group, Sample]) -> dict[str, dict[str, int | list[int]]]:
    return {
        group.value: {
            "available": sample.available,
            "excluded": sample.excluded,
            "duplicates": sample.duplicates,
            "primary": [row.result_id for row in sample.primary],
            "reserve": [row.result_id for row in sample.reserve],
            "missing": sample.missing,
            "reserve_missing": sample.reserve_missing,
        }
        for group, sample in samples.items()
    }


def _item(row: KpiRow) -> dict[str, object]:
    if (
        type(row.result_id) is not int
        or (row.verdict is not None and row.verdict not in VERDICTS)
        or (row.kind is not None and row.kind not in MODEL_KINDS)
        or any(not isinstance(issue, Issue) for issue in row.issues)
    ):
        raise ValueError("Недопустимые метаданные результата KPI")
    return {
        "result_id": row.result_id,
        "date": row.at.astimezone(UTC).date().isoformat(),
        "verdict": row.verdict,
        "kind": row.kind,
        "issues": [issue.value for issue in row.issues],
    }


def export_json(samples: dict[Group, Sample], period: Period = DEFAULT_PERIOD) -> str:
    categories = [
        {
            "code": group.value,
            "total": sample.available,
            "step": _stride(sample.available),
            "shortage": sample.missing,
            "items": [_item(row) for row in sample.primary],
            "reserve": [_item(row) for row in sample.reserve],
        }
        for group, sample in samples.items()
    ]
    payload: dict[str, object] = {
        "period": {"from": period.start.date().isoformat(), "to": period.last_day.isoformat()},
        "categories": categories,
    }
    if period.incomplete:
        payload["incomplete"] = True
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


async def _write_export(session: AsyncSession, exclude: Exclusions, period: Period) -> int:
    try:
        samples = await read_samples(session, exclude, period)
    except SchemaError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(export_json(samples, period))
    return 0


async def _run(exclude: Exclusions, period: Period) -> int:
    try:
        async with SessionFactory() as session:
            return await _write_export(session, exclude, period)
    finally:
        await engine.dispose()


def _parse_args(argv: Sequence[str] | None) -> tuple[Exclusions, Period]:
    parser = argparse.ArgumentParser(description="KPI 4 продаж за месяц или 01–27.12.2026 UTC")
    parser.add_argument("--month", metavar="ГГГГ-ММ", help="Календарный месяц по Москве")
    parser.add_argument("--from", dest="first", type=date.fromisoformat)
    parser.add_argument("--to", dest="last", type=date.fromisoformat)
    parser.add_argument("--exclude", action="append", default=[], metavar="[CATEGORY:]ID,...")
    args = parser.parse_args(argv)
    try:
        exclude = parse_exclusions(args.exclude)
        if args.month is not None:
            if args.first is not None or args.last is not None:
                parser.error("Укажите либо --month, либо границы --from и --to")
            return exclude, month_period(args.month)
    except ValueError as exc:
        parser.error(str(exc))
    first = args.first or START.date()
    last = args.last or DEFAULT_PERIOD.last_day
    if not START.date() <= first <= last <= DEFAULT_PERIOD.last_day:
        parser.error("Нужен непустой период в пределах 01–27.12.2026 UTC")
    return exclude, Period(
        datetime.combine(first, time.min, tzinfo=UTC),
        datetime.combine(last + timedelta(days=1), time.min, tzinfo=UTC),
    )


def main(argv: Sequence[str] | None = None) -> int:
    exclude, period = _parse_args(argv)
    return asyncio.run(_run(exclude, period))


if __name__ == "__main__":
    # SQL-эхо отдельного процесса не должно попадать в поток JSON.
    engine.echo = False
    raise SystemExit(main())
