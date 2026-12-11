"""Прогон кончается очередью на рассмотрение: принять или отклонить.

Прогон 23.09.2026 признал годными по порогам microsoft.com,
x.com, reddit.com и nih.gov, и первые письма пробной сборки ушли бы им на
`copyright@` и `weee@`. Здесь проверяется, что между порогами и письмом
стоит решение человека, что судья сортирует, а не решает, и что его
точность против человека считается.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest
from backend.features.contacts.repository import ContactRepository
from backend.features.core.domain import ContactStatus, RunStatus, Stage, UserRole
from backend.features.core.models.access import UserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.run import RunCandidateModel, RunModel
from backend.features.letters.building import LetterScopeError, run_scope
from backend.features.letters.repository import LetterRepository
from backend.features.review.accuracy import AUTO_ACCEPT_MIN_DECISIONS
from backend.features.review.candidates import Decision, NotInRunError, RunReview
from backend.features.review.ordering import Tier
from backend.features.runs.browse import RunBrowser
from backend.features.runs.exclusions import ExclusionReason, Exclusions, by_name
from backend.features.runs.repository import RunRepository
from backend.features.runs.thresholds import defaults
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer, make_donor
from tests.donor_metrics import measured

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)


async def _run(
    session: AsyncSession,
    *,
    country: str = "us",
    found_by: dict[str, list[str]] | None = None,
) -> RunModel:
    repository = RunRepository(session)
    settings = await repository.create_settings(
        defaults(),
        geo_top_n=5,
        geo_min_share=0.2,
        metrics_ttl_days=90,
        price_ttl_days=150,
        units_cap=100_000,
    )
    run = await repository.create_run(
        stage=Stage.DONORS,
        settings_id=settings.id,
        keywords=["saas blog write for us"],
        country=country,
        status=RunStatus.DONE,
    )
    run.candidates = {"hosts": list(found_by or {}), "found_by": found_by or {}}
    await session.flush()
    return run


async def _judged(
    session: AsyncSession,
    host: str,
    recommendation: str | None,
    *,
    decided_by: str = "model",
    intent: str = "editorial_ads",
    review: str | None = None,
) -> DomainModel:
    domain = await make_donor(session, host, review=review)
    await measured(session, domain)
    domain.judge_recommendation = recommendation
    domain.judge_decided_by = decided_by if recommendation else None
    domain.site_intent = intent if recommendation else None
    await session.flush()
    return domain


async def _candidate_ids(session: AsyncSession, run_id: int) -> dict[str, int]:
    rows = await session.execute(
        select(DomainModel.host, RunCandidateModel.id)
        .join(DomainModel, DomainModel.id == RunCandidateModel.domain_id)
        .where(RunCandidateModel.run_id == run_id)
    )
    return dict(rows.tuples().all())


async def _donor(session: AsyncSession, host: str) -> DonorModel:
    row = await session.execute(
        select(DonorModel).join(DomainModel).where(DomainModel.host == host)
    )
    donor = row.scalar_one()
    await session.refresh(donor)
    return donor


class TestQueue:
    async def test_suitable_hosts_wait_for_a_human(self, session: AsyncSession) -> None:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")

        report = await RunReview(session).queue_run(run.id, ["blog.test", "unknown.test"])

        assert report.pending == 1
        assert (await _candidate_ids(session, run.id)).keys() == {"blog.test"}

    async def test_decided_domain_is_not_reviewed_twice(self, session: AsyncSession) -> None:
        """Решённый раньше домен приходит с тем же решением: смотреть одно
        и то же дважды — работа, которую человек бросит."""
        run = await _run(session)
        await _judged(session, "old.test", "accept", review="accepted")

        report = await RunReview(session).queue_run(run.id, ["old.test"])

        assert report.pending == 0
        assert report.carried == {"accepted": 1}

    async def test_second_queue_of_the_same_run_adds_nothing(self, session: AsyncSession) -> None:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")
        review = RunReview(session)

        await review.queue_run(run.id, ["blog.test"])
        again = await review.queue_run(run.id, ["blog.test"])

        assert again.pending == 0


class TestDecisions:
    async def test_accept_marks_the_donor_and_names_it_for_contacts(
        self, session: AsyncSession
    ) -> None:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")
        review = RunReview(session)
        await review.queue_run(run.id, ["blog.test"])
        ids = await _candidate_ids(session, run.id)

        report = await review.decide(run.id, [ids["blog.test"]], Decision.ACCEPTED, by="a@b.c")

        assert report.accepted_domains
        donor = await _donor(session, "blog.test")
        assert (donor.review, donor.review_by) == ("accepted", "a@b.c")

    async def test_rejected_domain_is_cut_before_ahrefs_next_time(
        self, session: AsyncSession
    ) -> None:
        run = await _run(session)
        await _judged(session, "brand.test", "reject")
        review = RunReview(session)
        await review.queue_run(run.id, ["brand.test"])
        ids = await _candidate_ids(session, run.id)

        await review.decide(run.id, [ids["brand.test"]], Decision.REJECTED, by="a@b.c")

        excluded = await Exclusions(session).excluded_hosts(["brand.test"], now=NOW)
        assert excluded == {"brand.test": ExclusionReason.REJECTED}

    async def test_undo_of_the_only_decision_leaves_the_donor_undecided(
        self, session: AsyncSession
    ) -> None:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")
        review = RunReview(session)
        await review.queue_run(run.id, ["blog.test"])
        ids = await _candidate_ids(session, run.id)
        await review.decide(run.id, [ids["blog.test"]], Decision.REJECTED, by="a")

        await review.decide(run.id, [ids["blog.test"]], Decision.PENDING, by="a")

        assert (await _donor(session, "blog.test")).review is None

    async def test_candidates_of_another_run_are_refused(self, session: AsyncSession) -> None:
        first, second = await _run(session), await _run(session)
        await _judged(session, "blog.test", "accept")
        review = RunReview(session)
        await review.queue_run(first.id, ["blog.test"])
        ids = await _candidate_ids(session, first.id)

        with pytest.raises(NotInRunError, match=str(ids["blog.test"])):
            await review.decide(second.id, [ids["blog.test"]], Decision.ACCEPTED, by="a")


class TestTiers:
    async def test_judge_sorts_and_hides_doubtful_but_never_drops(
        self, session: AsyncSession
    ) -> None:
        """Судья ошибается (23.09 он отрезал донора, который прямо
        продаёт публикации), поэтому совет «отказ» скрыт, а не выброшен."""
        run = await _run(session)
        await _judged(session, "likely.test", "accept")
        await _judged(session, "open.test", "review")
        await _judged(session, "unjudged.test", None)
        await _judged(session, "doubtful.test", "reject")
        review = RunReview(session)
        await review.queue_run(
            run.id, ["likely.test", "open.test", "unjudged.test", "doubtful.test"]
        )

        page = await review.page(run.id, status=Decision.PENDING)
        everything = await review.page(run.id, status=Decision.PENDING, show_doubtful=True)

        assert page.rows[0].domain.host == "likely.test"
        assert "doubtful.test" not in [row.domain.host for row in page.rows]
        assert page.hidden == 1
        assert everything.rows[-1].domain.host == "doubtful.test"
        assert everything.rows[-1].tier is Tier.DOUBTFUL

    async def test_big_sites_laid_before_the_rule_stay_at_the_end_of_their_tier(
        self, session: AsyncSession
    ) -> None:
        """Полка крупных сайтов — у строк до 11.10.2026: судья честно зовёт forbes.com
        изданием, но гостевой пост ему не продашь. Новые прогоны крупных не кладут
        (высокий DR — «не пишем» по ТЗ), а положенный раньше первым в очереди не стоит."""
        run = await _run(session)
        big = await _judged(session, "forbes.test", "accept")
        small = await _judged(session, "niche-blog.test", "accept")
        for domain, dr in ((big, 94), (small, 45)):
            donor = await _donor(session, domain.host)
            donor.dr = dr
        session.add(RunCandidateModel(run_id=run.id, domain_id=big.id))
        await session.flush()
        review = RunReview(session)
        await review.queue_run(run.id, ["forbes.test", "niche-blog.test"])

        page = await review.page(run.id, status=Decision.PENDING)

        assert [row.domain.host for row in page.rows] == ["niche-blog.test", "forbes.test"]

    async def test_row_knows_which_keywords_found_it(self, session: AsyncSession) -> None:
        run = await _run(session, found_by={"blog.test": ["saas blog write for us"]})
        await _judged(session, "blog.test", "accept")
        review = RunReview(session)
        await review.queue_run(run.id, ["blog.test"])

        page = await review.page(run.id, status=Decision.PENDING)

        assert page.rows[0].found_by == ["saas blog write for us"]


class TestAccuracy:
    async def test_judge_is_scored_against_the_human(self, session: AsyncSession) -> None:
        run = await _run(session)
        await _judged(session, "right.test", "accept", decided_by="model")
        await _judged(session, "wrong.test", "reject", decided_by="arbiter", intent="sells_own")
        await _judged(session, "asked.test", "review")
        await _judged(session, "blind.test", None)
        review = RunReview(session)
        hosts = ["right.test", "wrong.test", "asked.test", "blind.test"]
        await review.queue_run(run.id, hosts)
        ids = await _candidate_ids(session, run.id)
        await review.decide(run.id, [ids[h] for h in hosts], Decision.ACCEPTED, by="a")

        accuracy = await review.accuracy()

        assert accuracy.decided == 4
        assert accuracy.by_advice["accept"].precision == 1.0
        assert accuracy.by_advice["reject"].precision == 0.0
        # Систематическая ошибка видна строкой: арбитр режет продающих своё.
        assert accuracy.by_intent["sells_own"]["reject"].agreed == 0
        assert accuracy.by_layer["arbiter"]["reject"].advised == 1
        assert (accuracy.unjudged, accuracy.asked_to_review) == (1, 1)
        assert not accuracy.auto_accept_ready

    async def test_carried_decisions_do_not_count(self, session: AsyncSession) -> None:
        """Перенесённое решение — копия, а не второе мнение человека."""
        run = await _run(session)
        await _judged(session, "old.test", "accept", review="accepted")
        await RunReview(session).queue_run(run.id, ["old.test"])

        assert (await RunReview(session).accuracy()).decided == 0

    def test_auto_accept_needs_a_real_sample(self) -> None:
        assert AUTO_ACCEPT_MIN_DECISIONS >= 200


class TestHumanLookedAtTheRun:
    """«Человек смотрел» в истории прогонов — одним правилом с рассмотрением прогона.

    Проверка прода 10.10.2026: прогоны с принятыми доменами стояли в истории с «человек
    не смотрел» — счётчик знал только «Отбор». Теперь слово человека о домене прогона —
    решение в его очереди, а без него — тип сайта на «Отборе»; колонка истории и плитки
    рассмотрения прогона называют одни числа.
    """

    HOSTS: ClassVar[list[str]] = [
        "right.example.test",
        "wrong.example.test",
        "asked.example.test",
        "blind.example.test",
    ]

    async def test_queue_decisions_count_and_match_the_review_tiles(
        self, session: AsyncSession
    ) -> None:
        run = await _run(session, found_by={host: ["k"] for host in self.HOSTS})
        await _judged(session, "right.example.test", "accept")
        await _judged(session, "wrong.example.test", "reject", intent="sells_own")
        await _judged(session, "asked.example.test", "review")
        await _judged(session, "blind.example.test", None)
        review = RunReview(session)
        await review.queue_run(run.id, self.HOSTS)
        ids = await _candidate_ids(session, run.id)
        await review.decide(run.id, [ids[h] for h in self.HOSTS[:3]], Decision.ACCEPTED, by="a")
        await review.decide(run.id, [ids["blind.example.test"]], Decision.REJECTED, by="a")

        card = await RunBrowser(session).one(run.id)
        tiles = await review.accuracy(run.id)

        assert (card.review.reviewed, card.review.disagreements) == (4, 1)
        missed = sum(advice.advised - advice.agreed for advice in tiles.by_advice.values())
        assert (card.review.reviewed, card.review.disagreements) == (tiles.decided, missed)

    async def test_carried_decision_counts_in_its_run_but_once_overall(
        self, session: AsyncSession
    ) -> None:
        """Перенесённое решение стоит во вкладке прогона — в его колонке и плитках оно
        есть. По всем прогонам — нет: это копия, одно решение считается один раз."""
        run = await _run(session, found_by={"old.example.test": ["k"]})
        await _judged(session, "old.example.test", "accept", review="accepted")
        await RunReview(session).queue_run(run.id, ["old.example.test"])

        card = await RunBrowser(session).one(run.id)

        assert card.review.reviewed == 1
        assert (await RunReview(session).accuracy(run.id)).decided == 1
        assert (await RunReview(session).accuracy()).decided == 0

    async def test_queue_is_stronger_than_selection_which_adds_the_rest(
        self, session: AsyncSession
    ) -> None:
        """Решение в очереди сильнее «Отбора» — с ним сходятся плитки рассмотрения.
        «Отбор» добавляет домены, о которых очередь молчит, — и отрезанные судьёй."""
        hosts = ["both.example.test", "cut.example.test"]
        run = await _run(session, found_by={host: ["k"] for host in hosts})
        both = await _judged(session, "both.example.test", "accept")
        both.human_intent = "sells_own"
        session.add(
            DomainModel(
                host="cut.example.test",
                judge_recommendation="reject",
                judge_decided_by="rule",
                human_intent="publisher",
            )
        )
        await session.flush()
        review = RunReview(session)
        await review.queue_run(run.id, hosts)
        ids = await _candidate_ids(session, run.id)
        await review.decide(run.id, [ids["both.example.test"]], Decision.ACCEPTED, by="a")

        card = await RunBrowser(session).one(run.id)

        assert (card.review.reviewed, card.review.disagreements) == (2, 1)


class TestExclusionsByName:
    def test_only_undisputed_classes_are_cut_by_name(self) -> None:
        """По имени — только зона и платформа. «Похоже на бренд» сюда не
        идёт: правило судьи отрезало cloudways.com со страницей для авторов."""
        found = by_name(["nih.gov", "cornell.edu", "reddit.com", "substack.com", "seo-lab.example"])

        assert found == {
            "nih.gov": ExclusionReason.PUBLIC_ZONE,
            "cornell.edu": ExclusionReason.PUBLIC_ZONE,
            "reddit.com": ExclusionReason.PLATFORM,
            "substack.com": ExclusionReason.PLATFORM,
        }


class TestLetterScope:
    async def test_runs_of_different_countries_are_refused(self, session: AsyncSession) -> None:
        us, za = await _run(session, country="us"), await _run(session, country="za")

        with pytest.raises(LetterScopeError, match="разных стран"):
            await run_scope(LetterRepository(session), [us.id, za.id])

    async def test_contacts_still_searched_block_the_build(self, session: AsyncSession) -> None:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")
        review = RunReview(session)
        await review.queue_run(run.id, ["blog.test"])
        ids = await _candidate_ids(session, run.id)
        await review.decide(run.id, [ids["blog.test"]], Decision.ACCEPTED, by="a")

        with pytest.raises(LetterScopeError, match="Контакты ещё не искали у 1"):
            await run_scope(LetterRepository(session), [run.id])

    async def test_only_accepted_of_the_chosen_runs_are_written_to(
        self, session: AsyncSession
    ) -> None:
        chosen, other = await _run(session), await _run(session)
        for host in ("in.test", "rejected.test", "elsewhere.test"):
            await measured(
                session, await make_donor(session, host, email=f"info@{host}", review=None)
            )
        review = RunReview(session)
        await review.queue_run(chosen.id, ["in.test", "rejected.test"])
        await review.queue_run(other.id, ["elsewhere.test"])
        chosen_ids = await _candidate_ids(session, chosen.id)
        other_ids = await _candidate_ids(session, other.id)
        await review.decide(chosen.id, [chosen_ids["in.test"]], Decision.ACCEPTED, by="a")
        await review.decide(chosen.id, [chosen_ids["rejected.test"]], Decision.REJECTED, by="a")
        await review.decide(other.id, [other_ids["elsewhere.test"]], Decision.ACCEPTED, by="a")
        for host in ("in.test", "elsewhere.test"):
            donor = await _donor(session, host)
            donor.contact_status = ContactStatus.FOUND
            donor.contact_attempted_at = NOW
        await session.flush()

        picked = await LetterRepository(session).candidates(
            Stage.DONORS, limit=10, run_ids=[chosen.id]
        )

        assert [c.host for c in picked] == ["in.test"]


class FakeJob:
    id = "job-из-теста"


class FakeQueue:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def enqueue(self, *args: Any, **_: Any) -> FakeJob:
        self.calls.append(args)
        return FakeJob()


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> FakeQueue:
    fake = FakeQueue()
    monkeypatch.setattr("backend.api.review.routes.contacts_queue", lambda: fake)
    monkeypatch.setattr("backend.api.review.routes.remember_contacts_job", lambda _: None)
    return fake


@pytest.fixture
async def viewer_token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user(
        "смотрит@site-sample.com", role=UserRole.OPERATOR, permissions={"prices": False}
    )
    return await sign_in("смотрит@site-sample.com")


@pytest.fixture
async def operator_token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("оператор@site-sample.com", role=UserRole.OPERATOR)
    return await sign_in("оператор@site-sample.com")


#: Маршрут, право, тело. Смотреть — `view`, решать — `prices`.
ROUTES: list[tuple[str, str, dict[str, Any] | None, str]] = [
    ("GET", "/api/review/runs/{run}", None, "view"),
    (
        "POST",
        "/api/review/runs/{run}/decide",
        {"candidate_ids": [1], "decision": "accepted"},
        "prices",
    ),
    ("GET", "/api/review/accuracy", None, "view"),
    # Резерв (20.10.2026): смотреть — `view`, взять на рассмотрение — `prices`, как решение.
    ("GET", "/api/review/reserve", None, "view"),
    ("POST", "/api/review/reserve/take", {"items": [{"run_id": 1, "domain_id": 1}]}, "prices"),
]


class TestApi:
    async def test_table_covers_every_route(self, api_app: Any) -> None:
        in_app = {
            (method.upper(), path)
            for path, methods in api_app.openapi()["paths"].items()
            if path.startswith("/api/review")
            for method in methods
        }
        in_table = {(method, path.replace("{run}", "{run_id}")) for method, path, _, _ in ROUTES}
        assert in_app == in_table

    async def test_accepting_queues_the_contact_search(
        self, client: AsyncClient, operator_token: str, session: AsyncSession, queue: FakeQueue
    ) -> None:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")
        await RunReview(session).queue_run(run.id, ["blog.test"])
        await session.commit()
        ids = await _candidate_ids(session, run.id)

        response = await client.post(
            f"/api/review/runs/{run.id}/decide",
            json={"candidate_ids": [ids["blog.test"]], "decision": "accepted"},
            headers=bearer(operator_token),
        )

        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 1
        assert len(queue.calls) == 1

    async def test_rejecting_queues_nothing(
        self, client: AsyncClient, operator_token: str, session: AsyncSession, queue: FakeQueue
    ) -> None:
        run = await _run(session)
        await _judged(session, "brand.test", "reject")
        await RunReview(session).queue_run(run.id, ["brand.test"])
        await session.commit()
        ids = await _candidate_ids(session, run.id)

        response = await client.post(
            f"/api/review/runs/{run.id}/decide",
            json={"candidate_ids": [ids["brand.test"]], "decision": "rejected"},
            headers=bearer(operator_token),
        )

        assert response.status_code == 200
        assert queue.calls == []

    async def test_viewer_sees_but_does_not_decide(
        self, client: AsyncClient, viewer_token: str, session: AsyncSession, queue: FakeQueue
    ) -> None:
        run = await _run(session)
        await session.commit()

        seen = await client.get(f"/api/review/runs/{run.id}", headers=bearer(viewer_token))
        decided = await client.post(
            f"/api/review/runs/{run.id}/decide",
            json={"candidate_ids": [1], "decision": "accepted"},
            headers=bearer(viewer_token),
        )

        assert seen.status_code == 200
        assert decided.status_code == 403

    async def test_unknown_run_is_a_404(self, client: AsyncClient, operator_token: str) -> None:
        response = await client.get("/api/review/runs/999999", headers=bearer(operator_token))
        assert response.status_code == 404


class TestChangingYourMind:
    """Требование Anthony 24.09.2026: отклонённого по ошибке можно вернуть,
    принятого — вернуть в «предложен» и затем отклонить. На каждом шаге
    проверяется то, что от решения зависит: донор, гейт следующего
    прогона, поиск контактов."""

    async def _one(self, session: AsyncSession) -> tuple[RunModel, int]:
        run = await _run(session)
        await _judged(session, "blog.test", "accept")
        await RunReview(session).queue_run(run.id, ["blog.test"])
        return run, (await _candidate_ids(session, run.id))["blog.test"]

    async def _state(self, session: AsyncSession) -> tuple[str | None, bool, list[str]]:
        donor = await _donor(session, "blog.test")
        excluded = await Exclusions(session).excluded_hosts(["blog.test"], now=NOW)
        contacts = await ContactRepository(session).pending_hosts(now=NOW)
        return donor.review, "blog.test" in excluded, contacts

    async def test_accepted_goes_back_to_pending_and_then_to_rejected(
        self, session: AsyncSession
    ) -> None:
        run, cid = await self._one(session)
        review = RunReview(session)

        await review.decide(run.id, [cid], Decision.ACCEPTED, by="a")
        assert await self._state(session) == ("accepted", False, ["blog.test"])

        await review.decide(run.id, [cid], Decision.PENDING, by="a")
        assert await self._state(session) == (None, False, [])

        await review.decide(run.id, [cid], Decision.REJECTED, by="a")
        assert await self._state(session) == ("rejected", True, [])

    async def test_rejected_by_mistake_comes_back(self, session: AsyncSession) -> None:
        run, cid = await self._one(session)
        review = RunReview(session)

        await review.decide(run.id, [cid], Decision.REJECTED, by="a")
        assert await self._state(session) == ("rejected", True, [])

        await review.decide(run.id, [cid], Decision.PENDING, by="a")
        assert await self._state(session) == (None, False, [])

        await review.decide(run.id, [cid], Decision.ACCEPTED, by="a")
        assert await self._state(session) == ("accepted", False, ["blog.test"])

    async def test_undone_decision_leaves_the_judge_score(self, session: AsyncSession) -> None:
        """Отменённое решение не должно считаться мнением человека."""
        run, cid = await self._one(session)
        review = RunReview(session)
        await review.decide(run.id, [cid], Decision.REJECTED, by="a")

        await review.decide(run.id, [cid], Decision.PENDING, by="a")

        assert (await review.accuracy()).decided == 0

    async def test_the_whole_cycle_through_the_api(
        self, client: AsyncClient, operator_token: str, session: AsyncSession, queue: FakeQueue
    ) -> None:
        run, cid = await self._one(session)
        await session.commit()

        for decision in ("accepted", "pending", "rejected", "pending", "accepted"):
            response = await client.post(
                f"/api/review/runs/{run.id}/decide",
                json={"candidate_ids": [cid], "decision": decision},
                headers=bearer(operator_token),
            )
            assert response.status_code == 200, (decision, response.text)

        page = await client.get(
            f"/api/review/runs/{run.id}?status=accepted", headers=bearer(operator_token)
        )
        assert [row["host"] for row in page.json()["rows"]] == ["blog.test"]


class TestSellersFirst:
    """Внутри яруса первыми — те, кто сам продаёт размещение: для
    гест-постинга это главный признак донора."""

    async def _queue(self, session: AsyncSession, *hosts: str) -> list[str]:
        run = await _run(session)
        review = RunReview(session)
        await review.queue_run(run.id, list(hosts))
        page = await review.page(run.id, status=Decision.PENDING)
        return [row.domain.host for row in page.rows]

    async def _dr(self, session: AsyncSession, host: str, dr: int) -> None:
        (await _donor(session, host)).dr = dr
        await session.flush()

    async def test_door_lifts_a_smaller_site_above_a_bigger_one(
        self, session: AsyncSession
    ) -> None:
        plain = await _judged(session, "plain.test", "accept")
        seller = await _judged(session, "seller.test", "accept")
        seller.site_door = "меню главной: «Advertise»"
        await self._dr(session, plain.host, 60)
        await self._dr(session, seller.host, 30)

        order = await self._queue(session, "plain.test", "seller.test")

        assert order == ["seller.test", "plain.test"]

    async def test_row_says_why_it_is_first(self, session: AsyncSession) -> None:
        seller = await _judged(session, "seller.test", "accept")
        seller.site_door = "меню главной: «Advertise»"
        await session.flush()
        run = await _run(session)
        review = RunReview(session)
        await review.queue_run(run.id, ["seller.test"])

        page = await review.page(run.id, status=Decision.PENDING)

        assert page.rows[0].sells == "меню главной: «Advertise»"

    async def test_judge_and_answer_count_too(self, session: AsyncSession) -> None:
        await _judged(session, "plain.test", "accept")
        await _judged(session, "judged.test", "accept", intent="sells_placement")
        answered = await _judged(session, "answered.test", "accept")
        answered.seller_answer = "sells"
        for host, dr in (("plain.test", 70), ("judged.test", 40), ("answered.test", 20)):
            await self._dr(session, host, dr)

        order = await self._queue(session, "plain.test", "judged.test", "answered.test")

        assert order == ["judged.test", "answered.test", "plain.test"]

    async def test_no_from_the_site_beats_any_door(self, session: AsyncSession) -> None:
        """«Не продаём» — ответ самого сайта, сильнее меню и судьи: такой
        сайт уходит к сомнительным и признака «продаёт» не несёт."""
        await _judged(session, "plain.test", "accept")
        refused = await _judged(session, "refused.test", "accept", intent="sells_placement")
        refused.site_door = "меню главной: «Advertise»"
        refused.seller_answer = "declines"
        await session.flush()
        run = await _run(session)
        review = RunReview(session)
        await review.queue_run(run.id, ["plain.test", "refused.test"])

        page = await review.page(run.id, status=Decision.PENDING, show_doubtful=True)

        assert [row.domain.host for row in page.rows] == ["plain.test", "refused.test"]
        assert page.rows[-1].sells is None

    async def test_human_opinion_beats_judge_and_door(self, session: AsyncSession) -> None:
        await _judged(session, "plain.test", "accept")
        overruled = await _judged(session, "overruled.test", "accept", intent="sells_placement")
        overruled.site_door = "меню главной: «Advertise»"
        overruled.human_intent = "editorial_ads"
        await self._dr(session, "plain.test", 50)
        await self._dr(session, "overruled.test", 30)

        order = await self._queue(session, "plain.test", "overruled.test")

        assert order == ["plain.test", "overruled.test"]

    async def test_a_middleman_with_a_door_is_not_lifted(self, session: AsyncSession) -> None:
        """Биржа со страницей «пишите для нас» зовёт к чужим площадкам:
        судья назвал её посредником, и дверь её не поднимает. В одной из
        очередей такие биржи стояли первыми в «посмотреть»."""
        await _judged(session, "blog.test", "review", intent="sells_own")
        market = await _judged(session, "market.test", "review", intent="link_vendor")
        market.site_door = "страница «home-improvement-write-for-us»"
        await self._dr(session, "blog.test", 60)
        await self._dr(session, "market.test", 30)
        run = await _run(session)
        review = RunReview(session)
        await review.queue_run(run.id, ["blog.test", "market.test"])

        page = await review.page(run.id, status=Decision.PENDING)

        assert [row.domain.host for row in page.rows] == ["blog.test", "market.test"]
        assert page.rows[-1].sells is None

    async def test_big_site_shelf_still_wins(self, session: AsyncSession) -> None:
        """Крупный сайт с «Advertise» продаёт рекламу, а не гостевые посты:
        полка сильнее двери — у строки, положенной до 11.10.2026."""
        big = await _judged(session, "forbes.test", "accept")
        big.site_door = "меню главной: «Advertise»"
        await _judged(session, "niche-blog.test", "accept")
        await self._dr(session, "forbes.test", 94)
        await self._dr(session, "niche-blog.test", 30)
        run = await _run(session)
        session.add(RunCandidateModel(run_id=run.id, domain_id=big.id))
        await session.flush()
        review = RunReview(session)
        await review.queue_run(run.id, ["forbes.test", "niche-blog.test"])

        page = await review.page(run.id, status=Decision.PENDING)

        assert [row.domain.host for row in page.rows] == ["niche-blog.test", "forbes.test"]
