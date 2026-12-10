"""Адресаты оффера бизнесу ниши: кому из бизнесов ниши можно написать и о чём.

Бизнес ниши из выдачи прогона (`crawl/niche.py`) получает письмо, только
когда человек сказал «пишем»; дальше — те же правила, что у любого адресата
Этапа 2 (`recipients.Recipients`): свежий адрес, не в стоп-листе, не писали.

**Сам бизнес — не из «кому не пишем»** (сверка ТЗ 12.10.2026: список действует на всех
путях). Правило — общее с донорами, на самом сайте (`runs.exclusions.site_not_writing`):
зона, платформа, соцсеть, крупное СМИ, справочник — по имени, крупный сайт — по DR его
замера в прогоне. Список рекламодателей обхода (`crawl/denylist.py`, `crawl/big_sites.py`)
здесь не годится: он про ссылку на странице донора — документ, подвал, счётчик,
сокращатель, свой бренд донора, — а DR берёт пакетом у Ahrefs для кандидатов обхода;
бизнес ниши — домен из выдачи, его DR уже куплен прогоном.

**О чём письмо.** Ссылки, которую «мы видели», у бизнеса ниши нет, и оффер
строится на другом (`compose.NicheOffer`): пример нашей площадки — принятый
донор того же прогона со свежей ценой, тема — ключи, по которым бизнес
нашёлся в выдаче, страна — страна прогона. Нет примера площадки со свежей
ценой — писать не о чем: оффер «разместим вас у таких-то» без площадки с
ценой обещает то, чего не продать.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, select

from backend.features.contacts.preference import preferred_first
from backend.features.core.domain import Stage
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.run import RunModel
from backend.features.crawl.contacts import AdvertiserContactRepository
from backend.features.crawl.niche import NICHE, niche_funnel
from backend.features.donors.price_freshness import PriceState, price_is
from backend.features.keywords.footprints import niche_topic
from backend.features.letters.address_gate import funnel_counts
from backend.features.letters.compose import NicheOffer
from backend.features.letters.offer_addresses import advertiser_addresses
from backend.features.letters.recipients import Candidate, Recipients
from backend.features.runs.exclusions import not_writing, site_not_writing

#: Решение по донору, после которого он — наша площадка.
_ACCEPTED = "accepted"

#: Предел подсчёта для воронки: бизнесов ниши с решением «пишем» немного,
#: их решает человек по одному.
_EVERYONE = 10_000


@dataclass(frozen=True, slots=True)
class _Found:
    """Бизнес ниши и прогон, в выдаче которого он нашёлся."""

    run_id: int
    host: str


class NicheRecipients(Recipients):
    """Отбор бизнесов ниши на настоящей базе — правилами общего отбора."""

    async def niche_candidates(self, *, limit: int, now: datetime | None = None) -> list[Candidate]:
        """Бизнесы ниши, которым можно написать: свежие прогоны первыми."""
        moment = now or datetime.now(UTC)
        inner = (
            advertiser_addresses(AdvertiserModel.found_run_id.label("run_id"))
            .where(
                AdvertiserModel.source == NICHE,
                AdvertiserModel.confirmed_by_human.is_(True),
                AdvertiserModel.found_run_id.is_not(None),
                ~site_not_writing(DomainModel.id, DomainModel.host),
            )
            .distinct(DomainModel.id)
            .order_by(DomainModel.id, *preferred_first())
        )
        inner = self._not_suppressed(inner, Stage.ADVERTISERS)
        inner = self._not_written(inner)
        picked = inner.subquery()
        rows = (
            await self._session.execute(
                select(picked).order_by(picked.c.run_id.desc(), picked.c.domain_id)
            )
        ).all()
        offers = await self._offers(rows, moment)
        return [
            Candidate(
                domain_id=row.domain_id,
                host=row.host,
                contact_id=row.contact_id,
                email=row.email,
                dr=None,
                niche=offers[(row.run_id, row.host)],
                attempt=row.attempt,
            )
            for row in rows
            if (row.run_id, row.host) in offers
        ][:limit]

    async def niche_report(self) -> dict[str, int]:
        """Воронка бизнесов ниши, последняя ступень — кому можно писать сейчас.

        «Ещё не писали» здесь — ровно те, кого возьмёт сборка: с решением
        «пишем», вне «кому не пишем», со свежим адресом, вне стоп-листа и с примером
        площадки. Ноль при ненулевом «с адресом» — либо написаны все, либо у их
        прогонов нет принятого донора со свежей ценой, либо сами они — из «кому
        не пишем». Рядом — числа проверки их адресов (`address_gate.funnel_counts`),
        пока проверка этапа включена.
        """
        ready = await self.niche_candidates(limit=_EVERYONE)
        funnel = await niche_funnel(self._session)
        # Решённые без адреса — ждут поиска или уже искали и не нашли (29.10.2026: без этих
        # чисел мало писем при многих решённых читалось сбоем сборки, а не нехваткой адресов).
        waiting = await AdvertiserContactRepository(self._session).pending_count(niche=True)
        lacking = max(0, funnel["решено «пишем»"] - funnel["из них с адресом"])
        # Проверка адресов перед письмом — числами, как у отбора по ссылке (12.11.2026): адрес
        # бизнеса ниши сборка проверяет тем же правилом, а вкладка об этом молчала.
        checks = await funnel_counts(
            self._session, Stage.ADVERTISERS, picked(ready), audience=NICHE
        )
        return {
            **funnel,
            "ждут поиска адреса": waiting,
            "адреса не нашлось": max(0, lacking - waiting),
            "ещё не писали": len(ready),
            **checks,
        }

    async def _offers(
        self, rows: Sequence[Any], moment: datetime
    ) -> dict[tuple[int, str], NicheOffer]:
        """Оффер на каждого: пример площадки прогона, тема и страна."""
        run_ids = sorted({row.run_id for row in rows})
        runs = (await self._session.scalars(select(RunModel).where(RunModel.id.in_(run_ids)))).all()
        examples = {run.id: await self._example_host(run, moment) for run in runs}
        return _offers_of(rows, {run.id: run for run in runs}, examples)

    async def offer_of(self, domain_id: int, now: datetime | None = None) -> NicheOffer | None:
        """Оффер бизнесу ниши сейчас — для правки письма, уже стоящего в очереди.

        Пересчитывается, а не хранится, — как ссылка у оффера по найденной
        ссылке: пример площадки мог потерять свежую цену, и мерить правку от
        оффера, которого больше не собрать, незачем. `None` — письмо пора
        убрать, а не править.
        """
        row = (
            await self._session.execute(
                select(DomainModel.host, AdvertiserModel.found_run_id)
                .join(AdvertiserModel, AdvertiserModel.domain_id == DomainModel.id)
                .where(DomainModel.id == domain_id, AdvertiserModel.source == NICHE)
            )
        ).first()
        if row is None or row.found_run_id is None:
            return None
        offers = await self._offers([_Found(row.found_run_id, row.host)], now or datetime.now(UTC))
        return offers.get((row.found_run_id, row.host))

    async def fresh_examples(self, run: RunModel, moment: datetime) -> list[str]:
        """Площадки, которые письмо бизнесу ниши из прогона `run` может назвать примером
        сейчас. Отправка сверяет по ним пример в письме (`offer_standing.py`)."""
        return [str(host) for host in await self._session.scalars(_examples(run, moment))]

    async def _example_host(self, run: RunModel, moment: datetime) -> str | None:
        """Пример площадки для нового письма — сильнейший по DR."""
        host = await self._session.scalar(_examples(run, moment).limit(1))
        return None if host is None else str(host)


def picked(ready: Sequence[Candidate]) -> Select[Any]:
    """Адреса, на которые сборка бизнесам ниши написала бы сейчас, — запросом: по нему воронка
    считает проверку адресов (`address_gate.funnel_counts`). Отбор ниши одним запросом не
    выражается — пример площадки и тему на каждого собирает код (`_offers`), — поэтому адреса
    берутся у уже отобранных: те же, что у сборки, и столько же, сколько «ещё не писали»."""
    return select(ContactModel.id.label("contact_id")).where(
        ContactModel.id.in_([one.contact_id for one in ready])
    )


def run_hosts(run: RunModel) -> list[str]:
    """Доноры прогона `run` — кандидаты в пример площадки, в нижнем регистре."""
    return [str(host).lower() for host in (run.candidates or {}).get("hosts", [])]


def _examples(run: RunModel, moment: datetime) -> Select[tuple[str]]:
    """Принятые доноры прогона со свежей ценой, сильнейшие по DR первыми, — кроме «кому
    не пишем» (`runs.exclusions`): площадку оттуда примером не предлагаем. Правило одно
    у сборки и у отправки: оффер «дешевле» держится на цене примера площадки, и письмо,
    собранное до правила с таким примером, отправка не пропустит. Свежесть — одним
    правилом с таблицей доноров и обходом (`donors/price_freshness.py`)."""
    return (
        select(DomainModel.host)
        .join(DonorModel, DonorModel.domain_id == DomainModel.id)
        .where(
            DomainModel.host.in_(run_hosts(run)),
            DonorModel.review == _ACCEPTED,
            price_is(PriceState.FRESH, moment),
            ~not_writing(),
        )
        .order_by(DonorModel.dr.desc().nullslast(), DomainModel.id)
    )


def _offers_of(
    rows: Sequence[Any], runs: dict[int, RunModel], examples: dict[int, str | None]
) -> dict[tuple[int, str], NicheOffer]:
    """Тема — ниша ключей, по которым бизнес нашёлся (нет их — ключей прогона), без слов
    футпринта (`keywords.footprints.niche_topic`): «budgeting write for us» — запрос поиска
    гостевых площадок, а письму бизнесу нужна ниша «budgeting»."""
    offers: dict[tuple[int, str], NicheOffer] = {}
    for row in rows:
        run = runs.get(row.run_id)
        example = examples.get(row.run_id)
        if run is None or example is None:
            continue
        found_by = (run.candidates or {}).get("found_by", {})
        keys = list(found_by.get(row.host) or run.keywords or ())
        if not keys:
            continue
        offers[(row.run_id, row.host)] = NicheOffer(
            example_host=example, niche=niche_topic(keys), donor_geo=run.country
        )
    return offers
