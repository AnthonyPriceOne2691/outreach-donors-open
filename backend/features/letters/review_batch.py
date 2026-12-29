"""Пакетное чтение условий для первых писем и добивок Аутрича.

Порядок отказов соответствует donor_standing и offer_standing. Проверяем
только цепочки, без ответов и перезапросов. Адреса и тела живут внутри
пакета и не входят в возвращаемые оператору строки.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import Stage
from backend.features.core.models.advertiser import CandidateModel
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.core.models.run import RunModel
from backend.features.crawl.advertiser_rules import in_work, writes_to
from backend.features.crawl.niche import NICHE
from backend.features.crawl.suppliers import supplier_hosts
from backend.features.donors.price_freshness import PriceState, price_is
from backend.features.letters import attempts, autosend_window
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.donor_standing import Refusal
from backend.features.letters.niche_recipients import run_hosts
from backend.features.letters.offer_addresses import donor_geo_of
from backend.features.letters.offer_standing import OfferRefused, _named, _page_in_body
from backend.features.runs.exclusions import not_writing, site_not_writing

PAGE = 1000


@dataclass(frozen=True, slots=True)
class Target:
    letter: MessageModel
    stage: Stage
    audience: str
    host: str
    email: str | None


@dataclass(frozen=True, slots=True)
class _Offer:
    donor: str
    page: str | None
    run: int | None
    geo: str | None
    writes: bool
    decided: bool
    excluded: bool


@dataclass(slots=True)
class Batch:
    domains: set[tuple[Stage, int]] = field(default_factory=set)
    emails: set[tuple[Stage, str]] = field(default_factory=set)
    elsewhere: set[tuple[Stage, int]] = field(default_factory=set)
    donors: dict[int, Refusal | None] = field(default_factory=dict)
    offers: dict[int, _Offer] = field(default_factory=dict)
    rejected: set[tuple[str, str | None]] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)
    suppliers: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)
    fresh: set[str] = field(default_factory=set)
    examples: set[str] = field(default_factory=set)
    runs: dict[int, list[str]] = field(default_factory=dict)
    originals: dict[int, str] = field(default_factory=dict)

    @classmethod
    async def load(
        cls, session: AsyncSession, targets: list[Target], now: datetime, *, reminders: bool = False
    ) -> Batch:
        batch = cls()
        for stage in {target.stage for target in targets}:
            group = [target for target in targets if target.stage is stage]
            ids = {target.letter.domain_id for target in group}
            emails = {target.email.strip().lower() for target in group if target.email}
            await batch._restrictions(session, stage, ids, emails, now)
            if stage is Stage.DONORS:
                await batch._donors(session, ids)
            else:
                await batch._offers(session, ids, now)
                await batch._links(session, {target.host for target in group})
                if reminders:
                    threads = {t.letter.thread_id for t in group if t.letter.thread_id is not None}
                    await batch._originals(session, threads)
        return batch

    async def _restrictions(
        self, session: AsyncSession, stage: Stage, ids: set[int], emails: set[str], now: datetime
    ) -> None:
        address = func.lower(func.trim(SuppressionModel.email))
        held = await session.execute(
            select(SuppressionModel.domain_id, address).where(
                SuppressionModel.holds(stage, now),
                or_(SuppressionModel.domain_id.in_(ids), address.in_(emails)),
            )
        )
        for domain, email in held.tuples():
            if domain is not None:
                self.domains.add((stage, domain))
            if email:
                self.emails.add((stage, email))
        busy = await session.scalars(
            select(MessageModel.domain_id)
            .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
            .where(
                MessageModel.domain_id.in_(ids),
                attempts.in_other_role(MessageModel, CampaignModel, stage),
            )
            .distinct()
        )
        self.elsewhere.update((stage, domain_id) for domain_id in busy)

    async def _donors(self, session: AsyncSession, ids: set[int]) -> None:
        rows = await session.execute(
            select(DonorModel.domain_id, DonorModel.review, not_writing()).where(
                DonorModel.domain_id.in_(ids)
            )
        )
        for domain, decision, excluded in rows.tuples():
            if decision == "rejected":
                self.donors[domain] = Refusal.REJECTED
            elif excluded:
                self.donors[domain] = Refusal.NOT_WRITING
            else:
                self.donors[domain] = None if decision == "accepted" else Refusal.UNDECIDED

    async def _offers(self, session: AsyncSession, ids: set[int], now: datetime) -> None:
        rows = await session.execute(
            select(
                AdvertiserModel,
                in_work(),
                site_not_writing(DomainModel.id, DomainModel.host),
                donor_geo_of(AdvertiserModel.best_donor_host),
            )
            .join(DomainModel, DomainModel.id == AdvertiserModel.domain_id)
            .where(AdvertiserModel.domain_id.in_(ids))
        )
        for ad, writes, excluded, geo in rows.tuples():
            self.offers[ad.domain_id] = _Offer(
                (ad.best_donor_host or "").strip().lower(),
                ad.best_page_url,
                ad.found_run_id,
                geo,
                bool(writes),
                ad.decided_at is not None,
                bool(excluded),
            )
        runs = {ad_row.run for ad_row in self.offers.values() if ad_row.run is not None}
        found = await session.scalars(select(RunModel).where(RunModel.id.in_(runs)))
        self.runs = {run.id: run_hosts(run) for run in found}
        hosts = {offer.donor for offer in self.offers.values() if offer.donor}
        hosts.update(host for names in self.runs.values() for host in names)
        for part in batched(hosts, PAGE):
            await self._prices(session, part, now)
        self.suppliers = set(await supplier_hosts(session, now=now))

    async def _prices(self, session: AsyncSession, hosts: tuple[str, ...], now: datetime) -> None:
        rows = await session.execute(
            select(
                DomainModel.host,
                DonorModel.review,
                not_writing(),
                price_is(PriceState.FRESH, now),
            )
            .join(DonorModel, DonorModel.domain_id == DomainModel.id)
            .where(DomainModel.host.in_(hosts))
        )
        for host, review, excluded, fresh in rows.tuples():
            if excluded:
                self.excluded.add(host)
            elif fresh:
                self.fresh.add(host)
                if review == "accepted":
                    self.examples.add(host)

    async def _links(self, session: AsyncSession, hosts: set[str]) -> None:
        rows = await session.execute(
            select(
                CandidateModel.target_root,
                CandidateModel.best_page_url,
                CandidateModel.confirmed,
                writes_to(),
            ).where(CandidateModel.target_root.in_(hosts))
        )
        chosen: set[str] = set()
        for host, page, confirmed, writes in rows.tuples():
            if confirmed is False:
                self.rejected.add((host, page))
            if writes:
                chosen.add(host)
        self.removed = {host for host, _ in self.rejected} - chosen

    async def _originals(self, session: AsyncSession, threads: set[int]) -> None:
        rows = await session.execute(
            select(MessageModel.thread_id, MessageModel.body)
            .where(MessageModel.thread_id.in_(threads), MessageModel.step == FIRST_STEP)
            .order_by(MessageModel.id)
        )
        for thread, body in rows.tuples():
            if thread is not None:
                self.originals.setdefault(thread, body or "")

    def held(self, target: Target) -> bool:
        address = (target.email or "").strip().lower()
        domain = (target.stage, target.letter.domain_id)
        return domain in self.domains or (target.stage, address) in self.emails

    def addressee(self, target: Target) -> autosend_window.Addressee:
        letter = target.letter
        offer = self.offers.get(letter.domain_id)
        return autosend_window.Addressee(
            letter.id,
            target.stage,
            target.audience,
            letter.domain_id,
            letter.campaign_id,
            offer.geo if offer is not None else None,
        )

    def refusal(self, target: Target, *, first: bool) -> Refusal | OfferRefused | None:
        domain = target.letter.domain_id
        if target.stage is Stage.DONORS:
            return self.donors.get(domain, Refusal.UNDECIDED)
        return self._offer_reason(target, target.letter.body or "" if first else None)

    def stale(self, target: Target) -> bool:
        thread = target.letter.thread_id
        if target.stage is Stage.DONORS or thread is None or thread not in self.originals:
            return False
        return self._offer_reason(target, self.originals[thread]) is OfferRefused.STALE_PRICE

    def _offer_reason(self, target: Target, body: str | None) -> OfferRefused | None:
        offer = self.offers.get(target.letter.domain_id)
        if offer is None:
            return OfferRefused.REMOVED
        if target.audience == NICHE or not offer.writes:
            return self._business(offer, body)
        if body is None and target.host in self.removed:
            return OfferRefused.REMOVED
        if offer.donor in self.excluded:
            return OfferRefused.NOT_WRITING
        if body is None:
            return None
        return self._link(target.host, offer, body)

    def _business(self, offer: _Offer, body: str | None) -> OfferRefused | None:
        if not offer.writes and offer.decided:
            return OfferRefused.DECLINED
        if offer.excluded:
            return OfferRefused.NOT_WRITING
        if not offer.writes:
            return OfferRefused.UNDECIDED
        if body is None:
            return None
        hosts = self.runs.get(offer.run or 0, [])
        if any(host in self.excluded and _named(host, body) for host in hosts):
            return OfferRefused.EXAMPLE
        valid = any(host in self.examples and _named(host, body) for host in hosts)
        return None if valid else OfferRefused.STALE_PRICE

    def _link(self, host: str, offer: _Offer, body: str) -> OfferRefused | None:
        if offer.donor in self.suppliers:
            return OfferRefused.SUPPLIER
        if (
            not offer.page
            or not _page_in_body(offer.page, body)
            or host in self.removed
            or (host, offer.page) in self.rejected
        ):
            return OfferRefused.WITHDRAWN
        return None if offer.donor in self.fresh else OfferRefused.STALE_PRICE
