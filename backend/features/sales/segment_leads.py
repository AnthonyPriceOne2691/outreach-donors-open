"""Лиды из кандидатов сбора: принятым с живым адресом на домене — лид гипотезы, затем
та же очистка, что у загрузки базы (`cleaning.clean_leads`).

**Адрес — лучший живой адрес домена** по общему порядку (`contacts/preference.preferred_first`:
с которого отвечали, вписанный человеком, по оценке проверки, старший); мёртвый (отказ
доставки) не берётся вовсе. Ссылка лида на общую строку адреса — та же, что у лида из
файла (`contact_id`, `SET NULL`), а сам адрес лид хранит у себя (решение 01.10).

**Лид — источник `collected`**, страна — рынок выдачи прогона, пояс — по стране, язык — язык писем
прогона, а если сайт уверенно на другом языке и без версии на языке писем (переключатель в меню или
страница выдачи на нём) — язык сайта (`segment_judge.site_language`: тем же решением и по тому же
тексту, что вердикт судьи «язык сайта — …, письма — …»; такой сайт стал принятым только словом
человека). Язык сайта буквами не назван — язык его письменности из таблицы (`Mismatch.then`:
латиница — английский; его же называют слова вердикта «…; примете — английский»), письменность без
строки — язык прогона. На языке без цепочки лид ждёт с причиной в отчёте очереди, а не уходит
письмом не на том языке. Имени, должности и компании сбор не знает: первое письмо само выясняет,
кому писать.

**Дубли, стоп-листы, отписки, чужое направление и мёртвые адреса** отсекает очистка — та же,
что у загрузки, без копии: адрес уже у лида продаж — «дубль», домен в работе у доноров или
рекламодателей — «домен в работе у другого направления». Журнал — запись загрузки базы:
по нему ищут, откуда взялся лид.

**Сайт, у домена которого уже есть живой лид продаж любой гипотезы, лида не даёт**
(решение владельца 14.10: одной компании пишет одна гипотеза), даже если готовый адрес домена
лежит в `contacts`: у компании лид уже есть, а заведённый оплатил бы проверку адреса — и
своей гипотезе, где очистка его пропустила бы. Условие то же, что у очереди поиска адреса
(`company_hold.held`); итог такого сайта в отчёте — «компания уже в работе гипотезы …».

**Два прогона разных гипотез с одним доменом — один лид, и никто никого не ждёт**
(`_locked_domains`): «компания уже в работе» видит только закоммиченных лидов, а заведение с
очисткой — одна долгая транзакция (очистка ходит в DNS и к проверке адреса). Поэтому домен, которому
прогон даёт лида, — под замком до конца этой транзакции, и замок берётся без ожидания
(`pg_try_advisory_xact_lock`): ждать пришлось бы чужих запросов к сети. Домен, чей замок держит
другой прогон, проход откладывает: сайт остаётся в «ждут», домен — в отчёте прогона (`PUT_OFF`),
строка ожидания — «занято другим прогоном» (`segment_waits`), и сайт возьмёт следующий проход — сам,
повтором по сроку через `SALES_SEGMENT_AGAIN_MIN` (`segment_again.next_at`), или «Повторить сейчас».
К тому времени у компании лид первого («компания уже в работе») — или, если его отсеяла очистка или
транзакция первого откатилась, второй заводит своего. Прогоны идут одновременно, когда долгие задачи
продаж слушают два воркера и больше.

**«Принять» после отмены — тот же лид, а не второй** (`_undone`). Отмена
решения снимает лида сайта, пока письмо ему не ушло: «отклонён» с причиной «решение отменено»
(`segment_undo`). Нового лида с тем же адресом очистка отсекла бы дублем снятого («адрес уже у
лида №…»), и сайт ушёл бы из сбора насовсем. Поэтому принятому сайту возвращается снятый отменой
лид его гипотезы на том же домене — тем же видом, что новый (`_lead`): лучший живой адрес сейчас,
«новый» без прежнего вердикта, и очистка проверит его целиком. Его снятое письмо сборка пишет
заново на том же месте (`off_queue.again`): второго письма тому же человеку нет.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, Exists, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from backend.features.access.repository import AccessRepository
from backend.features.contacts.preference import DEAD, preferred_first
from backend.features.core.domain import AuditAction, Stage
from backend.features.core.models.donor import ContactModel
from backend.features.sales import clean_jobs, cleaning, company_hold, geo
from backend.features.sales.models import (
    LeadSource,
    LeadStatus,
    RejectionReason,
    SalesLeadModel,
)
from backend.features.sales.segment_judge import SiteText, site_language
from backend.features.sales.segment_models import (
    Lane,
    SalesSegmentCandidateModel,
    SalesSegmentRunModel,
)
from backend.features.sales.verifier import EmailVerifier

logger = logging.getLogger(__name__)

Candidate = SalesSegmentCandidateModel
#: Замок домена на заведение лида: ключ из двух целых — этот тег и номер домена (пространство ключей
#: из двух целых с одноключевыми замками сервиса не пересекается).
DOMAIN_LOCK = 0x534C4544
#: Домены, отложенные проходом (`_locked_domains`): их замок держало заведение другого прогона.
#: Запись в отчёте прогона — номера доменов и момент; её сайты берёт следующий проход (`_due`).
PUT_OFF = "put_off"


def _alive() -> ColumnElement[bool]:
    return ContactModel.verification_status.is_distinct_from(DEAD)


def living_address(domain_id: ColumnElement[int] | InstrumentedAttribute[int]) -> Exists:
    """У домена есть живой адрес — строка `contacts` без отметки отказа доставки."""
    return select(ContactModel.id).where(ContactModel.domain_id == domain_id, _alive()).exists()


def lead_ready(run_id: int) -> ColumnElement[bool]:
    """Принятые кандидаты прогона без лида, чей домен даёт лида из живого адреса, — без чужого
    живого лида на домене (`company_hold.held`). Одно условие у этапа лидов и у числа «ждут» в
    отчёте прогона (`segment_report`)."""
    return and_(
        Candidate.run_id == run_id,
        Candidate.lane == Lane.ACCEPT,
        Candidate.lead_id.is_(None),
        living_address(Candidate.domain_id),
        ~company_hold.held(Candidate.domain_id),
    )


def put_off(report: Mapping[str, Any]) -> list[int]:
    """Домены, отложенные прошлым проходом прогона (`PUT_OFF`); записи нет или она не та — пусто."""
    record = report.get(PUT_OFF)
    domains = record.get("domains") if isinstance(record, Mapping) else None
    return [one for one in domains if isinstance(one, int)] if isinstance(domains, list) else []


def put_off_at(report: Mapping[str, Any]) -> datetime | None:
    """Когда проход отложил домены (`PUT_OFF`); записи нет или момент не разобран — пусто."""
    record = report.get(PUT_OFF)
    raw = record.get("at") if isinstance(record, Mapping) else None
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        logger.warning("сбор продаж: момент отложенных доменов не разобран", extra={"at": raw})
        return None


def _remember(run: SalesSegmentRunModel, busy: Sequence[int]) -> None:
    """Домены, отложенные этим проходом, — в отчёт прогона и строкой журнала; не отложил ни одного —
    записи нет: прежние отложенные проход брал сам (`_due`)."""
    rest = {key: value for key, value in run.report.items() if key != PUT_OFF}
    if not busy:
        run.report = rest
        return
    run.report = {**rest, PUT_OFF: {"domains": list(busy), "at": datetime.now(UTC).isoformat()}}
    logger.info(
        "сбор продаж: занято другим прогоном — сайты отложены до следующего прохода",
        extra={"run": run.id, "busy": len(busy)},
    )


async def put_off_waiting(session: AsyncSession, run: SalesSegmentRunModel) -> int:
    """Сколько сайтов отложенных доменов прогона ещё ждут лида (`lead_ready`): компания, которую
    другой прогон занял живым лидом, своего сайта не ждёт — её итог «компания уже в работе»."""
    domains = put_off(run.report)
    if not domains:
        return 0
    found = await session.scalar(
        select(func.count(Candidate.id)).where(lead_ready(run.id), Candidate.domain_id.in_(domains))
    )
    return int(found or 0)


def _due(run_id: int, since: datetime | None, earlier: Sequence[int]) -> ColumnElement[bool]:
    """Кому прогон даёт лида сейчас (`lead_ready`); `since` — только тем, кому поиск записал исход с
    этого момента, и сайтам доменов, отложенных прошлым проходом (`earlier`, `PUT_OFF`)."""
    due = lead_ready(run_id)
    if since is None:
        return due
    fresh = Candidate.contact_attempted_at >= since
    return and_(due, or_(fresh, Candidate.domain_id.in_(earlier)) if earlier else fresh)


async def _locked_domains(
    session: AsyncSession, due: ColumnElement[bool]
) -> tuple[list[int], list[int]]:
    """Домены кандидатов, которым прогон даст лида (`due`), — под замком до конца транзакции
    заведения (шапка модуля), и отложенные. Замок — без ожидания (`pg_try_advisory_xact_lock`):
    домен, чей замок держит заведение другого прогона, проход откладывает, а не ждёт его запросов к
    сети. Свой замок той же транзакции берётся снова сразу."""
    found = await session.scalars(select(Candidate.domain_id).where(due).distinct())
    locked: list[int] = []
    busy: list[int] = []
    for domain_id in sorted(found.all()):
        taken = await session.scalar(select(func.pg_try_advisory_xact_lock(DOMAIN_LOCK, domain_id)))
        (locked if taken else busy).append(domain_id)
    return locked, busy


async def _ready(
    session: AsyncSession, due: ColumnElement[bool], domains: list[int]
) -> list[tuple[Candidate, int, str]]:
    """Принятые кандидаты прогона без лида — и лучший живой адрес их домена; домен с живым
    лидом продаж лида не даёт (`company_hold.held`). `due` — кому проход даёт лида (`_due`): повтор
    по сроку заводит лиды лишь из найденного им самим и сайтам доменов, отложенных прошлым
    проходом. `domains` — домены под замком (`_locked_domains`): условие читается заново после
    замков, и домен с лидом, которого закоммитил другой прогон, уже занят. Замков нет — некому.

    **Строки взятых — под замком до конца транзакции заведения** (`FOR UPDATE OF` кандидатов):
    человек может отменить решение «принят» посреди прохода (`segment_undo`). Без замка проход,
    прочитавший сайт принятым, заводил лида уже после отмены — сайт «на проверке», а лид есть.
    С замком отмена ждёт конца заведения, видит лида и снимает его, а заведение, пришедшее
    посреди отмены, ждёт её и перечитывает строку: сайт уже не принят — лида нет."""
    if not domains:
        return []
    best = (
        select(ContactModel.domain_id, ContactModel.id, ContactModel.email)
        .distinct(ContactModel.domain_id)
        .where(_alive())
        .order_by(ContactModel.domain_id, *preferred_first())
        .subquery()
    )
    query = (
        select(Candidate, best.c.id, best.c.email)
        .join(best, best.c.domain_id == Candidate.domain_id)
        .where(due, Candidate.domain_id.in_(domains))
        .order_by(Candidate.id)
        .with_for_update(of=Candidate)
    )
    return list((await session.execute(query)).tuples().all())


def lead_language(run: SalesSegmentRunModel, candidate: Candidate) -> str:
    """Язык писем лиду: сайт уверенно на другом языке — язык, названный буквами, а не назван — язык
    письменности сайта из таблицы (`Mismatch.then`: латиница — английский; тот же, что в словах
    вердикта «примете — …»); иначе (сайт на языке писем или у него есть версия на нём, не уверены,
    письменности нет в таблице) — язык прогона."""
    found = site_language(SiteText.parse(candidate.site_text or ""), run.language)
    if found is None:
        return run.language
    return found.code or found.then or run.language


def _fields(
    run: SalesSegmentRunModel, candidate: Candidate, contact_id: int, email: str
) -> dict[str, Any]:
    """Лид принятого сайта — новый или вернувшийся после отмены (`_lead`): одно правило."""
    return {
        "hypothesis_id": run.hypothesis_id,
        "domain_id": candidate.domain_id,
        "contact_id": contact_id,
        "email": email.strip().lower(),
        "country": run.country,
        "timezone": geo.timezone_for(run.country),
        "language": lead_language(run, candidate),
        "source": LeadSource.COLLECTED,
        "status": LeadStatus.NEW,
    }


#: Что снятому отменой лиду не возвращается: причина, слова очистки, вердикт и срок перепроверки.
_FORGOTTEN = dict.fromkeys(
    (
        "rejection_reason",
        "cleaning_note",
        "verification_status",
        "verification_score",
        "verified_at",
        "verify_since",
        "verify_again_at",
    )
)
#: Доменов в одном `IN`: параметров у Postgres не больше 32 767 на запрос.
CHUNK = 1000


async def _undone(
    session: AsyncSession, hypothesis_id: int, ready: list[tuple[Candidate, int, str]]
) -> dict[int, SalesLeadModel]:
    """Лиды сбора гипотезы на доменах взятых сайтов (`ready`), снятые отменой «Принять»
    (`segment_undo`), — по домену, под замком строк: ранний первым. У сайта такой лид один —
    второй завёлся бы, только если бы «Принять» снова не вернуло первого; ранний и есть оригинал
    своего адреса для правила дублей."""
    found: dict[int, SalesLeadModel] = {}
    ordered = sorted({candidate.domain_id for candidate, _, _ in ready})
    for start in range(0, len(ordered), CHUNK):
        rows = await session.scalars(
            select(SalesLeadModel)
            .where(
                SalesLeadModel.hypothesis_id == hypothesis_id,
                SalesLeadModel.domain_id.in_(ordered[start : start + CHUNK]),
                SalesLeadModel.source == LeadSource.COLLECTED,
                SalesLeadModel.status == LeadStatus.REJECTED,
                SalesLeadModel.rejection_reason == RejectionReason.UNDONE.value,
            )
            .order_by(SalesLeadModel.id)
            .with_for_update()
        )
        for lead in rows.all():
            found.setdefault(lead.domain_id, lead)
    return found


def _lead(
    ready: tuple[Candidate, int, str], run: SalesSegmentRunModel, undone: dict[int, SalesLeadModel]
) -> SalesLeadModel:
    """Лид принятого сайта: снятый отменой лид его домена — снова «новый» тем же видом, что новый
    (`_fields`: лучший живой адрес сейчас, страна, пояс и язык прогона), без прежнего вердикта и
    срока перепроверки — очистка проверит его целиком, и новый `unknown` не сойдёт за второй
    (`unconfirmed.judged`); имя, должность и компания, вписанные человеком, остаются. Иначе — новый."""
    candidate, contact_id, email = ready
    fields = _fields(run, candidate, contact_id, email)
    lead = undone.get(candidate.domain_id)
    if lead is None:
        return SalesLeadModel(**fields)
    for name, value in (fields | _FORGOTTEN).items():
        setattr(lead, name, value)
    return lead


async def make_leads(
    session: AsyncSession,
    run: SalesSegmentRunModel,
    verifier: EmailVerifier,
    *,
    since: datetime | None = None,
) -> dict[str, Any]:
    """Завести лидов принятым с адресом и очистить их; снятый отменой лид сайта возвращается, а не
    заводится второй (`_undone`). Коммит — за вызывающим: лиды, ссылки кандидатов, журнал, итог
    очистки, строка расхода проверки и отложенные домены (`PUT_OFF`) — одна транзакция. `since` —
    только из найденного поиском с этого момента и сайты отложенных доменов (`_due`)."""
    due = _due(run.id, since, put_off(run.report))
    domains, busy = await _locked_domains(session, due)
    _remember(run, busy)
    ready = await _ready(session, due, domains)
    if not ready:
        return {"created": 0}
    undone = await _undone(session, run.hypothesis_id, ready)
    pairs = [(found[0], _lead(found, run, undone)) for found in ready]
    session.add_all([lead for _, lead in pairs])
    await session.flush()
    for candidate, lead in pairs:
        candidate.lead_id = lead.id
    await _journal(session, run, made=len(pairs), back=len(undone))
    found = await cleaning.clean_leads(session, [lead for _, lead in pairs], verifier)
    logger.info(
        "сбор продаж: лиды заведены",
        extra={"run": run.id, "leads": len(pairs), "back": len(undone)},
    )
    return {"created": len(pairs), "cleaning": clean_jobs.report_of(found)}


async def _journal(
    session: AsyncSession, run: SalesSegmentRunModel, *, made: int, back: int
) -> None:
    """Заведение — записью загрузки базы: по ней ищут, откуда взялся лид, которому ушло письмо.
    Вернувшиеся после отмены решения по сайту (`back`, из них же) — своим числом."""
    details: dict[str, Any] = {
        "источник": f"сбор по ключам, прогон №{run.id}",
        "загружено": made,
        "отклонено": 0,
        "запустил": run.created_by,
    }
    if back:
        details["вернулось после отмены решения по сайту"] = back
    await AccessRepository(session).record(
        AuditAction.SALES_LEADS_IMPORTED,
        target=f"sales_hypothesis:{run.hypothesis_id}",
        details=details,
        stage=Stage.SALES,
    )
