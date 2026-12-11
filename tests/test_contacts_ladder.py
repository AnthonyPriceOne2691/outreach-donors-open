"""Лестница контактов: маршрут, а не только результат.

Главная проверка здесь — счёт вызовов. Если переставить ступени местами,
адрес всё равно найдётся, и проверка результата ничего не заметит; заметно
станет только по счёту обращений к платной ступени, а это деньги.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from backend.features.contacts import mx
from backend.features.contacts.ladder import ContactLadder
from backend.features.contacts.provider import (
    Candidate,
    PaidUnavailable,
    ProviderBlockedError,
    ProviderDomainRefusedError,
    ProviderKeyRefusedError,
    ProviderQuotaError,
    ProviderRateLimitError,
    Quota,
)
from backend.features.core.domain import ContactSource, ContactStatus, PageKind

pytestmark = pytest.mark.asyncio

HOME = """
<html><body>
  <a href="/write-for-us/">Write for us</a>
  <a href="/contact/">Contact</a>
  <p>О сайте</p>
</body></html>
"""
MONEY_PAGE = '<html><body><a href="mailto:ads@site-sample.com">напишите</a></body></html>'
CONTACT_PAGE = '<html><body><a href="mailto:info@site-sample.com">напишите</a></body></html>'
FORM_PAGE = (
    '<html><body><form action="/send"><input name="email">'
    '<textarea name="message"></textarea></form></body></html>'
)
SEARCH_PAGE = (
    '<html><body><form role="search" action="/search"><input name="q"></form>'
    "<p>адреса нет</p></body></html>"
)
EMPTY_PAGE = "<html><body>адреса нет</body></html>"


@pytest.fixture(autouse=True)
def _mx_is_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    """По умолчанию домен принимает почту: ступень 0 проверяется отдельно."""

    async def route(_host: str, **_kwargs: object) -> mx.MailRoute:
        return mx.MailRoute.MX

    monkeypatch.setattr("backend.features.contacts.ladder.mail_route", route)


class Site:
    """Сайт-заглушка: отдаёт заданные страницы и считает запросы.

    Всё, чего нет в карте, отвечает 404 — как настоящий сайт на половину
    угадываемых слагов.
    """

    def __init__(self, pages: dict[str, str], *, rdap: object | None = None) -> None:
        self.pages = pages
        self.rdap = rdap
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)

        if "rdap.org" in url:
            if self.rdap is None:
                return httpx.Response(404, json={"errorCode": 404})
            return httpx.Response(200, json=self.rdap)

        path = request.url.path
        body = self.pages.get(path)
        if body is None:
            return httpx.Response(404, text="нет такой страницы")
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    @property
    def pages_requested(self) -> list[str]:
        return [u for u in self.requested if "rdap.org" not in u]


class FakeProvider:
    """Платный сервис. Считает обращения — по ним видно, за что платим."""

    name = "fake"

    def __init__(self, emails: list[str] | None = None, error: Exception | None = None) -> None:
        self.emails = emails or []
        self.error = error
        self.calls: list[str] = []

    async def quota(self) -> Quota:
        return Quota(used=0, available=100)

    async def find_emails(self, host: str) -> list[Candidate]:
        self.calls.append(host)
        if self.error is not None:
            raise self.error
        return [
            Candidate(email=e, source=ContactSource.PROVIDER, confidence=90) for e in self.emails
        ]


def _client(site: Site) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(site))


class TestRoute:
    async def test_paid_step_is_not_reached_when_pages_answer(self) -> None:
        """Ради этого выбран порядок: за домен, который нашёлся сам, не платим."""
        site = Site({"/": HOME, "/write-for-us/": MONEY_PAGE})
        provider = FakeProvider(["paid@site-sample.com"])

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.FOUND
        assert result.contact is not None
        assert result.contact.email == "ads@site-sample.com"
        assert provider.calls == []  # платная ступень домена не видела
        assert "rdap.org" not in " ".join(site.requested)  # и RDAP тоже
        assert ladder.counters.provider_entered == 0
        assert ladder.counters.pages_found == 1

    async def test_paid_step_sees_only_the_remainder(self) -> None:
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(["editor@site-sample.com"])

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.FOUND
        assert result.source is ContactSource.PROVIDER
        assert provider.calls == ["site-sample.com"]
        assert ladder.counters.provider_found == 1

    async def test_rdap_before_the_paid_step(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Ступень выключена по умолчанию, но порядок её места в лестнице
        проверяется: включённая, она идёт до платной."""
        monkeypatch.setattr("backend.features.contacts.ladder.cfg.RDAP_ENABLED", True)
        rdap_body = {
            "entities": [
                {
                    "roles": ["registrant"],
                    "vcardArray": ["vcard", [["email", {}, "text", "owner@site-sample.com"]]],
                }
            ]
        }
        site = Site({"/": EMPTY_PAGE}, rdap=rdap_body)
        provider = FakeProvider(["paid@site-sample.com"])

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            result = await ladder.find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "owner@site-sample.com"
        assert provider.calls == []

    async def test_no_mail_stops_everything(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Домен не принимает почту — ни страниц, ни RDAP, ни денег."""

        async def no_mail(_host: str, **_kwargs: object) -> mx.MailRoute:
            return mx.MailRoute.NONE

        monkeypatch.setattr("backend.features.contacts.ladder.mail_route", no_mail)
        site = Site({"/": HOME, "/contact/": CONTACT_PAGE})
        provider = FakeProvider(["paid@site-sample.com"])

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert site.requested == []
        assert provider.calls == []
        assert ladder.counters.mx_stopped == 1

    async def test_null_mx_walks_the_site_for_an_outside_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Нулевой MX ставят те, кто почту на домене не держит, — блогер
        с Gmail на странице контактов. Ранний стоп, как у домена без почты,
        потерял бы такого донора без единого запроса (ревью #133)."""

        async def null_mx(_host: str, **_kwargs: object) -> mx.MailRoute:
            return mx.MailRoute.NULL_MX

        monkeypatch.setattr("backend.features.contacts.ladder.mail_route", null_mx)
        contact = (
            '<html><body><a href="mailto:info@site-sample.com">почта</a>'
            '<a href="mailto:siteblogger@gmail.com">автор</a></body></html>'
        )
        site = Site({"/": HOME, "/contact/": contact})
        provider = FakeProvider(["paid@site-sample.com"])

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.FOUND
        assert result.contact is not None
        assert result.contact.email == "siteblogger@gmail.com"
        assert [email for email, _ in result.rejected] == ["info@site-sample.com"]
        assert "нулевой MX" in result.rejected[0][1]
        assert result.mail_route is mx.MailRoute.NULL_MX

    async def test_null_mx_does_not_pay_for_addresses_on_the_domain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Платный сервис ищет адреса на самом домене — с нулевым MX все
        они отбились бы, и платить за них незачем."""

        async def null_mx(_host: str, **_kwargs: object) -> mx.MailRoute:
            return mx.MailRoute.NULL_MX

        monkeypatch.setattr("backend.features.contacts.ladder.mail_route", null_mx)
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(["paid@site-sample.com"])

        async with _client(site) as http:
            result = await ContactLadder(http, provider=provider).find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert site.pages_requested, "сайт не обойдён"
        assert provider.calls == []

    async def test_dns_silence_is_not_a_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Отсутствие данных — не отказ: домен идёт дальше по лестнице."""

        async def unknown(_host: str, **_kwargs: object) -> mx.MailRoute:
            return mx.MailRoute.UNKNOWN

        monkeypatch.setattr("backend.features.contacts.ladder.mail_route", unknown)
        site = Site({"/": HOME, "/contact/": CONTACT_PAGE})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.status is ContactStatus.FOUND


class TestGuessesAndDirectAddresses:
    async def test_a_direct_address_promotes_the_same_guess(self) -> None:
        """Обфускация в подвале главной даёт догадку раньше, чем страница
        контактов — тот же адрес прямо. Без замены он оставался догадкой
        и проигрывал любому прямому адресу (ревью #137)."""
        home = (
            '<html><body><a href="/contact/">Contact</a><a href="mailto:owner@gmail.com">я</a>'
            "<footer>info [at] site-sample [dot] com</footer></body></html>"
        )
        site = Site({"/": home, "/contact/": CONTACT_PAGE})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "info@site-sample.com"
        assert not result.contact.guessed


class TestPageOrder:
    async def test_money_page_wins_over_contact_page(self) -> None:
        """Со страницы «write for us» адрес ведёт к тому, кто называет цену."""
        site = Site({"/": HOME, "/write-for-us/": MONEY_PAGE, "/contact/": CONTACT_PAGE})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "ads@site-sample.com"
        assert result.contact.page_kind is PageKind.MONEY

    async def test_attempts_are_capped_on_a_site_of_404s(self) -> None:
        """Сайт отвечает 404 на всё, кроме главной: обход не должен перебирать
        весь список слагов."""
        site = Site({"/": EMPTY_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            await ladder.find("site-sample.com")

        assert ladder.counters.pages_fetched <= 24

    async def test_open_pages_are_capped_on_a_site_that_answers_everything(self) -> None:
        """А здесь наоборот: сайт отдаёт 200 на любой адрес. Потолок
        открытых страниц не даёт разбирать их бесконечно."""

        class AlwaysOpen(Site):
            def __call__(self, request: httpx.Request) -> httpx.Response:
                self.requested.append(str(request.url))
                if "rdap.org" in str(request.url):
                    return httpx.Response(404, json={})
                return httpx.Response(200, text=EMPTY_PAGE, headers={"content-type": "text/html"})

        site = AlwaysOpen({})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            await ladder.find("site-sample.com")

        assert 0 < len(site.pages_requested) <= 8


class TestReachingTheSite:
    """Приёмы, взятые из соседней системы и подтверждённые замером: заметную часть
    доменов, за которые раньше платили, скрейпер теперь закрывает сам."""

    async def test_www_is_tried_when_apex_is_silent(self) -> None:
        """У части сайтов апекс без записи или без редиректа: запрос к нему
        просто не доезжает, а `www.` открывается."""

        class ApexIsDead(Site):
            def __call__(self, request: httpx.Request) -> httpx.Response:
                self.requested.append(str(request.url))
                if request.url.host == "site-sample.com":
                    raise httpx.ConnectError("апекс молчит")
                return httpx.Response(200, text=CONTACT_PAGE, headers={"content-type": "text/html"})

        site = ApexIsDead({})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.status is ContactStatus.FOUND
        assert any("www.site-sample.com" in url for url in site.requested)

    async def test_http_is_tried_when_https_fails(self) -> None:
        """Донор с протухшим сертификатом — всё ещё донор."""

        class HttpsIsBroken(Site):
            def __call__(self, request: httpx.Request) -> httpx.Response:
                self.requested.append(str(request.url))
                if request.url.scheme == "https":
                    raise httpx.ConnectError("сертификат протух")
                return httpx.Response(200, text=CONTACT_PAGE, headers={"content-type": "text/html"})

        site = HttpsIsBroken({})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.status is ContactStatus.FOUND
        assert any(url.startswith("http://") for url in site.requested)

    async def test_closed_site_is_counted_and_not_ground_through(self) -> None:
        """Сайт закрылся — перебирать по нему три десятка слагов незачем:
        это те же запросы в ту же стену."""

        class Closed(Site):
            def __call__(self, request: httpx.Request) -> httpx.Response:
                self.requested.append(str(request.url))
                return httpx.Response(403, text="нет")

        site = Closed({})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert ladder.counters.pages_blocked == 1
        assert len(site.pages_requested) <= 4  # четыре вида главной, и всё

    async def test_legal_page_is_a_source_of_last_resort(self) -> None:
        """Оператора указывают в «условиях» там, где контакты сведены
        к форме. Адрес оттуда слабее контактного, но лучше платного запроса."""
        legal = '<html><body><a href="mailto:owner@site-sample.com">оператор</a></body></html>'
        site = Site({"/": FORM_PAGE, "/terms/": legal})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "owner@site-sample.com"
        assert result.contact.page_kind is PageKind.LEGAL

    async def test_contact_page_outweighs_legal(self) -> None:
        legal = '<html><body><a href="mailto:legalowner@site-sample.com">оператор</a></body></html>'
        site = Site({"/": HOME, "/contact/": CONTACT_PAGE, "/terms/": legal})

        async with _client(site) as http:
            result = await ContactLadder(http).find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "info@site-sample.com"


class TestPaidFirst:
    """Обратный порядок: платная ступень впереди.

    Размен честный и назван цифрами в `_sequence`: платный сервис отвечает
    за секунду против десятка секунд обхода страниц, но видит все домены,
    а не остаток. На нашем замере платных запросов так выходит заметно больше.
    """

    async def test_paid_step_goes_first(self) -> None:
        site = Site({"/": HOME, "/write-for-us/": MONEY_PAGE})
        provider = FakeProvider(["paid@site-sample.com"])

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider, paid_first=True)
            result = await ladder.find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "paid@site-sample.com"
        assert provider.calls == ["site-sample.com"]
        assert site.requested == []  # страницы не качались вовсе
        assert ladder.counters.provider_found == 1
        assert ladder.counters.pages_entered == 0

    async def test_scraper_tops_up_what_the_paid_step_missed(self) -> None:
        """Ровно то, ради чего режим и делается: быстрый сбор платным,
        добор скрейпером по остатку."""
        site = Site({"/": HOME, "/write-for-us/": MONEY_PAGE})
        provider = FakeProvider([])  # сервис про домен ничего не знает

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider, paid_first=True)
            result = await ladder.find("site-sample.com")

        assert result.contact is not None
        assert result.contact.email == "ads@site-sample.com"
        assert result.source is ContactSource.PAGE
        assert ladder.counters.pages_found == 1

    async def test_paid_failure_does_not_swallow_the_free_steps(self) -> None:
        """Квота кончилась — не повод не искать бесплатно. Поймано этим же
        тестом: перестановка ступеней обрывала спуск на отказе платной,
        и домен оставался без контакта даром."""
        site = Site({"/": HOME, "/contact/": CONTACT_PAGE})
        provider = FakeProvider(error=ProviderQuotaError("кончилась"))

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider, paid_first=True)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.FOUND
        assert result.contact is not None
        assert result.contact.email == "info@site-sample.com"
        assert ladder.counters.pages_entered == 1

    async def test_paid_failure_survives_when_nothing_else_helps(self) -> None:
        """А если и бесплатные ничего не нашли — исход именно «не заплатили»,
        а не «контакта нет»: иначе домен похоронен навсегда."""
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(error=ProviderQuotaError("кончилась"))

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider, paid_first=True)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NO_QUOTA


class TestRdapSwitch:
    async def test_step_can_be_turned_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Ступень бесплатна по деньгам, но не по времени: часть
        запросов висит до таймаута, а адресов она на замерах не дала."""
        monkeypatch.setattr("backend.features.contacts.ladder.cfg.RDAP_ENABLED", False)
        site = Site({"/": EMPTY_PAGE}, rdap={"entities": []})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            await ladder.find("site-sample.com")

        assert ladder.counters.rdap_entered == 0
        assert not [u for u in site.requested if "rdap.org" in u]

    async def test_step_is_off_by_default(self) -> None:
        """Умолчание — выключено: на замерах ступень адресов не дала."""
        site = Site({"/": EMPTY_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            await ladder.find("site-sample.com")

        assert ladder.counters.rdap_entered == 0

    async def test_step_can_be_turned_back_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("backend.features.contacts.ladder.cfg.RDAP_ENABLED", True)
        site = Site({"/": EMPTY_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            await ladder.find("site-sample.com")

        assert ladder.counters.rdap_entered == 1


class TestOutcomes:
    async def test_form_without_address_goes_to_the_manual_queue(self) -> None:
        site = Site({"/": FORM_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http, manual_queue_left=2)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.FORM_ONLY
        assert ladder.manual_queue_left == 1
        assert ladder.counters.manual_queued == 1

    async def test_form_beyond_the_guideline_is_a_form_all_the_same(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Потолок «Форм» — ориентир темпа, а не запрет (решение Anthony 11.10.2026):
        сверх него домен — та же «только форма» и та же строка очереди. Лог говорил
        «ждёт следующего месяца» — про домен, который ничего не ждёт."""
        caplog.set_level(logging.INFO, logger="backend.features.contacts")
        site = Site({"/": FORM_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http, manual_queue_left=0)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.FORM_ONLY
        assert ladder.counters.manual_queued == 0
        assert ladder.counters.form_only == 1
        said = [record.getMessage() for record in caplog.records]
        assert not [line for line in said if "следующего месяца" in line]
        assert [line for line in said if "ориентир ничего не держит" in line]

    async def test_search_form_is_not_a_way_to_write(self) -> None:
        """Голый `<form` делал «формой без адреса» любой сайт со строкой поиска,
        и домен уходил в ручную очередь, где писать некуда."""
        site = Site({"/": SEARCH_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http, manual_queue_left=2)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert ladder.manual_queue_left == 2

    async def test_nothing_anywhere_is_not_found(self) -> None:
        site = Site({"/": EMPTY_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert ladder.counters.not_found == 1

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (ProviderQuotaError("кончилась"), ContactStatus.NO_QUOTA),
            (ProviderRateLimitError("частота"), ContactStatus.RATE_LIMITED),
            (ProviderBlockedError("учётку закрыли"), ContactStatus.PAID_OFF),
            (ProviderKeyRefusedError("ключ не принят (HTTP 401)"), ContactStatus.PAID_OFF),
        ],
    )
    async def test_paid_failure_is_not_absence_of_contact(
        self, error: Exception, status: ContactStatus
    ) -> None:
        """Слить «не заплатили» в «контакта нет» значит похоронить домен."""
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(error=error)

        async with _client(site) as http:
            result = await ContactLadder(http, provider=provider).find("site-sample.com")

        assert result.status is status
        assert result.status is not ContactStatus.NOT_FOUND

    @pytest.mark.parametrize(
        ("error", "why"),
        [
            (ProviderKeyRefusedError("ключ не принят (HTTP 401)"), "ключ не принят"),
            (ProviderBlockedError("учётку закрыли"), "учётка закрыта"),
        ],
        ids=["ключ", "учётка"],
    )
    async def test_refused_account_is_not_asked_again_in_the_pass(
        self, error: ProviderBlockedError, why: str
    ) -> None:
        """Ключ не принят или учётку закрыли (решение продаж 20.10.2026): до конца прохода
        ступень не спрашивает — следующий домен упёрся бы в тот же отказ. Домены — «не
        спросили», а не «сайт закрылся» (`blocked` у продаж); причина — для отчёта прохода."""
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(error=error)

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            first = await ladder.find("site-sample.com")
            second = await ladder.find("other.com")

        assert (first.status, second.status) == (ContactStatus.PAID_OFF, ContactStatus.PAID_OFF)
        assert provider.calls == ["site-sample.com"]
        assert ladder.paid_closed == PaidUnavailable(ContactStatus.PAID_OFF, why)
        assert ladder.counters.provider_refused == 1

    async def test_domain_the_provider_refuses_is_settled_not_retried(self) -> None:
        """Провайдер не работает с доменом (владелец запретил): адресов у платной ступени
        нет — исход «не нашли», а не «сбой», который повторялся бы через день и неделю.
        И это не отказ сервиса: учётка жива, в её кабинет идти незачем."""
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(error=ProviderDomainRefusedError("не работает с доменом"))

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert provider.calls == ["site-sample.com"]
        assert ladder.counters.provider_refused == 0

    async def test_refusal_is_counted_apart_from_not_finding(self) -> None:
        """«Ступень отказала» и «ступень не нашла» — разные числа.

        Учётка провайдера может быть закрыта: ступень отказывает
        на каждом домене, а отчёт печатал бы «нашли 0» — неотличимо
        от «провайдер этих доменов не знает».
        """
        site = Site({"/": EMPTY_PAGE})
        provider = FakeProvider(error=ProviderBlockedError("учётку закрыли"))

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=provider)
            await ladder.find("site-sample.com")

        assert ladder.counters.provider_entered == 1
        assert ladder.counters.provider_found == 0
        assert ladder.counters.provider_refused == 1
        assert "закрыли" in ladder.counters.provider_refusal
        assert ladder.counters.as_report()["provider_refused"] == 1

    async def test_ladder_works_without_a_paid_provider(self) -> None:
        """Отладочный режим: три бесплатные ступени и честный not_found."""
        site = Site({"/": EMPTY_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http, provider=None)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        assert ladder.counters.provider_entered == 0

    async def test_rejected_addresses_are_counted_with_reasons(self) -> None:
        """Отсев виден: без причин фильтр не настроить."""
        page = "<html><body><p>noreply@site-sample.com и hello@example.com</p></body></html>"
        site = Site({"/": page})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            result = await ladder.find("site-sample.com")

        assert result.status is ContactStatus.NOT_FOUND
        reasons = dict(result.rejected)
        assert "не принимает ответов" in reasons["noreply@site-sample.com"]
        assert "домен сервиса" in reasons["hello@example.com"]
        assert ladder.counters.rejected_emails == 2


class TestCounters:
    async def test_report_has_every_step(self) -> None:
        site = Site({"/": HOME, "/write-for-us/": MONEY_PAGE})

        async with _client(site) as http:
            ladder = ContactLadder(http)
            await ladder.find("site-sample.com")

        report = ladder.counters.as_report()
        for key in ("mx_checked", "pages_entered", "pages_found", "rdap_entered", "not_found"):
            assert key in report
        assert report["mx_checked"] == 1
        assert report["pages_found"] == 1
        assert report["rdap_entered"] == 0
