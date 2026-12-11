"""Сборка очереди: от списка доноров до писем со статусом «в очереди».

Одно письмо на донора, на лучший из известных адресов — правило
из `docs/OUTREACH_THREADS.md`; не дошло — следующее на следующий адрес,
новой попыткой со своим ключом (`attempts.py`). Отбор и его воронка
живут в `recipients.py`, текст — в `compose.py` и `rewrite.py`, здесь
только порядок действий и то, что считается по дороге.

**Сборка ничего не отправляет.** Она готовит текст и ставит письма
в очередь; отправляет человек с правом на отправку, глядя на предпросмотр.
Это и есть смысл экрана писем: спорное решение видит человек.

**Письма готовятся пачками: не все разом и не по одному.** Каждое стоит вызова
модели. Двести вызовов разом упёрлись бы в лимит скорости провайдера — а это
отказы, которые выглядят как «зоны остались шаблонными»; по одному те же двести
писем — двести вызовов подряд по нескольку секунд каждый. Пачка — столько
вызовов разом, сколько задаёт `OUTREACH_BUILD_CONCURRENCY` (8; 1 — прежний порядок
по одному), а отказ по частоте провайдер повторяет с паузой (`net/retry.py`).
В очередь письма пачки ложатся по одному, в порядке отбора, каждое своей фиксацией;
потолок расхода на модель проверяется перед пачкой.

**Низкий процент отличия не отменяет письмо.** Оно встаёт в очередь
с честным числом и вердиктом рядом, и человек решает сам: отправить,
поправить руками или не писать. Тихо выбросить письмо значило бы
показать пустую очередь там, где отказала модель.

**В коридор письмо кладёт подбор зон, а не второй вызов модели.** Просьбу
«поменяй N% слов» при большой переписываемой доле модель не исполняет —
переписывает зоны почти целиком (живые прогоны 11.10.2026), и письмо уходит
за верхний край. Из того же ответа сборка берёт наибольший набор принятых зон,
с которым письмо в коридоре (`selection.py`), остальные переписанные зоны
остаются текстом шаблона; письмо, целиком лежащее в коридоре, уходит целиком.
Ни один набор не попал — письмо со всеми зонами встаёт в очередь с пометкой,
как и раньше.

**Незаполненная обязательная настройка сборку не останавливает, но
называется вслух.** Живой прогон собрал письма и потратил на них токены, не сказав
ни слова о том, что отправить нельзя ни одно: тогда не хватало физического
адреса и отписки (юридический блок снят 23.09.2026; с 11.10.2026 это имя
отправителя и его почтовый адрес в подписи).
Отказать здесь было бы неверно — очередь готовят и для того, чтобы
посмотреть текст, — а промолчать нельзя: человек нажмёт «отправить»
и узнает об этом только из отказа. Поэтому отчёт несёт список того,
чем отправка заблокирована, а сама отправка отказывает жёстко.

**Этап рассылки решает всё остальное.** Этап 1 пишет принятым донорам
выбранных прогонов и спрашивает цену; Этап 2 пишет рекламодателям,
найденным обходом, оффер под их же ссылку. У второго нет прогонов,
свой шаблон со своими запретами (`template.ADVERTISER`) и своя воронка;
кому писать, отвечает один вход `LetterRepository.candidates(stage)`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as outreach_cfg
from backend.features.contacts.quality import rejection_reason
from backend.features.contacts.verifier import EmailVerifier
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.crawl.niche import LINKS
from backend.features.crawl.promote import apply_rejections, apply_suppliers
from backend.features.letters import compose, guards
from backend.features.letters.address_gate import Picker
from backend.features.letters.finishing import cap_reached, finish, personalization
from backend.features.letters.recipients import Candidate
from backend.features.letters.repository import LetterRepository
from backend.features.letters.rewrite import Personalization, RewriteClient, RewriteResult
from backend.features.letters.scope import LetterScopeError, RunScope, run_scope
from backend.features.letters.template import Template, for_stage, of_campaign
from backend.features.letters.uniqueness import corridor_verdict
from backend.shared import llm_spend

#: Проверка прогонов рассылки живёт в `scope.py`; её имена — и отсюда, как до переезда.
__all__ = [
    "FIRST_STEP",
    "BuildReport",
    "BuildRequest",
    "LetterScopeError",
    "QueueBuilder",
    "RunScope",
    "attempt_of",
    "followup_key",
    "idempotency_key",
    "run_scope",
]

logger = logging.getLogger(__name__)

#: Первое письмо цепочки. Добивки — шаги 1 и 2 (`followups.py`).
FIRST_STEP = 0

#: Приставка номера попытки в ключе письма: `donors:site-sample.com:0:a2`.
_ATTEMPT_MARK = ":a"


def idempotency_key(*, stage: Stage, host: str, step: int, attempt: int = 1) -> str:
    """Домен плюс этап плюс шаг — и номер попытки со второй.

    Повтор задачи не должен отправить второе письмо тому же донору:
    это жалоба на спам, а не лишняя строка в базе.

    Попытка — письмо на следующий адрес после отказа доставки
    (`attempts.py`). У первой ключ прежний: письма, собранные до попыток,
    остаются своими, и повтор их сборки упирается в тот же ключ.
    """
    key = f"{stage.value}:{host}:{step}"
    return key if attempt <= 1 else f"{key}{_ATTEMPT_MARK}{attempt}"


def attempt_of(key: str) -> int:
    """Номер попытки из ключа письма. Ключ без номера — первая попытка.

    Добивка наследует номер своей цепочки: иначе добивка второй попытки
    получила бы ключ добивки первой и не вставилась бы в базу.
    """
    head, mark, number = key.rpartition(_ATTEMPT_MARK)
    if not mark or not head or not number.isdigit():
        return 1
    return int(number)


def followup_key(previous: str, step: int) -> str:
    """Ключ добивки — ключ предыдущего письма цепочки со своим шагом.

    У продаж в ключе ещё и контакт — `{этап}:{домен}:{адрес}:{шаг}`: два лида одной
    компании — два письма, — а адреса у почты нет, его знает ключ первого письма.
    Номер попытки остаётся на месте, как у `idempotency_key`.
    """
    head, mark, number = previous.rpartition(_ATTEMPT_MARK)
    attempt = f"{mark}{number}" if mark and head and number.isdigit() else ""
    stem = head if attempt else previous
    return f"{stem.rpartition(':')[0]}:{step}{attempt}"


@dataclass(frozen=True, slots=True)
class BuildRequest:
    """Что собираем."""

    campaign_name: str
    stage: Stage = Stage.DONORS
    #: Страна прогона — от неё язык письма, а не от языка донора (ТЗ).
    country: str = "us"
    #: Ключи прогона: ниша, по которой донор нашёлся.
    niche: tuple[str, ...] = ()
    limit: int = 50
    run_id: int | None = None
    #: Через сколько дней уходят добивки. Пусто — умолчание настроек.
    #: Задаётся при создании рассылки: сроки подбирают по отклику,
    #: и менять их у идущих цепочек задним числом нельзя.
    followup_days: tuple[int, ...] = ()
    #: Текст письма, утверждённый на экране. Пусто — шаблон из кода.
    #: Ложится в рассылку при её создании; у найденной не меняется.
    letter_template: str | None = None
    #: Прогоны, из принятых доноров которых собирается рассылка. Пусто —
    #: все принятые (командная строка, тесты); экран шлёт прогоны всегда.
    run_ids: tuple[int, ...] = ()
    #: Кому рассылка Этапа 2: `links` — рекламодателям по найденной ссылке,
    #: `niche` — бизнесам ниши из выдачи (свой оффер и свои добивки).
    audience: str = LINKS


@dataclass
class BuildReport:
    """Что получилось. Числа здесь — отчёт человеку, а не служебные счётчики."""

    campaign_id: int
    prepared: int = 0
    tokens_spent: int = 0
    #: Писем, не попавших в коридор отличия. Не отказ, но повод посмотреть.
    off_corridor: int = 0
    #: Писем, которые подбор положил в коридор, оставив часть переписанных зон текстом
    #: шаблона (`_accepted`), и сколько таких зон во всех них. Не отказ модели — его ноты
    #: в `notes`; вызов модели на письмо тот же.
    selected_letters: int = 0
    dropped_zones: int = 0
    funnel: dict[str, int] = field(default_factory=dict)
    #: Почему зоны остались шаблонными — отказы модели: причина → сколько раз.
    notes: dict[str, int] = field(default_factory=dict)
    #: Незаполненные настройки, из-за которых отправить нельзя ни одно
    #: из подготовленных писем. Пусто — очередь готова к отправке.
    blocked_by: list[str] = field(default_factory=list)
    #: Доноры, чей сохранённый адрес не прошёл нынешний фильтр качества:
    #: причина → сколько. Письма им не готовятся.
    bad_addresses: dict[str, int] = field(default_factory=dict)
    #: Сборка остановлена потолком расхода на модель: причина словами.
    #: Подготовленные до остановки письма в очереди, остальные — следующей сборкой.
    stopped: str | None = None
    #: Проверка адресов перед письмом (`address_gate.py`): исход словами → сколько адресов.
    #: Пусто — проверка этапа выключена или проверять было некого.
    address_check: dict[str, int] = field(default_factory=dict)
    #: Почему части адресов письмо не собрано: проверка адреса не состоялась — словами.
    unchecked: str | None = None


def _about(
    candidate: Candidate, request: BuildRequest, found_by: dict[str, list[str]]
) -> Personalization:
    """Что модель знает об адресате: ниша — ключи, по которым нашёлся он сам."""
    return personalization(
        candidate.host,
        country=request.country,
        niche=tuple(found_by.get(candidate.host, ())) or request.niche,
        about=candidate.about,
    )


class QueueBuilder:
    """Собирает очередь писем из базы доноров."""

    def __init__(
        self,
        session: AsyncSession,
        rewriter: RewriteClient,
        *,
        template: Template | None = None,
        verifier: EmailVerifier | None = None,
    ) -> None:
        self._session = session
        self._rewriter = rewriter
        #: Пусто — умолчание этапа рассылки (`template.for_stage`).
        self._template = template
        #: Проверяльщик адресов перед письмом; пусто — Hunter по настройкам (`address_gate`).
        self._verifier = verifier
        self._repo = LetterRepository(session)

    async def build(self, request: BuildRequest) -> BuildReport:
        """Подготовить письма и поставить их в очередь."""
        # Прогоны проверяются до того, как заведена рассылка: отказ по ним
        # не должен оставлять пустую рассылку с их именем.
        scope = await run_scope(self._repo, request.run_ids, stage=request.stage)
        if scope.country is not None and scope.country != request.country.lower():
            request = replace(request, country=scope.country)
        campaign = await self._repo.campaign(
            name=request.campaign_name,
            stage=request.stage,
            audience=request.audience,
            run_id=request.run_id,
            followup_days=request.followup_days,
            letter_template=request.letter_template,
        )
        letter_template = self._letter_template(campaign)
        # Метрики Ahrefs в письме запрещены правилами Ahrefs — и в теме тоже.
        # Неизменяемые зоны одинаковы во всех письмах, поэтому шаблон проверяется
        # один раз — до того, как на него потратят двести вызовов модели.
        guards.assert_letter_clean(letter_template.subject, letter_template.body)

        # Чекпоинт: рассылка заведена. Дальше каждое письмо фиксируется
        # отдельно — упавшая сборка не теряет подготовленного и потраченных
        # на него токенов, а повтор продолжает с того же места: написанным
        # письмо уже считается (`_not_written`).
        await self._session.commit()
        if request.stage is Stage.ADVERTISERS:
            # «Не пишем» и поставщик, ещё не дошедшие до рекламодателя, — до отбора: ссылку
            # пересобирает из оставшихся, письма под снятую снимает (ревью 12.10.2026).
            await apply_rejections(self._session)
            await apply_suppliers(self._session)
            await self._session.commit()
        report = BuildReport(campaign_id=campaign.id)
        report.funnel = await self._repo.funnel_report(
            request.stage, run_ids=request.run_ids, audience=request.audience
        )
        report.blocked_by = compose.missing_settings()
        if report.blocked_by:
            logger.warning(
                "письма: очередь собирается, но отправить будет нельзя — не заполнено %s",
                ", ".join(report.blocked_by),
            )

        # Адресаты — пачками, и только те, чей адрес прошёл проверку перед письмом: потолок
        # модели — до пачки, проверка адресов — до вызова модели (`address_gate.Picker`).
        picker = Picker(
            self._session,
            self._repo,
            request,
            report,
            size=max(1, outreach_cfg.BUILD_CONCURRENCY),
            bad=self._bad_address,
            go=lambda: self._within_cap(request, report),
            verifier=self._verifier,
        )
        async with picker:
            while pack := await picker.next_pack():
                await self._prepare(
                    pack,
                    letter_template,
                    campaign_id=campaign.id,
                    request=request,
                    report=report,
                    found_by=scope.found_by,
                )

        logger.info(
            "письма: подготовлено %s из %s, токенов %s, вне коридора %s, "
            "подбором зон %s (оставлено шаблоном зон %s)",
            report.prepared,
            picker.seen,
            report.tokens_spent,
            report.off_corridor,
            report.selected_letters,
            report.dropped_zones,
        )
        return report

    def _letter_template(self, campaign: CampaignModel) -> Template:
        """Текст рассылки, а не умолчание: его утвердили при её создании.

        Разбирается требованиями этапа рассылки — и сохранённый, и умолчание:
        оффер рекламодателю без найденной ссылки не соберётся ни из базы,
        ни из файла.
        """
        if campaign.letter_template:
            return of_campaign(campaign.stage, campaign.letter_template, campaign.audience)
        return self._template or for_stage(campaign.stage, campaign.audience)

    async def _within_cap(self, request: BuildRequest, report: BuildReport) -> bool:
        """Потолок расхода на модель (`cap_reached`) достигнут — сборка останавливается с
        причиной в отчёте; подготовленное остаётся в очереди."""
        report.stopped = await cap_reached(self._session, run_id=request.run_id, what="сборка")
        return report.stopped is None

    @staticmethod
    def _bad_address(candidate: Candidate, report: BuildReport) -> bool:
        """Адрес перепроверяется фильтром качества при каждой сборке.

        Фильтр живёт в лестнице контактов и срабатывает в момент находки,
        а база копится месяцами: правило, добавленное позже, иначе не
        действовало бы на уже сохранённые адреса. Прогон 23.09.2026 оставил
        в базе `you@yourbusiness.com` — фильтр тогда заглушки по домену
        не знал. Проверка до вызова модели: письмо, которое не уйдёт,
        не стоит токенов.
        """
        reason = rejection_reason(candidate.email)
        if reason is None:
            return False
        title = reason.split(":", 1)[0]
        report.bad_addresses[title] = report.bad_addresses.get(title, 0) + 1
        logger.warning("письма: %s пропущен — %s", candidate.host, reason)
        return True

    async def _prepare(
        self,
        pack: Sequence[Candidate],
        letter_template: Template,
        *,
        campaign_id: int,
        request: BuildRequest,
        report: BuildReport,
        found_by: dict[str, list[str]],
    ) -> None:
        """Пачка писем: вызовы модели разом, запись в очередь — по одному и по порядку.

        Письмо, чей вызов вернулся, ложится в очередь своей фиксацией и тогда, когда
        соседний вызов упал: его токены уже потрачены. Падение поднимается после записи
        остальных — повтор задачи продолжит с упавшего (`_not_written`).
        """
        drafts = [
            compose.render(
                letter_template,
                compose.values_for(host=c.host, domain_id=c.domain_id, link=c.link, niche=c.niche),
            )
            for c in pack
        ]
        # Счёт вызова модели пишет сам вызов — с прогоном и этапом сборки (`llm_spend.scope`).
        with llm_spend.scope(run_id=request.run_id, stage=request.stage):
            outcomes = await asyncio.gather(
                *(
                    self._rewriter.rewrite(rendered, _about(c, request, found_by))
                    for c, rendered in zip(pack, drafts, strict=True)
                ),
                return_exceptions=True,
            )
        failures: list[BaseException] = []
        for candidate, rendered, outcome in zip(pack, drafts, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.error("письма: переписывание для %s упало — %r", candidate.host, outcome)
                failures.append(outcome)
                continue
            await self._queue(
                candidate,
                rendered,
                outcome,
                campaign_id=campaign_id,
                request=request,
                report=report,
            )
            await self._session.commit()
        if failures:
            raise failures[0]

    async def _queue(
        self,
        candidate: Candidate,
        rendered: compose.Rendered,
        rewritten: RewriteResult,
        *,
        campaign_id: int,
        request: BuildRequest,
        report: BuildReport,
    ) -> None:
        """Одно письмо: подбор зон, проверки, запись в очередь."""
        for note in rewritten.notes:
            report.notes[note] = report.notes.get(note, 0) + 1

        finished = finish(rendered, rewritten, seed=candidate.domain_id)
        letter, uniqueness = finished.letter, finished.uniqueness
        if finished.dropped:
            report.selected_letters += 1
            report.dropped_zones += finished.dropped
        if corridor_verdict(uniqueness) is not None:
            report.off_corridor += 1

        thread = await self._repo.thread(
            domain_id=candidate.domain_id,
            campaign_id=campaign_id,
            contact_id=candidate.contact_id,
        )
        self._session.add(
            MessageModel(
                campaign_id=campaign_id,
                thread_id=thread.id,
                domain_id=candidate.domain_id,
                contact_id=candidate.contact_id,
                step=FIRST_STEP,
                status=MessageStatus.QUEUED,
                subject=letter.subject,
                body=letter.body,
                uniqueness_pct=uniqueness,
                idempotency_key=idempotency_key(
                    stage=request.stage,
                    host=candidate.host,
                    step=FIRST_STEP,
                    attempt=candidate.attempt,
                ),
            )
        )
        report.prepared += 1
        report.tokens_spent += rewritten.tokens_spent
