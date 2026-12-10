"""Решал ли в диалоге человек — и чем снят с ожидания ответ рекламодателя (02.12.2026).

«Кто и когда» у ответа (`replies.reviewed_by`, `reviewed_at`) ставит каждое решение по лиду: человек
взял его в работу или отправил в отказ (`lead_refusal.py`), модель отказала по виду ответа
(`reply_kind_pass.py`) — и модель припарковала лид: вместо человека ему пишет система, уточнение
предложения, напоминание по таймеру или переспрос пустого ответа (`lead_park.py`, слово решения —
`clarified`, `timer`, `empty_asked`). По
«кто и когда» «ждёт человека» считают все этапы: припаркованный лид ждёт ответа на письмо, а не
человека.

**Парковка — не решение человека** (`decided`). Где «кто и когда» читается как «в диалоге решал
человек» или «лид взят», наша метка не в счёт: отказ модели по новому ответу и переадресация её не
ждут, в CRM и в выгрузке припаркованный лид — не взятый. «Взять в работу» и «В отказ» снимают её
первой (`lead_refusal.lift_model_marks`). **Отказ модели — решение, как и до парковки**: новый отказ
модели и переадресацию в диалоге он останавливает по-прежнему, снимает его только «Взять в работу».

Своим модулем, а не в `lead_refusal.py`: слова решения читает и `ReplyRepository.open_lead`, а
`lead_refusal` сам стоит на репозитории.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, func, not_

from backend.features.core.domain import ReplyDecision
from backend.features.core.models.outreach import ReplyModel

#: Кто решил вместо человека — модель: отказ по виду ответа и парковка лида. Её решения снимает
#: человек (`lead_refusal.lift_model_marks`).
MODEL_BY = "модель"

#: Слова решения у парковки (`lead_park.py`): лиду пишет система, и он ждёт ответа на письмо.
PARKED = (
    ReplyDecision.CLARIFIED.value,
    ReplyDecision.TIMER.value,
    ReplyDecision.EMPTY_ASKED.value,
)

#: Чем лид уже решён — для отказа «взять» и «в отказ» словами (`ReplyRepository.open_lead`): как
#: решён и глагол того, кто решил. Слова решения нет — взят в работу.
_DONE: dict[str, str] = {
    ReplyDecision.REFUSED.value: "в отказе: отказал",
    ReplyDecision.CLARIFIED.value: "ждёт ответа на уточнение: решила",
    ReplyDecision.TIMER.value: "на таймере: решила",
    ReplyDecision.EMPTY_ASKED.value: "ждёт ответа на переспрос: решила",
}


def is_parked(reply: ReplyModel) -> bool:
    """Ответ припаркован моделью: лид ведёт письмо системы — уточнение, таймер или переспрос."""
    return reply.reviewed_by == MODEL_BY and reply.decision in PARKED


def parked() -> ColumnElement[bool]:
    """`is_parked` запросом. Пустое поле — не парковка: сравнение с NULL в SQL — не «нет», а
    «неизвестно», и без `coalesce` `decided()` теряло бы ответ с пустым словом решения."""
    return and_(
        func.coalesce(ReplyModel.reviewed_by, "") == MODEL_BY,
        func.coalesce(ReplyModel.decision, "").in_(PARKED),
    )


def decided() -> ColumnElement[bool]:
    """В ответе решал человек: «кто и когда» есть, и это не наша парковка. Отказ модели — решение."""
    return and_(ReplyModel.reviewed_at.is_not(None), not_(parked()))


def done(decision: str | None) -> str:
    """Чем лид уже решён — словами: «в отказе: отказал», «на таймере: решила», «в работе: взял»."""
    return _DONE.get(decision or "", "в работе: взял")
