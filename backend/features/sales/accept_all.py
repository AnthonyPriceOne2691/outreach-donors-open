"""Адрес accept_all в гипотезе с частыми отказами доставки — первое письмо не уходит.

Решение владельца 04.12 (вариант «только продажи» из трёх) поверх
решения 13.10 «accept_all к письмам идёт» (`unconfirmed.py`). `accept_all` — почтовый сервер
принимает любой адрес, и проверка не знает, есть ли ящик. Письма на такие адреса возвращаются
отказом доставки заметно чаще, чем на `valid`, а ящик продаж встаёт на автопаузу по доле отказов
в окне последних писем (`outreach/health`): смесь адресов гипотезы с плохими accept_all держит
ящики у порога, и каждая пауза начинает разгон ящика заново. Отвечают на accept_all не реже, чем
на `valid`, поэтому закрывать их везде нельзя — только там, где они правда возвращаются.

**Доля — по гипотезе, правилами воронки** (`funnel.journey`, `funnel.sent`, `funnel.bounced`):
лиды гипотезы с адресом `…:accept_all`, которым первое письмо ушло, и те из них, у кого вернулось
хоть одно письмо цепочки, — то же «ушло» и тот же «отказ», что у экрана воронки и выгрузки. Своё
правило здесь разошлось бы со счётом экрана при первой же правке. Ниш, стран и языков правило не
знает: гипотеза и есть та выборка, где отказы общие.

**Порог — `SALES_ACCEPT_ALL_BOUNCE_PCT` (процентом, по умолчанию 6: строго выше — закрыта, ровно на
пороге — нет; 0 — правило выключено), выборка — `SALES_ACCEPT_ALL_MIN_SENT`**
(`config/sales_accept_all.py`). Пока писем на accept_all в гипотезе меньше выборки, доля считается
от выборки (`Tally.over`): один отказ на первых письмах новой гипотезы её не закрывает, а несколько
подряд — закрывают сразу, не дожидаясь выборки.

**Держит только первое письмо — тем же путём, что `unknown`** (`first_letter`, правило адреса
`unconfirmed.first_letter`): сборка лида не собирает, а слова причины видны в отчёте сборки и на
вкладке «Рассылка»; собранное раньше письмо отправка не пускает, автосборка его не пересобирает,
проход автоотправки не берёт в окно (`autosend_window.Waiting.closed`). Добивки и ответы идут:
адрес первое письмо уже принял, а отказ доставки остановит цепочку сам. Доля закрытой гипотезы
дальше не растёт — новых писем на её accept_all нет, — поэтому её лиды ждут, пока порог не
поднимут; отказы, пришедшие позже, долю только поднимают.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from backend.config import sales_accept_all as accept_all_cfg
from backend.features.sales import bounced_elsewhere, funnel
from backend.features.sales.models import SalesLeadModel
from backend.features.sales.unconfirmed import first_letter as address_hold

#: Слово проверяльщика: сервер принимает любой адрес (`verifier.STATUSES`).
ACCEPT_ALL = "accept_all"


def is_accept_all(lead: SalesLeadModel) -> bool:
    """Адрес лида проверяльщик назвал `accept_all` — любым проверяльщиком, как у `unknown`."""
    return (lead.verification_status or "").endswith(f":{ACCEPT_ALL}")


def _accept_all_rule(status: InstrumentedAttribute[str | None]) -> ColumnElement[bool]:
    """То же условие в запросе: `_` в шаблоне LIKE — любой знак, поэтому с экранированием."""
    return status.endswith(f":{ACCEPT_ALL}", autoescape=True)


def _number(value: float) -> str:
    """Число словами экрана: запятая, один знак, без хвостового нуля — «5», «4,5», «12,7»."""
    return f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",")


@dataclass(frozen=True, slots=True)
class Tally:
    """Лиды гипотезы с адресом accept_all: скольким первое письмо ушло и у скольких из них
    вернулось хоть одно письмо цепочки."""

    sent: int = 0
    bounced: int = 0

    def over(self, limit_pct: float, least: int) -> bool:
        """Доля отказов выше порога; пока писем меньше выборки `least` — от выборки. Порог 0 —
        правило выключено."""
        return limit_pct > 0 and self.bounced * 100 > limit_pct * max(self.sent, least)

    def words(self, limit_pct: float) -> str:
        """Почему первое письмо не уходит — словами отчёта сборки и отказа отправки."""
        share = self.bounced * 100 / self.sent if self.sent else 0.0
        return (
            f"accept_all в гипотезе с отказами {_number(share)}% ({self.bounced} из {self.sent}) "
            f"при пороге {_number(limit_pct)}% — первое письмо не уходит"
        )


@dataclass(frozen=True, slots=True)
class Closed:
    """Гипотезы, где первые письма на accept_all не уходят: номер → счёт; порог — для слов."""

    tallies: Mapping[int, Tally] = field(default_factory=dict)
    limit_pct: float = 0.0
    bounced_addresses: frozenset[str] = frozenset()

    def bounced(self, lead: SalesLeadModel) -> bool:
        """Отказ доставки относится к адресу независимо от порога гипотезы."""
        return lead.email.strip().lower() in self.bounced_addresses

    def why(self, lead: SalesLeadModel) -> str | None:
        """Почему первое письмо лида не уходит из-за доли отказов его гипотезы; `None` — уходит:
        адрес не accept_all или гипотеза не закрыта."""
        if not is_accept_all(lead):
            return None
        tally = self.tallies.get(lead.hypothesis_id)
        return None if tally is None else tally.words(self.limit_pct)


#: Ни одна гипотеза не закрыта: правило выключено или читать нечего.
NOTHING = Closed()


def first_letter(lead: SalesLeadModel, closed: Closed) -> str | None:
    """Почему первое письмо лида не уходит из-за адреса — словами; `None` — уходит. Одно правило у
    сборки (`queue_plan.plan_of`), автосборки (`autobuild.queued`), окна автоотправки
    (`autosend_window.in_window`) и отправки (`mail._first_problem`): сперва проверка адреса
    (`unconfirmed.first_letter`: выдуманный вердикт при живом, `unknown`), потом доля отказов
    accept_all в гипотезе (`Closed.why`) и история доставки по адресу."""
    held = address_hold(lead) or closed.why(lead)
    return held or (bounced_elsewhere.WORDS if closed.bounced(lead) else None)


async def tallies(
    session: AsyncSession, hypothesis_ids: Collection[int] | None = None
) -> dict[int, Tally]:
    """Счёт accept_all по гипотезам — одним запросом, «ушло» и «отказ» — правилами воронки;
    `hypothesis_ids` — только эти гипотезы. Гипотезы без ушедших писем на accept_all здесь нет."""
    path = funnel.journey()
    always = funnel.Period()
    query = (
        select(
            path.c.hypothesis_id,
            func.count().filter(funnel.sent(path, always)),
            func.count().filter(funnel.bounced(path, always)),
        )
        .join(SalesLeadModel, SalesLeadModel.id == path.c.lead_id)
        .where(_accept_all_rule(SalesLeadModel.verification_status))
        .group_by(path.c.hypothesis_id)
    )
    if hypothesis_ids is not None:
        query = query.where(path.c.hypothesis_id.in_(list(hypothesis_ids)))
    rows = await session.execute(query)
    return {own: Tally(sent, bounced) for own, sent, bounced in rows.tuples().all() if sent}


async def closed(session: AsyncSession, hypothesis_ids: Collection[int] | None = None) -> Closed:
    """Закрытые гипотезы по нынешней настройке; `hypothesis_ids` — только среди этих. Порог 0 —
    правило выключено, и база не читается."""
    limit = accept_all_cfg.BOUNCE_PCT
    if limit <= 0:
        return NOTHING
    least = accept_all_cfg.MIN_SENT
    found = await tallies(session, hypothesis_ids)
    return Closed({own: tally for own, tally in found.items() if tally.over(limit, least)}, limit)


async def closed_for(
    session: AsyncSession, leads: Collection[SalesLeadModel], *, now: datetime | None = None
) -> Closed:
    """История адресов всей партии и доля отказов только для гипотез с accept_all.

    Перед отправкой первого письма проверка заново читает историю его получателя.
    """
    own = {lead.hypothesis_id for lead in leads if is_accept_all(lead)}
    shut = await closed(session, own) if own else NOTHING
    bounced = await bounced_elsewhere.blocked(session, leads, now)
    return replace(shut, bounced_addresses=bounced) if bounced else shut
