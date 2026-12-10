"""Сторож почты этапов, чья политика его просит (Ф4, срез 4.5b; у продаж).

Четыре тишины, которых общий сторож (`silence.py`) не видит, — каждая «при X не может
быть Y», как у него:

- **ящик молчит:** письма переписки ждут его дольше `QUIET_MINUTES`, а с ящика за это время
  не ушло ничего. Ждут — подошедшие, которых проход добивок не забрал, и те, кому после
  последнего письма ящика отказала почта. Ждать по замыслу — окна получателя, паузы ящика между
  письмами, его потолков — не тишина: такие добивки проход переносит в будущее за один проход
  (17.11.2026: пока их откладывали порциями, сторож успел принять это за молчание ящиков);
- **ящик выбыл:** выключен, на паузе, удалён или его домен на паузе — правило отправки
  (`letters/mailbox.silence_of`), — а письма переписок (добивки по сроку, ответы в очереди)
  ждут именно его: с другого ящика они не уйдут. Тревога по смене состояния — от первого
  прохода после того, как ящик выбыл;
- **отправить некому:** первые письма этапа в очереди, а писать нечем — ни одного
  включённого ящика на домене, открытом для этапа (правило фильтра отправки: без паузы,
  выдержки и строки за другим направлением). Закрывает только выдержка домена — повода для
  беспокойства нет: она кончится сама, и письма пойдут (пометка, `alarms.Concern`);
- **все на паузе:** у направления ни одного пишущего ящика.

**Срок тревоги — по ТЗ, от минуты, когда ящик перестал отправлять**: ящик выбыл —
тревога с ближайшим проходом сторожа (раз в `workers/reaper.WATCHDOG_INTERVAL_SEC`, 2 мин);
ящик молчит — порог `QUIET_MINUTES` плюс проход. Своё молчание автоотправка первых писем
сторожит сама.

Модуль продаж не ответил о политике — тоже тревога, и проход идёт дальше (договор моста).
Запрос сторожа упал в базе — тревога «сторож этапа не досчитал»: проверка этапа идёт в своей
точке сохранения, и остальные этапы и правила сторожа тишины проверяются как обычно.
Тревоги уходят в Telegram по смене состояния (`alarm_feed.py`).

**Этапы — те, что видит спрашивающий** (`stages`, решение Anthony 10.10.2026, П2б): тревог
о почте продаж без права «Продажи» на экране нет, и модуль продаж о политике тогда не
спрашивается. Тревога несёт свой этап (`Alarm.stage`). Фоновый проход — все этапы.

**Этап в заголовке — словом** («Очередь продаж есть — отправить некому», `alarms.STAGE_GENITIVE`),
код этапа — только в коде тревоги: заголовок стоит полосой над вкладками «Продаж» и уходит в
Telegram (ревью стыков R7, 7.1).
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

# Мост к модулю продаж — под своим именем: `stages` здесь — этапы, которые видит спрашивающий.
from backend.features.core import stages as mail_bridge
from backend.features.core.domain import STAGE_GENITIVE, MessageStatus, SenderStatus, Stage
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    SenderModel,
    SendingDomainModel,
)
from backend.features.letters import followup_refusal, mailbox
from backend.features.letters.chain import ANSWER_STEP, CHAINABLE, FIRST_STEP, MAX_STEPS
from backend.features.ops.alarms import (
    Alarm,
    Concern,
    Kind,
    cause,
    direction,
    no_cause,
    senders_screen,
)
from backend.features.outreach import limits
from backend.features.outreach.repository import followup_pending

logger = logging.getLogger(__name__)

#: Сколько письмо переписки может ждать своего ящика, прежде чем ящик «молчит». Проход добивок
#: идёт раз в минуту: подошедшую он отдаёт почте или переносит её срок в будущее (окно, пауза,
#: потолки ящика) — с ящика письмо за проход, отложенные все разом, — и десять минут с поломкой
#: не путаются. Срок тревоги задан ТЗ: порог, проход сторожа и опрос провайдеров до их
#: таймаутов укладываются в него с запасом (`workers/reaper.WATCHDOG_INTERVAL_SEC`).
QUIET_MINUTES = 10

#: Пометки, общие у нескольких мест правила. Модуль продаж о политике не ответил — сторож этапа
#: слеп. Ящик выбыл — письма его переписок с другого не уйдут; удалён — не уйдут никогда.
#: Отправить некому — и не выдержка, которая кончится сама (`_nobody`).
BLIND_POLICY = cause(
    "сторож почты направления не видит его ящиков", "найти причину в журнале сервера"
)
RETIRED = cause(
    "письма его переписок с другого ящика не уйдут", "включить ящик или снять его домен с паузы"
)
DELETED = cause(
    "добивки переписок удалённого ящика не уйдут ни с какого другого",
    "решить по этим перепискам вручную",
)
NOBODY = cause(
    "первые письма направления не уходят",
    "включить ящик или открыть его домен для направления на экране «Домены рассылки»",
)


async def alarms(session: AsyncSession, now: datetime, *, stages: Collection[Stage]) -> list[Alarm]:
    """Тревоги почты этапов со сторожем в политике — этапов, которые видит спрашивающий
    (`stages`); умолчания нет (ревью продаж к #304). Несохранённое вызывающего сбрасывается
    до проверок: его сбой всплывает как есть, а не тревогой «сторож этапа не досчитал»."""
    await session.flush()
    found: list[Alarm] = []
    for stage in (one for one in Stage if one in stages):
        whose = STAGE_GENITIVE[stage]
        try:
            policy = await mail_bridge.mail_policy(session, stage, f"Сторож почты {whose}")
        except mail_bridge.SalesNotConnectedError as exc:
            logger.info("сторож почты: %s", exc)
            title = f"Политика почты {whose} не получена"
            code = f"no-policy:{stage.value}"
            found.append(
                Alarm(code=code, title=title, detail=str(exc), stage=stage, concern=BLIND_POLICY)
            )
            continue
        if policy.watch:
            found += await _counted(session, stage, now)
    return found


async def _counted(session: AsyncSession, stage: Stage, now: datetime) -> list[Alarm]:
    """Тревоги этапа — или одна, «сторож этапа не досчитал»: запрос упал в базе. Этап считается
    в своей точке сохранения — упавший запрос не прерывает транзакцию сторожа, и остальные
    этапы и правила идут дальше; трасса — в журнале, причина — в тревоге."""
    try:
        async with session.begin_nested():
            return await _of_stage(session, stage, now)
    except SQLAlchemyError as exc:
        logger.warning("сторож почты «%s»: запрос упал в базе", stage.value, exc_info=True)
        return [_not_counted(stage, exc)]


def _not_counted(stage: Stage, exc: SQLAlchemyError) -> Alarm:
    """Тревога «сторож этапа не досчитал» — с первой строкой ошибки базы (SQL — в журнале)."""
    lines = str(exc).strip().splitlines()
    reason = lines[0] if lines else type(exc).__name__
    return Alarm(
        code=f"watch-failed:{stage.value}",
        title=f"Сторож почты {STAGE_GENITIVE[stage]} не досчитал",
        detail=(
            f"Запрос сторожа упал в базе: {reason}. Остальные этапы и правила сторож проверил; "
            "трасса — в журнале"
        ),
        stage=stage,
        concern=cause("почта направления осталась без сторожа", "найти трассу в журнале сервиса"),
    )


async def _of_stage(session: AsyncSession, stage: Stage, now: datetime) -> list[Alarm]:
    boxes = (
        await session.scalars(
            select(SenderModel).where(SenderModel.stage == stage).order_by(SenderModel.id)
        )
    ).all()
    writing = [box for box in boxes if box.enabled and box.status is not SenderStatus.PAUSED]
    found = [alarm for box in boxes if (alarm := await _of_box(session, box, now)) is not None]
    found += await _deleted(session, stage, now)
    if boxes and not writing:
        found.append(
            Alarm(
                code=f"all-paused:{stage.value}",
                title=f"Все ящики {STAGE_GENITIVE[stage]} на паузе",
                detail=f"Ящиков {len(boxes)}, пишущих нет: письма направления стоят",
                stage=stage,
                concern=cause(
                    "письма направления стоят",
                    "разобрать причину пауз и включить ящик на экране «Домены рассылки»",
                ),
                kind=Kind("Все ящики направления на паузе", "Пишущих ящиков нет: письма стоят"),
                item=direction(stage),
                brief=f"ящиков {len(boxes)}",
                screen=senders_screen(stage),
            )
        )
    queued = await session.scalar(
        select(func.count(MessageModel.id))
        .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .where(
            CampaignModel.stage == stage,
            MessageModel.status == MessageStatus.QUEUED,
            MessageModel.step == FIRST_STEP,
        )
    )
    if queued and (shut := await _shut(session, stage, writing, now)) is not None:
        found.append(
            Alarm(
                code=f"nobody-to-send:{stage.value}",
                title=f"Очередь {STAGE_GENITIVE[stage]} есть — отправить некому",
                detail=(
                    f"В очереди {queued} первых писем, а пишущего ящика на открытом домене нет: "
                    "ящики выключены или домен на паузе, на выдержке, записан за другим "
                    "направлением. Что с доменом — на экране «Домены рассылки»"
                ),
                stage=stage,
                concern=_nobody(shut, stage, now),
                kind=Kind(
                    "Очередь есть — отправить некому",
                    "Первые письма в очереди, а пишущего ящика на открытом домене нет: ящики "
                    "выключены или домен на паузе, на выдержке, записан за другим направлением",
                ),
                item=direction(stage),
                brief=f"первых писем в очереди: {queued}",
                screen=senders_screen(stage),
            )
        )
    return found


async def _shut(
    session: AsyncSession, stage: Stage, writing: list[SenderModel], now: datetime
) -> list[SendingDomainModel] | None:
    """Домены пишущих ящиков, закрытые для этапа, — или `None`, если есть пишущий ящик на
    открытом домене: правило фильтра отправки (`limits.domain_shut` — чужое направление, пауза,
    выдержка; лимиты дня — не поломка)."""
    rows = await session.scalars(
        select(SendingDomainModel).where(
            SendingDomainModel.domain.in_([box.domain for box in writing])
        )
    )
    shut = [row for row in rows if limits.domain_shut(row, stage, now) is not None]
    closed = {row.domain for row in shut}
    return None if any(box.domain not in closed for box in writing) else shut


def _nobody(shut: list[SendingDomainModel], stage: Stage, now: datetime) -> Concern:
    """Пометка «отправить некому»: домен пишущего ящика закрыт только выдержкой — она кончится
    сама, и письма пойдут: повода нет. Иначе ящики выключены, домен на паузе или записан за
    другим направлением — это само не пройдёт."""
    young = [
        row
        for row in shut
        if (limits.domain_shut(row, stage, now) or "").startswith(limits.DOMAIN_YOUNG)
    ]
    if not young:
        return NOBODY
    first = min(young, key=lambda row: row.young_until or now)
    until = f"{first.young_until or now:%d.%m %H:%M} UTC"
    return no_cause(
        f"домен {first.domain} на выдержке до {until}, и письма пойдут, когда она кончится"
    )


async def _of_box(session: AsyncSession, box: SenderModel, now: datetime) -> Alarm | None:
    """Ящик выбыл — не ждут ли его письма переписок; пишет — не молчит ли он."""
    silent = await mailbox.silence_of(session, box, gone=box.email)
    if silent is None:
        return await _quiet(session, box, now)
    return await _retired(session, box.stage, box, silent, now)


async def _deleted(session: AsyncSession, stage: Stage, now: datetime) -> list[Alarm]:
    """Ящик переписки удалён: письма этапа ушли с ящика, которого больше нет, и их добивки ждут."""
    silent = await mailbox.silence_of(session, None, gone="первого письма") or ""
    alarm = await _retired(session, stage, None, silent, now)
    return [] if alarm is None else [alarm]


async def _retired(
    session: AsyncSession, stage: Stage, box: SenderModel | None, silent: str, now: datetime
) -> Alarm | None:
    """Ящик выбыл, а письма переписок ждут именно его — тревога со словами отказа отправки
    (`silent`). Код — ящик, а не число писем: число меняется, а тревога — одна, пока ящик
    не вернулся или ждать стало нечего (`alarm_feed.py`). `box` пусто — ящик удалён."""
    scheduled, due = await _followups(session, stage, box, now)
    answers = 0 if box is None else await _answers(session, box)
    if not scheduled + answers:
        return None
    if box is None:
        code = f"retired-box:deleted:{stage.value}"
        title = f"Ящик переписки удалён — {direction(stage)}"
    else:
        code, title = f"retired-box:{box.email}", f"Ящик {box.email} выбыл"
    return Alarm(
        code=code,
        title=title,
        detail=(
            f"Писем переписки ждут его: {scheduled + answers} — добивок {scheduled} (срок уже "
            f"наступил у {due}), ответов {answers}. {silent}"
        ),
        stage=stage,
        concern=DELETED if box is None else RETIRED,
        kind=Kind(
            f"Выбыли ящики {STAGE_GENITIVE[stage]}",
            "Ящики выключены, на паузе или удалены, или их домен на паузе, а письма их переписок "
            "ждут именно их: с другого ящика они не уйдут",
        ),
        item="удалённый ящик" if box is None else box.email,
        brief=f"писем ждут: {scheduled + answers}",
        screen=senders_screen(stage),
    )


async def _followups(
    session: AsyncSession, stage: Stage, box: SenderModel | None, now: datetime
) -> tuple[int, int]:
    """Добивки, которые уйдут только с этого ящика: срок назначен у письма, ушедшего с него
    (с ящика предыдущего письма уходит добивка, `followups.Claimed.sender_id`), — все и те, чей
    срок уже наступил. `box` пусто — ящик удалён: письма этапа с пустым ящиком."""
    own = (
        MessageModel.sender_id == box.id
        if box is not None
        else MessageModel.sender_id.is_(None)
        & MessageModel.campaign_id.in_(select(CampaignModel.id).where(CampaignModel.stage == stage))
    )
    total, due = (
        await session.execute(
            select(
                func.count(MessageModel.id),
                func.count(MessageModel.id).filter(MessageModel.next_action_at <= now),
            ).where(
                own,
                MessageModel.status.in_(CHAINABLE),
                MessageModel.step < MAX_STEPS - 1,
                MessageModel.next_action_at.is_not(None),
            )
        )
    ).one()
    return int(total), int(due)


async def _answers(session: AsyncSession, box: SenderModel) -> int:
    """Ответы в очереди, которые уйдут только с этого ящика: ящик переписки — ящик её первого
    письма (`answers._thread_sender`). В переписку удалённого ящика ответ не заводится — отказ
    на кнопке."""
    threads = select(MessageModel.thread_id).where(
        MessageModel.step == FIRST_STEP, MessageModel.sender_id == box.id
    )
    found = await session.scalar(
        select(func.count(MessageModel.id)).where(
            MessageModel.step >= ANSWER_STEP,
            MessageModel.status == MessageStatus.QUEUED,
            MessageModel.thread_id.in_(threads),
        )
    )
    return int(found or 0)


async def _quiet(session: AsyncSession, box: SenderModel, now: datetime) -> Alarm | None:
    """Письма переписки ждут ящик дольше `QUIET_MINUTES`, а с него не ушло ничего: подошедшие, которых
    проход не забрал (`_overdue`), и те, кому почта отказала после последнего письма ящика
    (`_refused`)."""
    edge = now - timedelta(minutes=QUIET_MINUTES)
    waiting = await _overdue(session, box, edge) + await _refused(session, box, edge)
    if not waiting:
        return None
    if await session.scalar(
        select(MessageModel.id).where(MessageModel.sender_id == box.id, MessageModel.sent_at > edge)
    ):
        return None
    return Alarm(
        code=f"quiet-box:{box.email}",
        title=f"Ящик {box.email} молчит",
        detail=(
            f"{waiting} писем переписки ждут его дольше {QUIET_MINUTES} минут, а с него "
            "не ушло ничего: проход добивок не идёт или ящик упёрся в отказы почты"
        ),
        stage=box.stage,
        concern=cause(
            "переписки ящика стоят",
            "проверить, идёт ли проход добивок и не отказывает ли почта ящику",
        ),
        kind=Kind(
            f"Молчат ящики {STAGE_GENITIVE[box.stage]}",
            f"Письма переписки ждут эти ящики дольше {QUIET_MINUTES} минут, а с них не ушло "
            "ничего: проход добивок не идёт или ящики упёрлись в отказы почты",
        ),
        item=box.email,
        brief=f"писем ждут: {waiting}",
        screen=senders_screen(box.stage),
    )


async def _overdue(session: AsyncSession, box: SenderModel, edge: datetime) -> int:
    """Добивки ящика, чей срок прошёл раньше `edge`, а проход их не забрал, — условием захвата
    (`followup_pending`). Отложенные по замыслу — окно получателя, пауза и потолки ящика — проход
    переносит в будущее за один проход (`letters/followups.send_due`), так что срок в прошлом дольше
    `QUIET_MINUTES` — это проход, который не идёт или не доходит до ящика."""
    found = await session.scalar(
        select(func.count(MessageModel.id)).where(
            MessageModel.sender_id == box.id,
            *followup_pending(),
            MessageModel.next_action_at <= edge,
        )
    )
    return int(found or 0)


async def _refused(session: AsyncSession, box: SenderModel, edge: datetime) -> int:
    """Добивки переписок ящика, чью последнюю попытку почта отклонила раньше `edge`
    (`letters/followup_refusal.py`), и с тех пор с ящика не ушло ни одно письмо: срок такой добивки —
    через час, но ждёт она ящик. Отказ до последнего ушедшего письма — не тишина: ящик с тех пор
    писал, и добивка ждёт своего часа, а не ящика."""
    threads = select(MessageModel.thread_id).where(
        MessageModel.step == FIRST_STEP, MessageModel.sender_id == box.id
    )
    last = (
        select(func.max(MessageModel.sent_at))
        .where(MessageModel.sender_id == box.id)
        .scalar_subquery()
    )
    found = await session.scalar(
        select(func.count(MessageModel.id)).where(
            followup_refusal.marked(),
            MessageModel.thread_id.in_(threads),
            MessageModel.updated_at <= edge,
            or_(last.is_(None), MessageModel.updated_at > last),
        )
    )
    return int(found or 0)
