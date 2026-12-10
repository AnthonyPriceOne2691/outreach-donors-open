"""Порог отказов у адресов accept_all в гипотезе (`features/sales/accept_all.py`, решение
владельца 04.12.2026).

Свой модуль, а не `config/sales.py`: тот у предела длины файла, а читает эти настройки только
правило первого письма продаж (`features/sales/accept_all.py`) — как у конвейера плана работ
(`config/sales_plan.py`).

- `SALES_ACCEPT_ALL_BOUNCE_PCT` (6) — порог доли отказов доставки у адресов accept_all гипотезы,
  процентом: строго выше — первое письмо на accept_all этой гипотезы не уходит, ровно на пороге —
  уходит; 0 — правило выключено;
- `SALES_ACCEPT_ALL_MIN_SENT` (20) — выборка: пока писем на такие адреса в гипотезе меньше, доля
  считается от неё, и один отказ на первых письмах гипотезу не закрывает.

Опечатка в значении не роняет процессы, которые грузят настройку (`_base.spared`): берётся
умолчание поля — правило действует с порогом 6% и выборкой 20, а не выключается, — и при старте
громкая строка журнала с именем переменной.
"""

from __future__ import annotations

from pydantic import Field

from backend.config._base import DomainSettings, Fallback, spared


class _AcceptAll(DomainSettings):
    bounce_pct: float = Field(
        default=6.0, ge=0, le=100, validation_alias="SALES_ACCEPT_ALL_BOUNCE_PCT"
    )
    min_sent: int = Field(default=20, ge=1, le=1000, validation_alias="SALES_ACCEPT_ALL_MIN_SENT")


#: Что значит взятое вместо негодного: умолчание поля, правило действует.
_ON = "умолчание поля — правило accept_all действует"
#: Негодное значение — умолчание поля и громкая строка журнала при старте (`_base.spared`).
_FALLBACKS = {
    "SALES_ACCEPT_ALL_BOUNCE_PCT": Fallback(6.0, "число от 0 до 100", _ON),
    "SALES_ACCEPT_ALL_MIN_SENT": Fallback(20, "целое от 1 до 1000", _ON),
}

_s, _unread = spared(_AcceptAll, _FALLBACKS)

#: Порог доли отказов доставки у адресов accept_all гипотезы, процентом; 0 — правило выключено.
BOUNCE_PCT: float = _s.bounce_pct
#: Выборка: писем на accept_all в гипотезе меньше — доля считается от неё.
MIN_SENT: int = _s.min_sent
