"""Разбор очереди через CLI на синтетических данных в тестовой транзакции."""

from __future__ import annotations

import argparse
import csv
import socket
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Never

import pytest
from backend.cli import letters_queue
from backend.features.core.domain import ContactSource, MessageStatus, Stage, SuppressionReason
from backend.features.core.models.advertiser import CandidateModel
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ThreadModel
from backend.features.letters.offer_standing import OfferRefused
from backend.features.letters.review_batch import Batch, Target, _Offer
from sqlalchemy import event, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import FILLED
from tests.test_advertiser_withdraw import _bought
from tests.test_due_review import _snapshot
from tests.test_followups import _chain_start
from tests.test_letters_advertisers import NOW, donor_of_the_link, queued_offer, sent_offer
from tests.test_restart_plan import _letters

START = datetime(2026, 12, 29, tzinfo=UTC)
HEADER = ["номер", "домен", "этап", "причина", "дней ждёт", "шаг"]


def _args(path: Path, stage: str = "donors", start: str = "2026-12-29") -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    letters_queue.add_parser(parser.add_subparsers(dest="command"))
    return parser.parse_args(
        ["letters-review", "--stage", stage, "--start", start, "--file", str(path)]
    )


def _read(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as source:
        header, *rows = csv.reader(source)
    assert header == HEADER
    assert all(len(row) == 6 for row in rows)
    return rows


async def _run(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, args: argparse.Namespace
) -> int:
    await session.flush()
    connection = (await session.connection()).sync_connection
    statements: list[str] = []
    network: list[str] = []

    def deny(*args: object, **kwargs: object) -> Never:
        network.append("network")
        pytest.fail("Разбор попытался обратиться к сети")

    def watch(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement.lstrip().split()[0].upper())

    with monkeypatch.context() as patch:
        patch.setattr(letters_queue, "_sessions", lambda: nullcontext(lambda: nullcontext(session)))
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(socket.socket, "connect_ex", deny)
        patch.setattr(socket, "getaddrinfo", deny)
        patch.setattr(socket, "gethostbyname", deny)
        event.listen(connection, "before_cursor_execute", watch)
        try:
            started = perf_counter()
            code = await letters_queue.COMMANDS[args.command](args)
            elapsed = perf_counter() - started
        finally:
            event.remove(connection, "before_cursor_execute", watch)
    assert elapsed < 60
    assert not network
    assert 0 < len(statements) < 250
    assert set(statements) == {"SELECT"}
    assert not session.new
    assert not session.dirty
    assert not session.deleted
    return code


@pytest.mark.parametrize(("stage", "start"), [("sales", "2026-12-29"), ("donors", "2026-02-30")])
def test_invalid_arguments(tmp_path: Path, stage: str, start: str) -> None:
    with pytest.raises(SystemExit) as exc:
        _args(tmp_path / "bad.csv", stage, start)
    assert exc.value.code == 2
    assert not list(tmp_path.iterdir())


async def test_empty_and_file_errors(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "empty.csv"
    args = _args(path, start="2027-01-02")
    assert await _run(session, monkeypatch, args) == 0
    assert _read(path) == []
    output = capsys.readouterr().out
    assert "всего писем 0" in output
    assert "Ограничение прогноза" in output
    path.write_bytes(b"existing report")
    assert await _run(session, monkeypatch, args) != 0
    assert path.read_bytes() == b"existing report"
    assert "уже существует" in capsys.readouterr().out
    assert await _run(session, monkeypatch, _args(tmp_path / "absent" / "file.csv")) != 0
    assert "Не удалось записать" in capsys.readouterr().out


async def test_report_and_escaping(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    filled_legal: None,
) -> None:
    letters = await _letters(session, 5, 1)
    hosts = ["=1+1", " +2", "\t-3", "\ufeff=4", "editor@example.test"]
    for letter, host in zip(letters, hosts, strict=True):
        domain = await session.get(DomainModel, letter.domain_id)
        assert domain is not None
        domain.host = host
        letter.created_at = START - timedelta(days=4)
        letter.subject = "Hidden subject"
        letter.body = "Hidden body"
        letter.contact_id = None
    due, _ = await _chain_start(session, host="reminder.example.test", followup_days=[1])
    due.next_action_at = START - timedelta(days=3)
    due.sender_id = None
    await queued_offer(session)
    await session.flush()
    before = await _snapshot(session)
    path = tmp_path / "report.csv"
    assert await _run(session, monkeypatch, _args(path)) == 0
    assert await _snapshot(session) == before
    rows = _read(path)
    assert [row[0] for row in rows] == [str(letter.id) for letter in letters] + [str(due.id)]
    assert [row[1] for row in rows[:-1]] == ["'=1+1", "'+2", "'-3", "'=4", ""]
    assert all(row[2] == "donors" for row in rows)
    assert all(row[3:5] == ["нет адреса получателя", "4"] for row in rows[:-1])
    assert rows[-1][1:] == [
        "reminder.example.test",
        "donors",
        "нет ящика переписки",
        "3",
        "Проверить исходный ящик переписки",
    ]
    out = capsys.readouterr().out
    assert "нет адреса получателя — 5. Проверить контакт и пересобрать письмо" in out
    assert "нет ящика переписки — 1. Проверить исходный ящик переписки" in out
    assert "Прогноз первого дня" in out
    combined = out + path.read_text(encoding="utf-8")
    assert "@" not in combined
    assert "Hidden" not in combined


async def test_advertiser_warning(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filled_legal: None
) -> None:
    await sent_offer(session, followup_days=[1, 2])
    donor = await donor_of_the_link(session)
    donor.last_price_at = NOW - timedelta(days=151)
    path = tmp_path / "ads.csv"
    assert await _run(session, monkeypatch, _args(path, "advertisers")) == 0
    [row] = _read(path)
    assert row[2] == "advertisers"
    assert "цена устарела или снята" in row[5]
    assert "@" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("reminder", [False, True])
async def test_excluded_offer_donor(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    filled_legal: None,
    reminder: bool,
) -> None:
    if reminder:
        await sent_offer(session, followup_days=[1, 2])
    else:
        await queued_offer(session)
    donor = await donor_of_the_link(session)
    donor.dr = 100
    path = tmp_path / "excluded.csv"
    assert await _run(session, monkeypatch, _args(path, "advertisers")) == 0
    [row] = _read(path)
    assert row[2:4] == ["advertisers", "кому не пишем"]
    assert row[5] == (
        "Исключить адресата из рассылки" if reminder else "Исключить письмо из рассылки"
    )


@pytest.mark.parametrize(
    ("reminder", "alternative", "reason"),
    [
        (False, False, "ссылка снята"),
        (False, True, "ссылка снята"),
        (True, False, "рекламодатель снят"),
        (True, True, "нет ящика переписки"),
    ],
)
async def test_rejected_link_and_alternative(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    filled_legal: None,
    reminder: bool,
    alternative: bool,
    reason: str,
) -> None:
    """Другая ссылка сохраняет рекламодателя. Первое письмо со снятой ссылкой всё равно устарело."""
    if reminder:
        await sent_offer(session, followup_days=[1, 2])
    else:
        await queued_offer(session)
    advertiser = await session.scalar(select(AdvertiserModel))
    assert advertiser is not None
    assert advertiser.best_page_url
    domain = await session.get(DomainModel, advertiser.domain_id)
    assert domain is not None
    letter = await session.scalar(
        select(MessageModel).where(MessageModel.domain_id == domain.id, MessageModel.step == 0)
    )
    assert letter is not None
    assert advertiser.best_page_url in (letter.body or "")
    if reminder:
        # Отсутствие ящика выявляется после проверки решения по рекламодателю.
        letter.sender_id = None
    rejected = await _bought(session)
    rejected.target_root = domain.host
    rejected.best_page_url = advertiser.best_page_url
    rejected.confirmed = False
    if alternative:
        session.add(
            CandidateModel(
                crawl_run_id=rejected.crawl_run_id,
                donor_host="other-publisher.example.test",
                target_root=domain.host,
                best_page_url="https://other-publisher.example.test/article",
                verdict=rejected.verdict,
                confirmed=True,
            )
        )
    await session.flush()
    before = await _snapshot(session)
    path = tmp_path / "links.csv"
    assert await _run(session, monkeypatch, _args(path, "advertisers")) == 0
    assert await _snapshot(session) == before
    [row] = _read(path)
    assert row[:4] == [str(letter.id), domain.host, "advertisers", reason]
    assert row[5].strip()


async def test_email_stage_expiry_and_priority(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filled_legal: None
) -> None:
    letters = await _letters(session, 3, 1)
    for letter, stage, expiry in zip(
        letters, [None, Stage.ADVERTISERS, Stage.DONORS], [None, None, START], strict=True
    ):
        contact = await session.get(ContactModel, letter.contact_id)
        assert contact is not None
        session.add(
            SuppressionModel(
                email=contact.email.upper(),
                stage=stage,
                reason=SuppressionReason.MANUAL,
                expires_at=expiry,
            )
        )
    path = tmp_path / "holds.csv"
    assert await _run(session, monkeypatch, _args(path)) == 0
    assert [row[3] for row in _read(path)] == ["стоп-лист", "готово", "готово"]


async def _bulk(session: AsyncSession) -> dict[int, str]:
    campaign = CampaignModel(
        stage=Stage.DONORS, name="Synthetic", status="running", followup_days=[1]
    )
    session.add(campaign)
    await session.flush()
    domains = await session.execute(
        insert(DomainModel).returning(DomainModel.id, DomainModel.host),
        [{"host": f"review-{i}.example.test"} for i in range(10_000)],
    )
    hosts = dict(domains.tuples().all())
    await session.execute(
        insert(DonorModel), [{"domain_id": domain, "review": "accepted"} for domain in hosts]
    )
    source = next(iter(ContactSource))
    contacts = await session.execute(
        insert(ContactModel).returning(ContactModel.domain_id, ContactModel.id),
        [
            {"domain_id": domain, "email": f"editor@{host}", "source": source}
            for domain, host in hosts.items()
        ],
    )
    addresses = dict(contacts.tuples().all())
    threads = await session.execute(
        insert(ThreadModel).returning(ThreadModel.domain_id, ThreadModel.id),
        [
            {"domain_id": domain, "campaign_id": campaign.id, "contact_id": contact}
            for domain, contact in addresses.items()
        ],
    )
    body = f"SyntheticBody {FILLED['OUTREACH_POSTAL_ADDRESS']} {FILLED['OUTREACH_UNSUBSCRIBE_URL']}"
    values: list[dict[str, object]] = []
    for i, (domain, thread) in enumerate(threads.tuples()):
        row: dict[str, object] = {
            "campaign_id": campaign.id,
            "domain_id": domain,
            "thread_id": thread,
            "contact_id": addresses[domain],
            "subject": "SyntheticSubject",
            "body": body,
            "step": 0,
            "uniqueness_pct": 85.0,
            "created_at": START - timedelta(days=7),
            "idempotency_key": f"review:{domain}:0",
            "status": MessageStatus.QUEUED,
        }
        if i >= 8000:
            row.update(
                status=MessageStatus.SENT,
                sent_at=START - timedelta(days=5),
                next_action_at=START - timedelta(days=4),
            )
        values.append(row)
    await session.execute(insert(MessageModel), values)
    found = await session.execute(select(MessageModel.id, MessageModel.domain_id))
    return {number: hosts[domain] for number, domain in found.tuples()}


async def test_ten_thousand(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    filled_legal: None,
) -> None:
    expected = await _bulk(session)
    assert len(expected) == 10_000
    path = tmp_path / "ten-thousand.csv"
    assert await _run(session, monkeypatch, _args(path)) == 0
    rows = _read(path)
    assert len(rows) == 10_000
    assert {int(row[0]): row[1] for row in rows} == expected
    first_ids = [int(row[0]) for row in rows[:8000]]
    due_ids = [int(row[0]) for row in rows[8000:]]
    assert first_ids == sorted(first_ids)
    assert due_ids == sorted(due_ids)
    assert all(row[2] == "donors" for row in rows)
    assert all(row[3:5] == ["нет доступного ящика", "7"] for row in rows[:8000])
    assert all(row[3:5] == ["нет ящика переписки", "4"] for row in rows[8000:])
    assert all(row[5].strip() for row in rows)
    out = capsys.readouterr().out
    assert "Первых 8000, добивок 2000" in out
    assert "нет доступного ящика — 8000" in out
    assert "нет ящика переписки — 2000" in out
    combined = out + path.read_text(encoding="utf-8")
    assert "@" not in combined
    assert "SyntheticBody" not in combined
    assert "SyntheticSubject" not in combined


def test_offer_priorities_and_examples() -> None:
    host = "business.example.test"
    donor = "publisher.example.test"
    page = f"https://{donor}/story"
    letter = MessageModel(domain_id=7, body=page)
    target = Target(letter, Stage.ADVERTISERS, "links", host, None)
    batch = Batch()
    offer = _Offer(donor, page, 1, None, True, True, False)
    batch.offers[7] = offer
    batch.fresh.add(donor)
    assert batch.refusal(target, first=True) is None
    batch.suppliers.add(donor)
    assert batch.refusal(target, first=True) is OfferRefused.SUPPLIER
    batch.excluded.add(donor)
    assert batch.refusal(target, first=True) is OfferRefused.NOT_WRITING
    batch.removed.add(host)
    assert batch.refusal(target, first=False) is OfferRefused.REMOVED
    niche = Target(letter, Stage.ADVERTISERS, "niche", host, None)
    batch.runs[1] = [donor]
    letter.body = f"Example {donor}"
    assert batch.refusal(niche, first=True) is OfferRefused.EXAMPLE
    batch.excluded.clear()
    assert batch.refusal(niche, first=True) is OfferRefused.STALE_PRICE
    batch.examples.add(donor)
    assert batch.refusal(niche, first=True) is None
    assert batch.refusal(niche, first=False) is None
    batch.offers[7] = _Offer(donor, page, 1, None, True, True, True)
    assert batch.refusal(niche, first=False) is OfferRefused.NOT_WRITING
