"""Проход судьи сегмента по кандидатам прогона на настоящей базе: стоп-лист до судьи, кэш
вердиктов, выключенный судья, партии со строкой расхода, сбой одного сайта.

Подделки выдачи, модели и сайтов — те же, что у прогона целиком (`test_sales_segment_run.py`).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from backend.config import sales as sales_cfg
from backend.config.judge import JudgeMode
from backend.features.core.domain import Stage, SuppressionReason
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.sales import segment_judging, segment_window
from backend.features.sales.models import SalesStoplistModel
from backend.features.sales.segment_facts import SiteFacts
from backend.features.sales.segment_judge import (
    JUDGE_OFF,
    PROMPT_VERSION,
    SegmentClient,
    SegmentVerdict,
    segment_digest,
)
from backend.features.sales.segment_judging import judge_run
from backend.features.sales.segment_models import (
    Decider,
    Lane,
    SalesSegmentCandidateModel,
    SalesSegmentVerdictModel,
)
from backend.features.sales.segment_window import Ask, Judged, Site
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import HoldBook
from tests.segment_facts_fakes import facts
from tests.test_sales_segment_judge import MODEL_KEY
from tests.test_sales_segment_run import (
    ANSWERS,
    NEWS,
    PARTS,
    PLATFORM,
    SEGMENT,
    SHOP,
    TITLES,
    Model,
    hypothesis,
    make_run,
)

Candidate = SalesSegmentCandidateModel


async def candidates(
    session: AsyncSession, run_id: int, owner_id: int, *hosts: str
) -> list[Candidate]:
    """Кандидаты прогона, как их заводит выдача: текст страницы и «ещё не судили»."""
    made = []
    for host in hosts:
        domain = await session.scalar(select(DomainModel).where(DomainModel.host == host))
        if domain is None:
            domain = DomainModel(host=host)
            session.add(domain)
            await session.flush()
        made.append(
            Candidate(
                run_id=run_id,
                hypothesis_id=owner_id,
                domain_id=domain.id,
                page_title=TITLES.get(host, host),
                page_description=f"О сайте {host}",
                lane=Lane.PENDING,
            )
        )
    session.add_all(made)
    await session.commit()
    return made


def _about(hosts: list[str]) -> dict[str, Any]:
    """Ответ «издание» с цитатой из описания каждого сайта (`candidates`): цитата находится, и
    второго вопроса модели нет — меряется окно, а не второй шанс цитате."""
    return {
        host: facts("no", f"О сайте {host}", "пишет о чужих, сам не продаёт", kind="media")
        for host in hosts
    }


def judge(model: Model) -> SegmentClient:
    return SegmentClient(
        httpx.AsyncClient(transport=httpx.MockTransport(model)),
        model="gpt-5-mini",
        api_key=MODEL_KEY,
    )


async def test_a_fresh_verdict_of_the_same_prompt_and_segment_costs_no_tokens(
    session: AsyncSession,
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    [shop] = await candidates(session, run.id, owner.id, SHOP)
    session.add(
        SalesSegmentVerdictModel(
            domain_id=shop.domain_id,
            hypothesis_id=owner.id,
            prompt_version=PROMPT_VERSION,
            segment_digest=segment_digest(SEGMENT),
            verdict=Lane.ACCEPT,
            quote="интернет-магазин Велошоп",
            reason="магазин велосипедов",
            model="gpt-5-mini",
            decided_by=Decider.MODEL,
            tokens=613,
            # Судья v4 кэширует факты: полосу по ним ставит таблица правил, без модели.
            facts=SiteFacts("own", "yes", "интернет-магазин Велошоп", "магазин").as_json(),
        )
    )
    await session.commit()
    model = Model(ANSWERS)

    tally = await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert model.asked == []
    assert (tally.from_cache, tally.judged, tally.tokens) == (1, 0, 0)
    assert (shop.lane, shop.quote) == (Lane.ACCEPT, "интернет-магазин Велошоп")


async def test_another_segment_description_is_a_new_question(session: AsyncSession) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    [shop] = await candidates(session, run.id, owner.id, SHOP)
    session.add(
        SalesSegmentVerdictModel(
            domain_id=shop.domain_id,
            hypothesis_id=owner.id,
            prompt_version=PROMPT_VERSION,
            segment_digest=segment_digest("Другой сегмент."),
            verdict=Lane.REJECT,
            reason="не тот сегмент",
            decided_by=Decider.MODEL,
        )
    )
    await session.commit()
    model = Model(ANSWERS)

    await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert model.asked == [SHOP]
    assert shop.lane == Lane.ACCEPT
    count = await session.scalar(select(func.count()).select_from(SalesSegmentVerdictModel))
    assert count == 2  # прежний вердикт остался — по нему меряется прежняя версия вопроса


async def test_a_switched_off_judge_asks_nobody_and_hands_every_site_to_a_human(
    session: AsyncSession,
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner, mode=JudgeMode.OFF)
    shop, platform = await candidates(session, run.id, owner.id, SHOP, PLATFORM)
    model = Model(ANSWERS)

    await judge_run(
        session, run_id=run.id, segment=SEGMENT, mode=JudgeMode.OFF, client=judge(model), home=None
    )

    assert model.asked == []
    assert (shop.lane, shop.reason, shop.verdict) == (Lane.REVIEW, JUDGE_OFF, None)
    # Правило по домену бесплатно и режет и без модели.
    assert (platform.lane, platform.decided_by) == (Lane.REJECT, Decider.RULE)


async def test_a_switched_off_judge_does_not_let_a_cached_verdict_decide(
    session: AsyncSession,
) -> None:
    """Выключенный судья — решает человек: прежний «принять» модели из кэша сайт не принимает."""
    owner = await hypothesis(session)
    run = await make_run(session, owner, mode=JudgeMode.OFF)
    [shop] = await candidates(session, run.id, owner.id, SHOP)
    session.add(
        SalesSegmentVerdictModel(
            domain_id=shop.domain_id,
            hypothesis_id=owner.id,
            prompt_version=PROMPT_VERSION,
            segment_digest=segment_digest(SEGMENT),
            verdict=Lane.ACCEPT,
            quote="интернет-магазин Велошоп",
            reason="магазин велосипедов",
            decided_by=Decider.MODEL,
        )
    )
    await session.commit()

    await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.OFF,
        client=judge(Model(ANSWERS)),
        home=None,
    )

    assert (shop.lane, shop.reason) == (Lane.REVIEW, JUDGE_OFF)


async def test_each_call_writes_its_own_bill(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, model_holds: HoldBook
) -> None:
    monkeypatch.setattr(segment_window, "BATCH", 2)
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    hosts = [f"velo-{n}-sample.com" for n in ("one", "two", "three")]
    await candidates(session, run.id, owner.id, *hosts)
    model = Model(_about(hosts), tokens=401)

    tally = await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    # Счёт пишет сам вызов модели (`post_chat`, 30.11.2026): строка на вызов, а не на чекпоинт окна.
    bills = [n for name, n, *_ in model_holds.facts() if name == "sales_segment_judge" and n]
    assert bills == [401, 401, 401]
    assert tally.tokens == 3 * 401


async def test_one_site_failing_does_not_stop_the_others(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    shop, news = await candidates(session, run.id, owner.id, SHOP, NEWS)
    real = segment_window._one

    async def broken(site: Site, ask: Ask, known: SegmentVerdict | None) -> Judged:
        if site.host == NEWS:
            raise RuntimeError("ошибка кода")
        return await real(site, ask, known)

    monkeypatch.setattr(segment_window, "_one", broken)

    tally = await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(Model(ANSWERS)),
        home=None,
    )

    assert (shop.lane, news.lane, tally.failed) == (Lane.ACCEPT, Lane.PENDING, 1)


async def test_a_human_decision_on_an_unanswered_site_is_not_judged_over(
    session: AsyncSession,
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    [shop] = await candidates(session, run.id, owner.id, SHOP)
    shop.lane, shop.unanswered, shop.decided_by = Lane.REJECT, True, Decider.HUMAN
    await session.commit()
    model = Model(ANSWERS)

    await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert model.asked == []
    assert shop.lane == Lane.REJECT


# --- стоп-лист до судьи -------------------------------------------------------------------------


async def _stoplisted(session: AsyncSession, host: str, **row: Any) -> None:
    """Строка общего стоп-листа на домен кандидата; по умолчанию — человека, без этапа."""
    domain_id = await session.scalar(select(DomainModel.id).where(DomainModel.host == host))
    session.add(
        SuppressionModel(domain_id=domain_id, **{"reason": SuppressionReason.MANUAL, **row})
    )
    await session.commit()


async def test_a_stoplisted_domain_is_cut_before_the_judge_and_costs_nothing(
    session: AsyncSession,
) -> None:
    """Ревью #340: домен из стоп-листа оплачивал модель и платную ступень поиска адреса и
    отсеивался только очисткой лидов. Теперь — правилом до кэша, главной и модели, а
    остальных партия судит как раньше."""
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    own, shared, judged = await candidates(session, run.id, owner.id, SHOP, NEWS, PARTS)
    session.add(SalesStoplistModel(host=SHOP))
    await _stoplisted(session, NEWS)
    model = Model(ANSWERS)

    tally = await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert model.asked == [PARTS]
    assert (own.lane, own.decided_by, own.verdict, own.reason) == (
        Lane.REJECT,
        Decider.RULE,
        None,
        segment_judging.STOPLIST_OWN,
    )
    assert (shared.lane, shared.decided_by, shared.reason) == (
        Lane.REJECT,
        Decider.RULE,
        segment_judging.STOPLIST_SHARED,
    )
    assert judged.lane == Lane.ACCEPT
    assert tally.by_rule == 2
    remembered = set(await session.scalars(select(SalesSegmentVerdictModel.domain_id)))
    assert remembered == {judged.domain_id}, "строку стоп-листа снимают — вердиктом она не ложится"


async def test_a_switched_off_judge_still_cuts_the_stoplist(session: AsyncSession) -> None:
    """Выключенный судья отдаёт человеку всех — кроме стоп-листа: его человеку решать нечего."""
    owner = await hypothesis(session)
    run = await make_run(session, owner, mode=JudgeMode.OFF)
    shop, news = await candidates(session, run.id, owner.id, SHOP, NEWS)
    await _stoplisted(session, SHOP, stage=Stage.SALES)

    await judge_run(
        session, run_id=run.id, segment=SEGMENT, mode=JudgeMode.OFF, client=None, home=None
    )

    assert (shop.lane, shop.decided_by, shop.reason) == (
        Lane.REJECT,
        Decider.RULE,
        segment_judging.STOPLIST_SHARED,
    )
    assert (news.lane, news.reason) == (Lane.REVIEW, JUDGE_OFF)


@pytest.mark.parametrize(
    ("row", "cut"),
    [
        ({}, True),
        ({"stage": Stage.DONORS, "reason": SuppressionReason.UNSUBSCRIBED}, True),
        ({"stage": Stage.DONORS}, False),
        ({"expires_at": datetime(2020, 1, 1, tzinfo=UTC)}, False),
    ],
    ids=["without-stage", "asked-not-to-write-elsewhere", "other-stage-decision", "expired"],
)
async def test_a_shared_row_cuts_only_when_it_holds_sales(
    session: AsyncSession, row: dict[str, Any], cut: bool
) -> None:
    """Общий стоп-лист — тем же правилом, что у очистки и отправки (`suppressions.holds_sales`):
    чужой этап держит продажи, только если человек сам просил не писать; истёкшая — никого."""
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    [shop] = await candidates(session, run.id, owner.id, SHOP)
    await _stoplisted(session, SHOP, **row)
    model = Model(ANSWERS)

    await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert (shop.reason == segment_judging.STOPLIST_SHARED) is cut
    assert model.asked == ([] if cut else [SHOP])


# --- скользящее окно ------------------------------------------------------------------------------


def test_the_window_is_a_sales_setting_of_its_own_sixteen_by_default() -> None:
    """Своя настройка продаж: общий `JUDGE_CONCURRENCY` — у судьи доноров, и правка его там не
    должна менять сбор продаж."""
    field = sales_cfg._Sales.model_fields["segment_judge_concurrency"]

    assert field.default == 16
    assert field.validation_alias == "SALES_SEGMENT_JUDGE_CONCURRENCY"


async def test_the_window_holds_at_most_n_sites_at_once(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sales_cfg, "SEGMENT_JUDGE_CONCURRENCY", 3)
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    hosts = [f"velo-{n}-sample.com" for n in range(10)]
    await candidates(session, run.id, owner.id, *hosts)
    real = segment_window._one
    inside = {"now": 0, "peak": 0}

    async def counted(site: Site, ask: Ask, known: SegmentVerdict | None) -> Judged:
        inside["now"] += 1
        inside["peak"] = max(inside["peak"], inside["now"])
        await asyncio.sleep(0.01)
        try:
            return await real(site, ask, known)
        finally:
            inside["now"] -= 1

    monkeypatch.setattr(segment_window, "_one", counted)
    model = Model(_about(hosts))

    await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert inside["peak"] == 3
    assert sorted(model.asked) == sorted(hosts)


async def test_a_slow_site_does_not_hold_the_others(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Партия ждала самый медленный сайт; окно — нет: пока один висит, остальные судятся и
    ложатся чекпоинтами."""
    monkeypatch.setattr(sales_cfg, "SEGMENT_JUDGE_CONCURRENCY", 2)
    monkeypatch.setattr(segment_window, "BATCH", 2)
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    slow, *others = [f"velo-{name}-sample.com" for name in ("slow", "a", "b", "c", "d", "e")]
    await candidates(session, run.id, owner.id, slow, *others)
    real = segment_window._one
    done: list[str] = []
    others_done = asyncio.Event()
    landed_meanwhile: list[int] = []

    async def stuck(site: Site, ask: Ask, known: SegmentVerdict | None) -> Judged:
        if site.host == slow:
            await asyncio.wait_for(others_done.wait(), timeout=5)
            landed_meanwhile.append(
                int(
                    await session.scalar(
                        select(func.count()).where(
                            Candidate.run_id == run.id, Candidate.lane != Lane.PENDING
                        )
                    )
                    or 0
                )
            )
        judged = await real(site, ask, known)
        done.append(site.host)
        if len(done) == len(others):
            others_done.set()
        return judged

    monkeypatch.setattr(segment_window, "_one", stuck)
    model = Model(_about([slow, *others]))

    tally = await asyncio.wait_for(
        judge_run(
            session,
            run_id=run.id,
            segment=SEGMENT,
            mode=JudgeMode.ENFORCE,
            client=judge(model),
            home=None,
        ),
        timeout=10,
    )

    assert done == [*others, slow]
    assert landed_meanwhile[0] >= 4, "чекпоинты шли, пока медленный сайт висел"
    assert (tally.judged, tally.failed) == (6, 0)


async def test_a_human_decision_in_the_middle_of_the_pass_is_not_overwritten(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Человек решил сайт «на проверку» (модель прошлого прохода не ответила), пока проход его
    судит: полоса ложится условием «ещё ждёт судью», и решение человека остаётся."""
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    [shop] = await candidates(session, run.id, owner.id, SHOP)
    shop.lane, shop.unanswered, shop.reason = Lane.REVIEW, True, "модель не ответила: 503"
    await session.commit()
    real = segment_window._one

    async def meanwhile(site: Site, ask: Ask, known: SegmentVerdict | None) -> Judged:
        shop.lane, shop.decided_by, shop.reason = Lane.ACCEPT, Decider.HUMAN, "принял человек"
        await session.flush()
        return await real(site, ask, known)

    monkeypatch.setattr(segment_window, "_one", meanwhile)
    model = Model({SHOP: facts("no", "интернет-магазин Велошоп", "не тот")})

    await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(model),
        home=None,
    )

    assert model.asked == [SHOP]
    stored = await session.scalar(
        select(Candidate.lane)
        .where(Candidate.id == shop.id)
        .execution_options(populate_existing=True)
    )
    assert stored == Lane.ACCEPT
    # Вердикт модели — знание о сайте: он записан, по нему потом меряют судью против человека.
    assert await session.scalar(select(SalesSegmentVerdictModel.verdict)) == Lane.REJECT
