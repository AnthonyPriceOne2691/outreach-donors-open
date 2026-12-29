"""События доставки от почтовой платформы.

Третья и последняя ручка наружу без пропуска — и единственная, где
чужой запрос может **остановить нашу рассылку**: событие о недоставке
двигает статус письма, а серия таких паркует домен. Поэтому проверка
здесь строже, чем у приёма ответов: подпись платформы, а не секрет.

**Отвечаем 200 всему, что приняли.** Платформа повторяет доставку
на любой не-2xx, и отказ на событии, которое мы всё равно не разберём,
превращается в бесконечный поток повторов. Не-2xx остаётся для двух
случаев: подпись не сошлась (это не наш корреспондент) и не смогли
сохранить (повтор действительно нужен).

**Тело читается сырым и не больше потолка** (`api/body.py`). Подпись считается
по байтам запроса, и разбор в модель до проверки означал бы проверку не того,
что подписано; а без потолка у чтения тело без объявленного размера ложилось бы
в память целиком ещё до подписи.

**Ящик встал на паузу сам — тревога человеку** (`outreach/autopause.py`): после фиксации
и после ответа платформе — Telegram, задумавшийся на свой таймаут, не держит её вебхук.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response, status
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.body import body_within
from backend.api.deps import db_session
from backend.api.events.schemas import Taken
from backend.config import outreach as cfg
from backend.features.core.domain import Stage
from backend.features.core.models.outreach import EVENT_ID_LENGTH
from backend.features.letters.events import DeliveryEvent, apply_events
from backend.features.outreach import autopause, domain_day
from backend.shared import queue
from backend.shared.database.ids import storable
from backend.shared.webhook_signature import SignatureError, verify_any

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/events", tags=["события доставки"])

#: Потолок тела: платформа шлёт события пачками до тысячи штук.
MAX_BODY_BYTES = 5 * 1024 * 1024

#: Мягкий отказ — адрес живой, ящик переполнен или сервер занят.
#: Хоронить контакт по нему нельзя: завтра письмо уйдёт.
SOFT_BOUNCE = "blocked"


@router.post("/delivery", response_model=Taken, summary="События доставки от платформы")
async def take_events(
    request: Request,
    response: Response,
    later: BackgroundTasks,
    signature: str | None = Header(default=None, alias="X-Twilio-Email-Event-Webhook-Signature"),
    timestamp: str | None = Header(default=None, alias="X-Twilio-Email-Event-Webhook-Timestamp"),
    session: AsyncSession = Depends(db_session),
) -> Taken:
    """Принять пачку событий."""
    body = await body_within(request, MAX_BODY_BYTES)
    if body is None:
        logger.warning("события доставки: тело больше потолка — отказ до подписи")
        response.status_code = status.HTTP_413_CONTENT_TOO_LARGE
        return Taken(accepted=False, reason="Пачка событий больше допустимого размера")

    try:
        verify_any(
            payload=body,
            timestamp=timestamp or "",
            signature=signature or "",
            # Адрес вебхука один, а учёток платформы бывает несколько — у
            # направления своя: событие подписано ключом своей учётки.
            public_keys=cfg.events_public_keys(stage.value for stage in Stage),
        )
    except SignatureError as exc:
        # Не «повторите позже»: это не наш корреспондент.
        logger.warning("события доставки: отказано — %s", exc)
        response.status_code = status.HTTP_403_FORBIDDEN
        return Taken(accepted=False, reason=str(exc))

    try:
        payload = json.loads(body)
    except ValueError:
        logger.warning("события доставки: тело не разобрано как JSON")
        return Taken(accepted=False, reason="Тело не разобрано как JSON")

    events = _events_of(payload)
    report = await apply_events(session, events)
    await session.commit()
    if report.domain_events:
        later.add_task(_record_domains, report.domain_events)
    later.add_task(autopause.tell, report.pauses)

    return Taken(
        accepted=True,
        delivered=report.delivered,
        bounced=report.bounced,
        complained=report.complained,
        deferred=report.deferred,
        unknown=report.unknown,
        paused=report.paused_domains,
    )


def _record_domains(groups: dict[str, list[DeliveryEvent]]) -> None:
    """FastAPI выполняет синхронную фоновую задачу в отдельном потоке после ответа."""
    try:
        with queue.connection() as redis:
            for domain, events in groups.items():
                counts = domain_day.record_events(redis, domain, events)
                for kind, count in counts.items():
                    logger.info("Новые отказы домена %s — %s: %d", domain, kind, count)
    except (RedisError, OSError, domain_day.DayError, ValueError) as exc:
        logger.warning(
            "Учёт отказов доменов в Redis не завершён (%s). Статусы писем сохранены",
            type(exc).__name__,
        )


def _events_of(payload: Any) -> list[DeliveryEvent]:
    """Разбор пачки. Непонятное событие пропускается молча — платформа
    добавляет свои типы, и падать на незнакомом значит терять пачку
    целиком из-за одной строки в ней."""
    if not isinstance(payload, list):
        return []
    return [event for row in payload if (event := _one(row)) is not None]


def _one(row: Any) -> DeliveryEvent | None:
    if not isinstance(row, dict):
        return None
    kind = str(row.get("event") or "").strip().lower()
    if not kind:
        return None
    return DeliveryEvent(
        kind=kind,
        message_id=_number(row.get("message_id")),
        email=str(row.get("email") or ""),
        reason=_reason(row),
        soft=str(row.get("type") or "").strip().lower() == SOFT_BOUNCE,
        at=_moment(row.get("timestamp")),
        event_id=_event_id(row.get("sg_event_id")),
        attempt=_attempt(row.get("attempt")),
        status=_code(row.get("status")),
    )


def _event_id(raw: Any) -> str | None:
    """Номер события у платформы: по нему журнал здоровья ящика узнаёт повтор пачки.
    Нет, не строка, пустой или длиннее колонки журнала — `None`, и событие идёт, как шло
    без номера: без отсева повтора, но и без отказа всей пачке."""
    text = raw.strip() if isinstance(raw, str) else ""
    return text if 0 < len(text) <= EVENT_ID_LENGTH else None


def _number(raw: Any) -> int | None:
    """Целое из поля события: наш номер письма из `custom_args` или номер попытки отсрочки
    (`attempt`). Платформа отдаёт их строкой на верхнем уровне события.

    Разбор без исключения намеренно: гейт `silent-except` прав —
    «не число» здесь не ошибка, а обычное дело (события приходят
    и по письмам, которых мы не отправляли), и прятать это в `except`
    значит однажды спрятать там же настоящую поломку.
    """
    text = str(raw if raw is not None else "").strip()
    return int(text) if text.isdigit() else None


def _attempt(raw: Any) -> int | None:
    """Номер попытки отсрочки — в пределах колонки письма: больше `integer` — не номер, а ошибка,
    и переполнение уронило бы всю пачку пятисоткой, которую платформа повторяла бы без конца."""
    number = _number(raw)
    return number if number is not None and storable(number) else None


def _moment(raw: Any) -> datetime | None:
    """Когда платформа это сделала: `timestamp` — секунды Unix. Не число — пусто,
    и событие датируется приходом. Десять цифр — до 2286 года: длиннее — не время,
    а ошибка, и `fromtimestamp` уронил бы на ней всю пачку."""
    text = str(raw if raw is not None else "").strip()
    return datetime.fromtimestamp(int(text), UTC) if text.isdigit() and len(text) <= 10 else None


def _reason(row: dict[str, Any]) -> str | None:
    """Ответ почты: у отказа — `reason`, у отсрочки — `response` (таблица полей платформы
    называет `reason` и у неё, пример события — `response`); нет слов — хотя бы код."""
    reason = row.get("reason") or row.get("response") or row.get("status")
    return str(reason) if reason else None


def _code(raw: Any) -> str | None:
    """Расширенный код SMTP события («4.4.1»): вид причины по нему, когда слов нет. Не строка
    или пусто — `None`; длиннее десяти знаков — не код."""
    text = raw.strip() if isinstance(raw, str) else ""
    return text if 0 < len(text) <= 10 else None
