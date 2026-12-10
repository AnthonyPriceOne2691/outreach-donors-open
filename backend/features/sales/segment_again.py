"""Повтор поиска адреса сайтам прогона, которые не ответили, — сам, когда срок настал.

Раньше сайт, не ответивший поиску, получал «сайт не ответил — повтор по
сроку» (общее правило `contacts/attempts.py`: следующий проход, через день, через неделю, затем
«адреса нет»), а проход адресов ставили только запуск и «Продолжить» — срок наступал, и никто не
искал. Теперь после каждого прохода прогона — и после сбоя тоже (`segment_jobs.run_once`) —
очередь получает задачу на самый ранний срок молчавших сайтов прогона (`plan`, `deferred.py`:
`enqueue_at` и планировщик воркера долгих задач продаж); срок — общего правила, но не раньше
`SALES_SEGMENT_AGAIN_MIN` минут после попытки (`segment_queue.retry_at`).

**Задача на срок только ставит проход** (`segment_jobs.due_again`): проход прогона идёт под
номером прогона (`segment_jobs.segment_job_id`), как «Продолжить», — один проход прогона за
раз, экран видит его идущим, а «Продолжить» в это время отвечает «уже идёт». Номер прогона
занят или идёт пересуд прогона — пропуск, и задача на срок — снова через
`SALES_SEGMENT_AGAIN_MIN` (`later`): идущий проход мог кончиться сбоем, не поставив своего.

**Что делает проход по сроку** (`segment_run.again`, `Again.DUE`): адрес — только сайтам «не
ответил», чей срок настал (`segment_queue.Retry`), и лиды — только из найденного этим проходом.
Ни выдачи, ни судьи, ни первого поиска принятым: первый поиск стоит денег, и запускает его
человек кнопкой «Найти адреса принятым». Платная ступень молчавшему сайту — по общему правилу: в
последний проход без ответа (`attempts.on_last_try`), только если она была в смете запуска, и не
больше её остатка (`segment_queue.paid_left`).

Срок — в базе: задачу, потерянную очередью, поставит следующий проход прогона, а отчёт называет
срок, «наступил» и даёт «Повторить сейчас» (`segment_waits.py`).

**Сайт, отложенный из-за домена, занятого другим прогоном** (`segment_leads.PUT_OFF`), — тем же
путём: срок — через `SALES_SEGMENT_AGAIN_MIN` после прохода, который его отложил (`put_off_due`), и
проход по сроку заводит ему лида без поиска адреса. Компанию тем временем занял лид другого
прогона — сайт уже не ждёт, и срока у него нет.

**После отказа провайдера — пауза** (ревью #426): платная часть повтора получила отказ (квота,
частота, сбой — `segment_paid.REFUSED_AT`) и остальных сайтов прохода не тронула, а их сроки уже
настали — без паузы задача вставала через минуту и упиралась в ту же стену. Проход по сроку — не
раньше `SALES_SEGMENT_AGAIN_MIN` после отказа: и срок задачи (`next_at`), и задача, пришедшая в
паузу (`segment_jobs.put_due`). «Повторить сейчас» паузу не ждёт: повтор решает человек.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.sales import deferred, segment_paid
from backend.features.sales.segment_leads import put_off_at, put_off_waiting
from backend.features.sales.segment_models import SalesSegmentRunModel
from backend.features.sales.segment_queue import SegmentContactQueue, least

#: Задача на срок — путём строкой: она ставит проход прогона под его номером.
TRIGGER = "backend.features.sales.segment_jobs.due_again"


def prefix(run_id: int) -> str:
    """Приставка номера задачи на срок у прогона; хвост — минута срока (`deferred.job_id`)."""
    return f"sales-segment-again-{run_id}-"


def paused_until(report: Mapping[str, Any]) -> datetime | None:
    """Конец паузы после отказа провайдера (шапка модуля): отказ плюс `SALES_SEGMENT_AGAIN_MIN`;
    отказа не было — пусто."""
    refused = segment_paid.refused_at(report)
    return None if refused is None else refused + least()


async def put_off_due(session: AsyncSession, run: SalesSegmentRunModel) -> datetime | None:
    """Когда проход по сроку возьмёт сайты доменов, отложенных проходом прогона
    (`segment_leads.PUT_OFF`): через `SALES_SEGMENT_AGAIN_MIN` после него; никто из них лида уже
    не ждёт — пусто."""
    at = put_off_at(run.report)
    if at is None or not await put_off_waiting(session, run):
        return None
    return at + least()


async def next_at(session: AsyncSession, run_id: int) -> datetime | None:
    """Самый ранний срок, когда прогон сам повторит проход: спросит молчавший сайт или заведёт лида
    сайту отложенного домена (`put_off_due`), — не раньше конца паузы после отказа провайдера
    (`paused_until`); ни тех, ни других — пусто."""
    run = await session.get(SalesSegmentRunModel, run_id)
    if run is None:
        return None
    terms = await SegmentContactQueue(session, run_id).silent_retries()
    if (put_off := await put_off_due(session, run)) is not None:
        terms = [*terms, put_off]
    return _after_pause(min(terms, default=None), run.report)


def _after_pause(when: datetime | None, report: Mapping[str, Any]) -> datetime | None:
    """Срок — не раньше конца паузы после отказа провайдера (`paused_until`)."""
    pause = paused_until(report)
    return when if when is None or pause is None else max(when, pause)


async def plan(
    session: AsyncSession, run_id: int, *, now: datetime, soonest: timedelta = deferred.SOONEST
) -> str | None:
    """Поставить задачу на самый ранний срок прогона (`next_at`), не раньше `soonest` от `now`.
    Номер поставленной; `None` — срока нет, задача на эту минуту уже стоит или очередь не
    ответила."""
    when = await next_at(session, run_id)
    if when is None:
        return None
    return deferred.plan(prefix(run_id), TRIGGER, when, run_id, now=now, soonest=soonest)


def later(run_id: int, *, now: datetime) -> str | None:
    """Срок пропущен (проход прогона или пересуд идёт, пауза после отказа провайдера): задача на
    срок — снова, через `SALES_SEGMENT_AGAIN_MIN` минут. Идущий проход поставит свой срок и сам —
    это страховка на случай, когда он кончится сбоем."""
    return deferred.plan(prefix(run_id), TRIGGER, now + least(), run_id, now=now)
