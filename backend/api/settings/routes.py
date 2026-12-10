"""Пороги и расход.

Пороги правит оператор — это работа с базой, а не с деньгами; но правка
заводит **новую версию**, а не переписывает старую: вердикты прошлых
прогонов должны оставаться объяснимыми. Веса и пороги Этапа 2 здесь только
показываются (`/settings/advertisers`): они — настройки окружения.

Расход смотрят все: это то же содержимое базы, что и доноры. Расход продаж —
только с правом «Продажи» (решение Anthony 10.10.2026, П2б, `runs/spending.py`), расход Этапа 2 и
его потолок — только с правом «Рекламодатели», как и веса Этапа 2.

Кап юнитов Ahrefs меняют на экране «Расход» тем же правом, что пороги (`settings`,
решение владельца 16.10.2026): «весь лимит ключа» или «не больше N», смена — строкой
истории и записью журнала. Сам кап — от ключа: экран спрашивает Ahrefs, и ответ ложится
в снимок ключа, от которого кап, цикл и «осталось» (`runs/ahrefs_cap.key_cap`).

Дневные потолки модели — там же, но своим правом «менять потолки расхода» (`spend`, слово
Anthony 29.10.2026: их поднимает администратор): общий потолок сервиса и лимиты частей от него
— продаж, агента переписки и аутрича, — строкой истории и записью журнала (`core/llm_caps.py`).

Потолок проверок адреса Hunter — тем же правом и с правом «Продажи»: это их расход (слово Anthony
02.11.2026, `core/hunter_cap.py`). Остаток учётки экран берёт из снимка сторожа, а не спрашивает
сам: учётка общая, ответ годен минуты, и Hunter недоступен — снимок остаётся со своим временем.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import actor, db_session, needs
from backend.api.settings.cap_schemas import CapBody, CapChangeCard
from backend.api.settings.hunter_schemas import HunterCapBody, HunterCapChangeCard, hunter_card
from backend.api.settings.llm_cap_schemas import LlmCapChangeCard, LlmCapsBody, llm_caps_card
from backend.api.settings.schemas import (
    LIMITS,
    RULE_LIMITS,
    AdvertiserSettingsView,
    ConsequencesView,
    CrawlSpendCard,
    SpendingView,
    ThresholdsBody,
    ThresholdsVersion,
    ThresholdsView,
    share_percent,
)
from backend.api.stage_access import STAGE_ONE, STAGE_TWO
from backend.config import crawl as crawl_cfg
from backend.features.access.permissions import has_permission, require_stage, visible_stages
from backend.features.access.repository import AccessRepository
from backend.features.ahrefs.client import AhrefsClient, AhrefsError
from backend.features.ahrefs.units import Quota
from backend.features.contacts.hunter_account import snapshot as hunter_snapshot
from backend.features.core import hunter_cap, llm_caps
from backend.features.core.domain import AuditAction, Permission, Stage
from backend.features.core.models.access import UserModel
from backend.features.crawl import selection_settings
from backend.features.donors.geo import assert_settings_allow_limited_fetch
from backend.features.ops import cap_journal
from backend.features.runs.ahrefs_cap import cap_changes, key_cap, set_ahrefs_cap
from backend.features.runs.ahrefs_key import remember
from backend.features.runs.spending import SpendingRepository, crawl_spent_this_month
from backend.features.runs.thresholds import (
    ThresholdsRepository,
    consequences,
    default_rules,
    defaults,
    in_force,
    rules_in_force,
)
from backend.features.serp.dataforseo import SerpError
from backend.features.serp.factory import UnknownProviderError, build_provider

logger = logging.getLogger(__name__)
router = APIRouter(tags=["настройки"])

_settler = Depends(needs(Permission.SETTINGS))

#: Кто пользуется ключом Ahrefs: прогоны доноров и DR кандидатов в рекламодатели.
AHREFS_STAGES = (Permission.DONORS, Permission.ADVERTISERS)
AHREFS_NOT_YOURS = "Кап Ahrefs меняет учётка доноров или рекламодателей: продажи им не пользуются"
_spender = Depends(needs(Permission.SPEND))
_viewer = Depends(needs(Permission.VIEW))
_usage = Depends(needs(Permission.USAGE))


def _clamped(name: str, value: int) -> int:
    """Умолчание окружения — в границах поля: за ними экран «Пороги» не открылся бы вовсе
    (схема ответа отказала бы пятисоткой), а так он показывает ближайшее допустимое,
    и журнал называет переменную, которую поправить."""
    low, high = {**LIMITS, **RULE_LIMITS}[name]
    kept = min(max(value, low), high)
    if kept != value:
        logger.warning(
            "пороги: умолчание окружения для %s = %s вне границ %s…%s, на экране — %s",
            name,
            value,
            low,
            high,
            kept,
        )
    return kept


def _defaults_body() -> ThresholdsBody:
    values, rules = defaults(), default_rules()
    return ThresholdsBody(
        min_dr=_clamped("min_dr", values.min_dr),
        min_org_traffic=_clamped("min_org_traffic", values.min_org_traffic),
        min_refdomains=_clamped("min_refdomains", values.min_refdomains),
        min_keywords=_clamped("min_keywords", values.min_keywords),
        max_dr=_clamped("max_dr", values.max_dr),
        geo_top_n=_clamped("geo_top_n", rules.geo.top_n),
        geo_min_share_percent=_clamped("geo_min_share_percent", share_percent(rules.geo.min_share)),
        metrics_ttl_days=_clamped("metrics_ttl_days", rules.metrics_ttl_days),
    )


@router.get(
    "/settings/thresholds",
    response_model=ThresholdsView,
    summary="Пороги и их версии",
    dependencies=[STAGE_ONE],
)
async def current_thresholds(
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> ThresholdsView:
    repository = ThresholdsRepository(session)
    current = await repository.current()
    return ThresholdsView(
        current=None if current is None else ThresholdsVersion.of(current),
        defaults=_defaults_body(),
        history=[ThresholdsVersion.of(version) for version in await repository.history()],
    )


@router.post(
    "/settings/preview",
    response_model=ConsequencesView,
    summary="Эти пороги против действующих — до сохранения",
    dependencies=[STAGE_ONE],
)
async def preview(
    body: ThresholdsBody,
    _: UserModel = _settler,
    session: AsyncSession = Depends(db_session),
) -> ConsequencesView:
    """Сравнить пороги с действующими по метрикам доменов базы, ничего не сохраняя.

    Обе стороны — тем же правилом, что у прогона: второй экземпляр правила
    разошёлся бы с настоящим при первой правке. Действующие — те, что возьмёт
    следующий прогон (`in_force`), а не сохранённые вердикты: те ставят ещё регион
    и прошлые версии порогов (проверка прода 10.10.2026).
    """
    donors = await ThresholdsRepository(session).donors()
    now = await in_force(session)
    return ConsequencesView.of(consequences(donors, body.to_thresholds(now.max_dr), in_force=now))


@router.post(
    "/settings/thresholds",
    response_model=ThresholdsVersion,
    summary="Новая версия порогов",
    dependencies=[STAGE_ONE],
)
async def save_thresholds(
    body: ThresholdsBody,
    author: UserModel = _settler,
    session: AsyncSession = Depends(db_session),
) -> ThresholdsVersion:
    # Правило региона и срок метрик — части той же версии: не присланное берётся
    # из действующей, и несогласованное правило — отказ словами до записи (`geo.py`).
    rules = body.with_rules_of(await rules_in_force(session))
    assert_settings_allow_limited_fetch(rules.geo.top_n, rules.geo.min_share)
    repository = ThresholdsRepository(session)
    settings = await repository.save(rules.thresholds, author=author.email, rules=rules)
    await AccessRepository(session).record(
        AuditAction.THRESHOLDS_CHANGED,
        author_id=author.id,
        target=f"settings:{settings.id}",
        details={
            "версия": settings.version,
            "dr": body.min_dr,
            "трафик": body.min_org_traffic,
            "реф. домены": body.min_refdomains,
            "ключи": body.min_keywords,
            "крупный сайт, DR выше": rules.thresholds.max_dr,
            "топ стран": rules.geo.top_n,
            "доля страны, %": share_percent(rules.geo.min_share),
            "срок метрик, дней": rules.metrics_ttl_days,
        },
    )
    await session.commit()
    return ThresholdsVersion.of(settings)


@router.get(
    "/settings/advertisers",
    response_model=AdvertiserSettingsView,
    summary="Веса, пороги и «кому не пишем» Этапа 2 — что действует",
    dependencies=[STAGE_TWO],
)
async def advertiser_settings(_: UserModel = _viewer) -> AdvertiserSettingsView:
    """Чем обход судит ссылки сейчас. Только чтение: значения Этапа 2 — настройками
    окружения (`config/advertisers.py`), а не версиями, как пороги Этапа 1: пересчёт
    кандидатов обязан переписать вердикт новыми весами, а не сохранить прежний."""
    return AdvertiserSettingsView.of(selection_settings.in_force())


@router.get("/usage", response_model=SpendingView, summary="Расход по статьям")
async def usage(
    user: UserModel = _usage,
    session: AsyncSession = Depends(db_session),
) -> SpendingView:
    """Расход с начала месяца, остаток у провайдера и кап Ahrefs в цикле ключа.

    Недоступный остаток — не повод прятать расход: своя таблица знает,
    на что мы потратили, и этот ответ не зависит от провайдера. Поэтому
    неудача запроса остатка отдаётся отдельным полем, а не пятисоткой.

    Без права «Продажи» — расход без операций продаж, весь: статьи, суммы и итог
    сходятся, а `sales_hidden` говорит экрану, что итог — без продаж (П2б). Без права
    «Рекламодатели» так же нет расхода Этапа 2 (`advertisers_hidden`).

    Платный обход Этапа 2 — своей строкой против своего потолка: потрачено тем же
    числом, с которым потолок сравнивает сам обход. Без права этапа — пустой карточкой.

    Ответ Ahrefs ложится в снимок ключа до чтения капа: размер ключа, цикл и «осталось»
    экран показывает на эту минуту, а не по прошлому снимку (16.10.2026).
    """
    stages = visible_stages(actor(user))
    spending = await SpendingRepository(session).since_month_start(stages=stages)
    serp_balance = await _serp_balance()
    ahrefs_balance = await _ahrefs_balance(session)
    view = SpendingView.of(
        spending,
        serp_balance=serp_balance,
        ahrefs_balance=ahrefs_balance,
        # Кап — от ключа и с этого же экрана, остаток по нему — правилом прогона.
        cap=await key_cap(session),
        cap_changes=await cap_changes(session),
        sales_hidden=Stage.SALES not in stages,
        crawl=await _crawl_card(session, stages) if Stage.ADVERTISERS in stages else None,
        llm_caps=await llm_caps_card(session, sales=Stage.SALES in stages, now=datetime.now(UTC)),
    )
    view.advertisers_hidden = Stage.ADVERTISERS not in stages
    view.hunter = await hunter_card(session, sales=Stage.SALES in stages, now=datetime.now(UTC))
    # Снимок ключа из ответа Ahrefs — в базу: больше экран ничего не пишет.
    await session.commit()
    return view


async def _crawl_card(session: AsyncSession, stages: Collection[Stage]) -> CrawlSpendCard:
    """Платный обход Этапа 2 против своего потолка."""
    return CrawlSpendCard(
        cap_usd=None if crawl_cfg.MONTH_CAP_USD is None else _usd(crawl_cfg.MONTH_CAP_USD),
        spent_usd=await crawl_spent_this_month(session, stages=stages),
    )


async def _ahrefs_balance(session: AsyncSession) -> tuple[int | None, str | None]:
    """Остаток у Ahrefs — или почему его нет. Недоступен — отдельное поле, а не пятисотка.

    Спрашивается сырой остаток провайдера, а не бюджет прогона: бюджет — это меньшее
    из остатка и капа, и сравнивать его с нашим расходом бессмысленно (первая версия
    экрана так и показывала «израсходовано 0» при уже потраченных юнитах). Ответ —
    ещё и снимок ключа (`ahrefs_key.remember`), транзакцией запроса.
    """
    client = AhrefsClient()
    try:
        quota = Quota.from_payload(await client.limits_and_usage())
    except (AhrefsError, OSError) as exc:
        logger.warning("расход: остаток у Ahrefs недоступен (%s)", exc)
        return None, (
            "Не удалось узнать остаток у Ahrefs. Расход ниже — из своей таблицы, "
            "он от провайдера не зависит."
        )
    finally:
        await client.aclose()
    await remember(session, quota)
    return quota.available, None


@router.post(
    "/usage/ahrefs-cap",
    response_model=CapChangeCard,
    summary="Сменить кап юнитов Ahrefs: весь лимит ключа или не больше N",
    dependencies=[_usage],
)
async def change_ahrefs_cap(
    body: CapBody,
    author: UserModel = _settler,
    session: AsyncSession = Depends(db_session),
) -> CapChangeCard:
    """Новый кап — с этой минуты, под тем же правом, что пороги (решение владельца
    16.10.2026: кап меняют на экране «Расход», видно, кто, когда и что поставил), и с правом видеть
    сам экран: кап общий на все этапы, и роль этапа его не трогает (слово Anthony 02.11.2026). Учётке
    без доноров и рекламодателей менять нечего: продажи ключом не пользуются (слово Anthony 06.11.2026).

    Смена заводит строку, а не правит прежнюю, и пишет в журнал «было → стало» той же
    транзакцией, с размером ключа на минуту смены. За границами ключа или без снимка
    ключа — отказ словами до записи (`runs/ahrefs_cap.py`).
    """
    if not any(has_permission(actor(author), right) for right in AHREFS_STAGES):
        raise HTTPException(status.HTTP_403_FORBIDDEN, AHREFS_NOT_YOURS)
    done = await set_ahrefs_cap(session, body.units_cap, author=author)
    await cap_journal.ahrefs_cap(session, done, author)
    await session.commit()
    return CapChangeCard.of(done.change)


@router.post(
    "/usage/llm-caps",
    response_model=LlmCapChangeCard,
    summary="Сменить потолки модели: общий на сервис и лимиты частей от него",
)
async def change_llm_caps(
    body: LlmCapsBody,
    author: UserModel = _spender,
    session: AsyncSession = Depends(db_session),
) -> LlmCapChangeCard:
    """Новый блок — с этой минуты, правом «менять потолки расхода» (слово Anthony 29.10.2026:
    их поднимает администратор). Лимит продаж меняют ещё и с правом «Продажи» (П2б): без него
    лимит продаж остаётся прежним.

    Смена заводит строку и пишет в журнал «было → стало» той же транзакцией — и общий, и лимиты;
    «без потолка» — тоже строкой журнала: кто снял потолок, видно. Не из списка, не шагом или
    раздано больше 100 % — отказ словами до записи (`core/llm_caps.refusal`). После коммита память
    API перечитывает блок — смета, посчитанная следом, видит новый лимит.
    """
    wanted = body.block()
    await llm_caps.refresh(session)
    current = llm_caps.block()
    if current is None or current.sales != wanted.sales:
        require_stage(actor(author), Stage.SALES, "Лимит продаж")
    done = await llm_caps.set_llm_caps(session, wanted, author=author)
    await cap_journal.llm_block(session, done, author)
    await session.commit()
    await llm_caps.refresh(session)
    return LlmCapChangeCard.of(done.change)


@router.post(
    "/usage/hunter-cap",
    response_model=HunterCapChangeCard,
    summary="Сменить месячный потолок проверок адреса Hunter",
)
async def change_hunter_cap(
    body: HunterCapBody,
    author: UserModel = _spender,
    session: AsyncSession = Depends(db_session),
) -> HunterCapChangeCard:
    """Новый потолок — с этой минуты, правом «менять потолки расхода» и правом «Продажи»: проверки
    адреса — их расход (слово Anthony 02.11.2026). Проход очистки читает потолок на старте: идущий
    доходит со старым, следующий берёт новый.

    Смена заводит строку и пишет в журнал «было → стало» той же транзакцией. Выше проверок тарифа
    или меньше нуля — отказ словами до записи (`core/hunter_cap.refusal`); снимка учётки ещё нет —
    граница только от опечатки.
    """
    require_stage(actor(author), Stage.SALES, "Потолок проверок адреса")
    found = await hunter_snapshot(session)
    ceiling = None if found is None else int(found.account.verifications.available)
    done = await hunter_cap.set_verify_cap(session, body.verify_cap, ceiling=ceiling, author=author)
    await cap_journal.hunter_verify_cap(session, done, author)
    await session.commit()
    return HunterCapChangeCard.of(done.change)


def _usd(value: float) -> Decimal:
    """Деньги настройки — до цента, как их пишет журнал: `float` в ответе дал бы 0.1 + 0.2."""
    return Decimal(str(value)).quantize(Decimal("0.01"))


async def _serp_balance() -> tuple[Decimal | None, str | None]:
    """Остаток у источника выдачи. Недоступен — это отдельное поле,
    а не пятисотка: свой расход мы знаем и без провайдера.

    У запасного источника счёта в деньгах нет вовсе — он платит юнитами
    Ahrefs, и спрашивать его не о чем.
    """
    ahrefs = AhrefsClient()
    try:
        provider = build_provider(ahrefs)
    except UnknownProviderError as exc:
        # Не подключён — не авария: экран расхода обязан открываться и до
        # того, как на сервер положили ключи выдачи.
        await ahrefs.aclose()
        logger.warning("расход: источник выдачи не настроен (%s)", exc)
        return None, "Источник выдачи не подключён — остаток узнать не у кого."
    balance = getattr(provider, "balance", None)
    try:
        if balance is None:
            return None, "Выбран запасной источник выдачи — он платит юнитами, а не деньгами."
        return Decimal(str(await balance())), None
    except (SerpError, OSError) as exc:
        logger.warning("расход: остаток у источника выдачи недоступен (%s)", exc)
        return None, "Не удалось узнать остаток у источника выдачи."
    finally:
        await ahrefs.aclose()
        aclose = getattr(provider, "aclose", None)
        if aclose is not None:
            await aclose()
