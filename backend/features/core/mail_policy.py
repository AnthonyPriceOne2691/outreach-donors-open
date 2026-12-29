"""Политика почты этапа и общие правила доноров и рекламодателей."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.features.core.box_rules import SoftSignals

if TYPE_CHECKING:
    from backend.features.core.window import Pace, SendWindow


@dataclass(frozen=True, slots=True)
class MailPolicy:
    """Дополнительные правила этапа. Пустая политика сохраняет общее поведение."""

    #: Окно получателя. Без окна письмо может уйти в любой час.
    window: SendWindow | None = None
    #: Пороги оценки ящика для outreach/health.py.
    soft: SoftSignals | None = None
    #: Сторож почты этапа отслеживает недоступные и молчащие ящики.
    watch: bool = False
    #: Темп автоматической отправки первых писем.
    pace: Pace | None = None
    #: None наследует общий предел, ноль удерживает все добивки.
    followup_per_sender_per_day: int | None = None
    #: None наследует общую паузу, ноль отключает её.
    followup_gap_min: int | None = None

    def __post_init__(self) -> None:
        cap, gap = self.followup_per_sender_per_day, self.followup_gap_min
        if cap is not None and (type(cap) is not int or cap < 0):
            raise ValueError("Лимит добивок должен быть целым числом не меньше нуля")
        if gap is not None and (type(gap) is not int or not 0 <= gap <= 240):
            raise ValueError("Пауза добивок должна быть целым числом от 0 до 240 минут")


#: Доноры и рекламодатели используют общие пороги оценки ящика без окна и темпа.
CURRENT = MailPolicy(soft=SoftSignals())
