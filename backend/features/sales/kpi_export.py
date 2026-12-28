"""KPI 4 продаж, строка 33. Этап 2 — обезличенная выгрузка JSON.

Основа 73e7fe938635. Категории и даты сверены с f7ba48a06a10.
Запуск из корня проекта без установки дополнительного модуля:
python - --from 2026-12-01 --to 2026-12-27 < backend/features/sales/kpi_export.py
Исключения: --exclude agent:12,first_letter:34 или --exclude 56.
Номер без категории исключается во всех категориях.

Порядок — время результата в UTC, затем его ID. Берём каждый N-й,
начиная с N-го, максимум десять. Для резерва повторяем на остатке.
Границы периода включительны в UTC. Для агента отсчёт с 10 декабря.
Подключение приложения через SessionFactory, снимок REPEATABLE READ, READ ONLY.
В stdout поступает один JSON после завершения чтения и маскирования.
При ошибке схемы имена отсутствующих объектов сообщаются в stderr.
Счётчик total учитывает исключения, shortage показывает недобор основной десятки.
Проверка и продолжение — изолированный pytest tests/test_sales_kpi_export.py,
сверка запуска через stdin, исключений на заполненном стенде, маскирования
адресов с локальной частью в кавычках и доменными литералами IPv4 и IPv6,
резерва и отказа при неполной схеме.
Рабочие данные в журнал не пишутся.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import unicodedata
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import DraftStatus, Stage
from backend.features.core.models.agent import AgentDraftModel, AgentSettingsModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.letters.chain import FIRST_STEP, MAX_STEPS
from backend.features.letters.masking import EMAIL_RE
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


TITLES = {
    Group.SEGMENT_JUDGE: "Оценка сегмента",
    Group.FIRST_LETTER: "Первое письмо",
    Group.FOLLOWUP: "Последующие письма",
    Group.CLASSIFIER: "Классификация ответов",
    Group.AGENT: "Черновики агента",
}


@dataclass(frozen=True, slots=True)
class Period:
    start: datetime = START
    stop: datetime = STOP

    @property
    def agent_start(self) -> datetime:
        return max(self.start, AGENT_START)

    @property
    def last_day(self) -> date:
        return self.stop.date() - timedelta(days=1)


DEFAULT_PERIOD = Period()


@dataclass(frozen=True, slots=True)
class KpiRow:
    group: Group
    result_id: int
    at: datetime
    site: str | None = None
    verdict: str | None = None
    step: int | None = None
    subject: str | None = None
    letter: str | None = None
    reply: str | None = None
    kind: str | None = None
    draft: str | None = None
    final_body: str | None = None
    actual_letter: str | None = None
    issues: tuple[str, ...] = ()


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


def _present(value: str | None) -> str | None:
    return value if value and value.strip() else None


async def _judges(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    verdict = SalesSegmentVerdictModel
    query = (
        select(verdict.id, verdict.created_at, verdict.verdict, DomainModel.host)
        .outerjoin(DomainModel, DomainModel.id == verdict.domain_id)
        .where(
            verdict.created_at >= period.start,
            verdict.created_at < period.stop,
            verdict.verdict.in_((Lane.ACCEPT, Lane.REVIEW, Lane.REJECT)),
        )
    )
    return [
        KpiRow(
            Group.SEGMENT_JUDGE,
            key,
            at,
            site=_present(host),
            verdict=decision,
            issues=() if _present(host) else ("Нет сайта",),
        )
        for key, at, decision, host in (await session.execute(query)).tuples()
    ]


async def _letters(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    message = MessageModel
    query = (
        select(message.id, message.sent_at, message.step, message.subject, message.body)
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
    rows = []
    for key, at, step, subject, body in (await session.execute(query)).tuples():
        if at is None:
            continue
        issues = []
        if not _present(subject):
            issues.append("Нет темы письма")
        if not _present(body):
            issues.append("Нет текста письма")
        rows.append(
            KpiRow(
                Group.FIRST_LETTER if step == FIRST_STEP else Group.FOLLOWUP,
                key,
                at,
                step=step,
                subject=_present(subject),
                letter=_present(body),
                issues=tuple(issues),
            )
        )
    return rows


async def _replies(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    reply = ReplyModel
    query = select(reply.id, reply.created_at, reply.raw_body, reply.model_parse).where(
        reply.created_at >= period.start,
        reply.created_at < period.stop,
        reply.model_parse.is_not(None),
    )
    rows = []
    for key, at, body, parsed in (await session.execute(query)).tuples():
        if not isinstance(parsed, dict) or parsed.get("stage") != Stage.SALES.value:
            continue
        kind = parsed.get("kind")
        if isinstance(kind, str) and kind in MODEL_KINDS:
            rows.append(
                KpiRow(
                    Group.CLASSIFIER,
                    key,
                    at,
                    reply=_present(body),
                    kind=kind,
                    issues=() if _present(body) else ("Нет текста входящего ответа",),
                )
            )
    return rows


def _agent_row(
    draft: AgentDraftModel,
    message: MessageModel | None,
    stage: Stage | None,
    period: Period = DEFAULT_PERIOD,
) -> KpiRow | None:
    issues = []
    original = _present(draft.body)
    if original is None:
        issues.append("Нет текста черновика")
    final = actual = None
    if draft.status == DraftStatus.SENT:
        # settle_sent закрывает черновик и при ручном ответе из переписки.
        if draft.decided_by != AUTOPILOT:
            return None
        final = _present(draft.final_body)
        if message is None or message.id != draft.sent_message_id:
            issues.append("Нет связанного письма")
        elif stage != Stage.SALES or message.answers_reply_id != draft.reply_id:
            issues.append("Не подтверждена связь с ответом продаж")
        elif message.sent_at is None or message.sent_at >= period.stop:
            issues.append("Отправка к контрольной дате не подтверждена")
        else:
            actual = _present(message.body)
            if actual is None:
                issues.append("Нет текста отправленного письма")
            elif final is None:
                issues.append("Нет итогового текста решения по черновику")
            elif actual.strip() != final.strip():
                issues.append("Итог решения отличается от отправленного письма")
    else:
        issues.append("Нет подтверждённой отправки черновика")
    return KpiRow(
        Group.AGENT,
        draft.id,
        draft.created_at,
        draft=original,
        final_body=final,
        actual_letter=actual,
        issues=tuple(issues),
    )


async def _agents(session: AsyncSession, period: Period = DEFAULT_PERIOD) -> list[KpiRow]:
    draft = AgentDraftModel
    query = (
        select(draft, MessageModel, CampaignModel.stage)
        .select_from(draft)
        .join(AgentSettingsModel, AgentSettingsModel.id == draft.settings_id)
        .outerjoin(MessageModel, MessageModel.id == draft.sent_message_id)
        .outerjoin(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .where(
            AgentSettingsModel.stage == Stage.SALES,
            draft.created_at >= period.agent_start,
            draft.created_at < period.stop,
        )
    )
    rows = []
    for item, message, stage in (await session.execute(query)).tuples():
        row = _agent_row(item, message, stage, period)
        if row is not None:
            rows.append(row)
    return rows


class SchemaError(RuntimeError):
    """В видимой схеме отсутствуют объекты, необходимые запросам."""


async def _check_schema(session: AsyncSession) -> None:
    # Запрос агента загружает обе ORM-модели целиком.
    required = {
        "sales_segment_verdicts": {"id", "created_at", "verdict", "domain_id"},
        "domains": {"id", "host"},
        "campaigns": {"id", "stage"},
        "messages": {column.name for column in MessageModel.__table__.columns},
        "replies": {"id", "created_at", "raw_body", "model_parse"},
        "agent_settings": {"id", "stage"},
        "agent_drafts": {column.name for column in AgentDraftModel.__table__.columns},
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


# Доменные литералы скрываем вместе с локальной частью до обработки телефонов.
_DOMAIN_LITERAL = r"\[[^\[\]\r\n]+\]"
_QUOTED_ADDRESS = re.compile(rf'"(?:[^"\\\r\n]|\\.)*"@(?:{_DOMAIN_LITERAL}|[\w-]+(?:\.[\w-]+)*)')
_ADDRESS = re.compile(
    r"(?<![\w.!#$%&'*+/=?^`{|}~-])[\w.!#$%&'*+/=?^`{|}~-]+@"
    rf"(?:{_DOMAIN_LITERAL}|[\w.-]+)"
)
_PHONE = re.compile(r"(?:\+\s*)?[(\[]?\d(?:[\s()./\[\]\-‐‑‒–—]*\d){6,}")


def _mask(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = unicodedata.normalize("NFKC", value)
    visible = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    hidden = _QUOTED_ADDRESS.sub("[адрес]", visible)
    hidden = _ADDRESS.sub("[адрес]", hidden)
    hidden = EMAIL_RE.sub("[адрес]", hidden)
    return _PHONE.sub("[телефон]", hidden)


def _item(row: KpiRow) -> dict[str, object]:
    return {
        "result_id": row.result_id,
        "date": row.at.astimezone(UTC).date().isoformat(),
        "verdict": _mask(row.verdict),
        "kind": _mask(row.kind),
        "issues": [_mask(issue) for issue in row.issues],
        "site": _mask(row.site),
        "subject": _mask(row.subject),
        "letter": _mask(row.letter),
        "reply": _mask(row.reply),
        "draft": _mask(row.draft),
        "final_body": _mask(row.final_body),
        "actual_letter": _mask(row.actual_letter),
    }


def export_json(samples: dict[Group, Sample], period: Period = DEFAULT_PERIOD) -> str:
    categories = [
        {
            "code": group.value,
            "title": TITLES[group],
            "total": sample.available,
            "step": _stride(sample.available),
            "shortage": sample.missing,
            "items": [_item(row) for row in sample.primary],
            "reserve": [_item(row) for row in sample.reserve],
        }
        for group, sample in samples.items()
    ]
    payload = {
        "period": {"from": period.start.date().isoformat(), "to": period.last_day.isoformat()},
        "categories": categories,
    }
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
    parser = argparse.ArgumentParser(description="KPI 4 продаж за 01–27.12.2026 UTC")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=START.date())
    parser.add_argument(
        "--to", dest="last", type=date.fromisoformat, default=DEFAULT_PERIOD.last_day
    )
    parser.add_argument("--exclude", action="append", default=[], metavar="[CATEGORY:]ID,...")
    args = parser.parse_args(argv)
    if not START.date() <= args.first <= args.last <= DEFAULT_PERIOD.last_day:
        parser.error("Нужен непустой период в пределах 01–27.12.2026 UTC")
    period = Period(
        datetime.combine(args.first, time.min, tzinfo=UTC),
        datetime.combine(args.last + timedelta(days=1), time.min, tzinfo=UTC),
    )
    try:
        exclude = parse_exclusions(args.exclude)
    except ValueError as exc:
        parser.error(str(exc))
    return exclude, period


def main(argv: Sequence[str] | None = None) -> int:
    exclude, period = _parse_args(argv)
    return asyncio.run(_run(exclude, period))


if __name__ == "__main__":
    # SQL-эхо отдельного процесса не должно попадать в поток JSON.
    engine.echo = False
    raise SystemExit(main())
