"""Извлечение адреса со страницы и фильтр качества.

Проверяется не только «нашёлся адрес», но и то, какой именно из найденных
пойдёт в письмо: на странице их обычно несколько, и выбор между
`info@` и адресом со страницы «advertise» — это выбор между поддержкой
и тем, кто называет цену.
"""

from __future__ import annotations

import time

import pytest
from backend.features.contacts.extract import (
    decode_cloudflare,
    extract_emails,
    extract_obfuscated,
    find_contact_links,
    repair_glued_domain,
)
from backend.features.contacts.known_addresses import FREE_MAILBOX_DOMAINS, MAIL_ONLY_DOMAINS
from backend.features.contacts.quality import (
    Candidate,
    best,
    rejection_reason,
    trusted_guess,
    weight,
)
from backend.features.core.domain import ContactSource, PageKind


def _cf_encode(email: str, key: int = 0x2A) -> str:
    """Зашифровать адрес так, как это делает Cloudflare, — для проверки
    раскодирования вторым способом, а не сверкой с заранее записанной строкой."""
    return f"{key:02x}" + "".join(f"{ord(ch) ^ key:02x}" for ch in email)


class TestExtract:
    def test_mailto(self) -> None:
        html = '<a href="mailto:Editor@Site-sample.com?subject=hi">пишите</a>'
        assert extract_emails(html) == {"editor@site-sample.com"}

    @pytest.mark.parametrize(
        ("href", "email"),
        [
            ("mailto:info%40site-sample.com", "info@site-sample.com"),
            ("mailto:ads%40site-sample.com?subject=Hi%20there", "ads@site-sample.com"),
            ("mailto:info&#64;site-sample.com", "info@site-sample.com"),
        ],
    )
    def test_mailto_is_percent_decoded(self, href: str, email: str) -> None:
        """Комментарий обещал процентную раскодировку, код делал только
        сущности HTML (BACKLOG 28.09): теперь и то, и другое."""
        assert extract_emails(f'<a href="{href}">mail</a>') == {email}

    def test_mailto_two_addresses_in_one_link(self) -> None:
        html = '<a href="mailto:a@site-sample.com,b@site-sample.com">оба</a>'
        assert extract_emails(html) == {"a@site-sample.com", "b@site-sample.com"}

    def test_plain_text(self) -> None:
        html = "<p>Пишите на ads@site-sample.com по вопросам размещения.</p>"
        assert extract_emails(html) == {"ads@site-sample.com"}

    def test_cloudflare_attribute(self) -> None:
        html = f'<a href="/cdn-cgi/l/email-protection" data-cfemail="{_cf_encode("ads@site-sample.com")}">почта</a>'
        assert extract_emails(html) == {"ads@site-sample.com"}

    def test_cloudflare_in_href(self) -> None:
        html = f'<a href="/cdn-cgi/l/email-protection#{_cf_encode("editor@site-sample.com")}">почта</a>'
        assert extract_emails(html) == {"editor@site-sample.com"}

    def test_broken_cloudflare_string_is_not_a_crash(self) -> None:
        """Мусорный атрибут — не поломка страницы: адреса просто нет."""
        assert decode_cloudflare("не-шестнадцатеричное") == ""
        assert decode_cloudflare("ff") == ""

    def test_obfuscation_is_not_a_direct_address(self) -> None:
        """Угаданный адрес приходит отдельным списком: доверяют ему не всегда."""
        html = "<p>write to info [at] site-sample [dot] com</p>"
        assert extract_emails(html) == set()
        assert extract_obfuscated(html) == {"info@site-sample.com"}

    def test_html_entity(self) -> None:
        html = "<p>info&#64;site-sample.com</p>"
        assert "info@site-sample.com" in extract_emails(html)

    def test_empty_page_is_legal(self) -> None:
        assert extract_emails("") == set()
        assert extract_emails("<html><body>нет адреса</body></html>") == set()

    def test_ordinary_text_turns_into_a_plausible_address(self) -> None:
        """Цена приёма: обычная фраза после замены выглядит как настоящий
        адрес, и фильтру качества придраться не к чему. Отсекает её не
        фильтр, а правило доверия — оно требует домен сайта."""
        assert extract_obfuscated("<p>meet at the dot com</p>") == {"meet@the.com"}
        assert rejection_reason("meet@the.com") is None
        assert not trusted_guess("meet@the.com", site_host="site-sample.com")
        assert trusted_guess("info@site-sample.com", site_host="site-sample.com")
        assert trusted_guess("mike.blogger@gmail.com", site_host="site-sample.com")


class TestBareAt:
    """Голое «at» — обычное английское слово (ревью e6, 02.10.2026).

    Живьём кодом прода: «hosted here at Trail-Sample.com» на странице
    «о нас» давал here@trail-sample.com, «March 05, 2024 At biz-sample.com» —
    2024@biz-sample.com. Оба на домене сайта, правилу доверия придраться не
    к чему, и оба выигрывали выбор адреса.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "All of our content will still be hosted here at Trail-Sample.com",
            "Last Updated: March 05, 2024 At biz-sample.com, it's our goal",
            "Our team at biz-sample.com is dedicated to small owners",
            "The marketing at site-sample.com grew last year",
        ],
    )
    def test_prose_is_not_an_address(self, text: str) -> None:
        assert extract_obfuscated(f"<p>{text}</p>") == set()

    @pytest.mark.parametrize(
        ("text", "email"),
        [
            ("Email: info at site-sample dot com", "info@site-sample.com"),
            ("Editor AT Site-sample DOT com", "editor@site-sample.com"),
            ("Write to ads at site-sample.com for pricing", "ads@site-sample.com"),
            ("info(at)site-sample.com", "info@site-sample.com"),
        ],
    )
    def test_obfuscation_is_still_read(self, text: str, email: str) -> None:
        """Обратная сторона: так прячут адрес те, кто продаёт размещение."""
        assert extract_obfuscated(f"<p>{text}</p>") == {email}

    @pytest.mark.parametrize(
        "text",
        [
            "Get help at site-sample.com",
            "Say hi at site-sample.com",
            "Head of Sales at site-sample.com",
            "Digital marketing at site-sample.com",
            "Social media at site-sample.com",
            "Find more info at site-sample.com",
            "Talk to our customer support team at site-sample.com",
        ],
    )
    def test_roles_that_are_prose_before_at(self, text: str) -> None:
        """Перед голым «at» — только «почтовые» роли: помощь, продажи и соцсети
        в прозе стоят перед «at» постоянно (ревью #137)."""
        assert extract_obfuscated(f"<p>{text}</p>") == set()

    @pytest.mark.parametrize(
        ("text", "found"),
        [
            ("Write to mike.blogger at gmail.com", {"mike.blogger@gmail.com"}),
            ("jane at gmail.com", {"jane@gmail.com"}),
            ("Log in at gmail.com", set()),
            ("Find us at gmail.com", set()),
            ("Your photos are available at iCloud.com", set()),
            ("Check your mail at Outlook.com", set()),
            ("Open your inbox at Gmail.com", set()),
            ("Create an account at gmail.com", set()),
        ],
    )
    def test_free_mailbox_after_bare_at(self, text: str, found: set[str]) -> None:
        """Так пишут мелкие блоги: «mike at gmail.com». Кроме оборотов вроде
        «Log in at gmail.com» и прозы инструкций, где перед «at» не локальная
        часть (ревью e6 #144)."""
        assert extract_obfuscated(f"<p>{text}</p>") == found

    @pytest.mark.parametrize(
        "text", ["Check mail at Outlook.com", "Get info at Yahoo.com", "Contact at gmail.com"]
    )
    def test_role_word_on_free_mail_is_not_trusted(self, text: str) -> None:
        """Ролевое слово перед «at» читается адресом на любом домене, но на
        бесплатной почте такой ящик владельцу сайта не принадлежит: догадке
        не верим (ревью e6 #144)."""
        (email,) = extract_obfuscated(f"<p>{text}</p>")
        assert not trusted_guess(email, site_host="site-sample.com")

    @pytest.mark.parametrize(
        "text",
        [
            "Read the full story at MSN.com",
            "Read more at msn.com",
            "More news at MSN.com today",
            "Shop at Orange.fr now",
            "The app is available at Seznam.cz",
            "Listen live at web.de",
            "Read more at Yahoo.com",
        ],
    )
    def test_prose_about_a_mail_portal_is_not_an_address(self, text: str) -> None:
        """У почты-портала есть новости и магазин, о них пишут прозой: слово
        перед «at» становилось адресом на портале (ревью e6 #144)."""
        assert extract_obfuscated(f"<p>{text}</p>") == set()

    @pytest.mark.parametrize(
        ("text", "email"),
        [("ivan.petrov at bk.ru", "ivan.petrov@bk.ru"), ("anna at proton.me", "anna@proton.me")],
    )
    def test_mail_without_a_portal_is_read(self, text: str, email: str) -> None:
        assert extract_obfuscated(f"<p>{text}</p>") == {email}

    def test_mailbox_on_a_portal_is_the_price(self) -> None:
        """Цена решения: «hans at web.de» не читается. Такая запись редка,
        а проза о портале — нет."""
        assert extract_obfuscated("<p>hans at web.de</p>") == set()

    def test_mail_without_a_portal_is_free_mail(self) -> None:
        """Узкий список — часть общего: по общему адрес весит как личный."""
        assert MAIL_ONLY_DOMAINS <= FREE_MAILBOX_DOMAINS


class TestLinearTime:
    """Разбор идёт в цикле событий: одна страница, разбираемая секундами,
    стоит всех параллельных доменов прохода (ревью #137, e6). Потолок щедрый —
    в сотни раз выше нормы, — чтобы тест не падал от нагрузки машины, но
    ловил возврат квадратичного времени (было 33–38 с и 8,5 с)."""

    def test_long_whitespace_run(self) -> None:
        html = "<div>" + "\n" * 40_000 + "info at site-sample dot com</div>"
        started = time.perf_counter()
        assert extract_obfuscated(html) == {"info@site-sample.com"}
        assert time.perf_counter() - started < 1.0

    @pytest.mark.parametrize("token", ["a." * 50_000, "a+" * 50_000, "a-" * 50_000])
    def test_long_dotted_token(self, token: str) -> None:
        """Правило бесплатной почты начиналось на каждой точке внутри токена
        и, не найдя за ним бесплатной почты, пробовало следующую."""
        started = time.perf_counter()
        assert extract_obfuscated(f"<p>{token}</p>") == set()
        assert time.perf_counter() - started < 1.0

    def test_long_token_without_an_address(self) -> None:
        html = (
            f"<body><script>var data = '{'a' * 100_000}';</script><p>ads@site-sample.com</p></body>"
        )
        started = time.perf_counter()
        assert extract_emails(html) == {"ads@site-sample.com"}
        assert time.perf_counter() - started < 1.0


class TestGluedTail:
    """Хвост соседнего слова, слипшийся с зоной адреса.

    Проверяется в обе стороны, и вторая важнее первой: не починить адрес
    значит потерять донора, а обрезать живую зону значит написать не тому,
    кому писали, и не узнать об этом никогда.
    """

    @pytest.mark.parametrize(
        ("html", "expected"),
        [
            ("<p>Пишите на ads@gmail.comJanuary 5, 2024</p>", "ads@gmail.com"),
            ("<p>ads@site-sample.com2024 год</p>", "ads@site-sample.com"),
            ("<p>ads@gmail.comЯнварь</p>", "ads@gmail.com"),
        ],
    )
    def test_tail_is_cut_off(self, html: str, expected: str) -> None:
        assert extract_emails(html) == {expected}

    @pytest.mark.parametrize(
        "domain",
        ["example.company", "site.network", "x.institute", "y.international", "z.phone"],
    )
    def test_long_zone_survives(self, domain: str) -> None:
        """Список известных зон обрезал бы `company` до `com`, а `institute` до `in`.

        Именно так вела себя рабочая реализация, у которой список был.
        """
        assert repair_glued_domain(domain) == domain

    @pytest.mark.parametrize(
        "domain",
        [
            "site.xn--p1ai",
            "сайт.рф",
            # `xn--d1acj3b` (.дети) — та самая опасная форма: две строчные
            # буквы, сразу за ними цифра. Держит её только привязка поиска
            # к началу метки; снимут привязку — зона обрежется до `.acj`.
            "site.xn--d1acj3b",
        ],
    )
    def test_punycode_zone_survives(self, domain: str) -> None:
        """Единственная зона с цифрами — punycode; по цифре её резать нельзя."""
        assert repair_glued_domain(domain) == domain

    @pytest.mark.parametrize(
        "domain", ["SITE-SAMPLE.COM", "Site-sample.Com", "site-sample.com", "site.co.uk"]
    )
    def test_ordinary_domain_is_untouched(self, domain: str) -> None:
        assert repair_glued_domain(domain) == domain

    def test_lowercase_tail_is_left_as_is(self) -> None:
        """Осознанный предел: строчный хвост от долгой зоны не отличить.

        Обрезанный адрес молча уехал бы чужому живому человеку. Не
        починенный, он и не проходит — узкий случай, где зоны заведомо
        нет, отсеивает фильтр годности.
        """
        assert repair_glued_domain("gmail.comand") == "gmail.comand"
        assert rejection_reason("ads@gmail.comand") is not None


class TestContactLinks:
    def test_by_href(self) -> None:
        html = '<a href="/write-for-us/">пишите нам</a><a href="/news">новости</a>'
        assert find_contact_links(html, slugs=frozenset({"write-for-us"})) == {"/write-for-us/"}

    def test_by_anchor_text_when_slug_is_unguessable(self) -> None:
        """Раздел лежит по адресу /p/12345, и угадать его по слагу нельзя —
        зато анкор называет вещи своими именами."""
        html = '<a href="/p/12345">Advertise with us</a>'
        assert find_contact_links(html, slugs=frozenset({"advertise"})) == {"/p/12345"}

    def test_service_links_are_skipped(self) -> None:
        html = '<a href="mailto:a@b.com">contact</a><a href="#contact">contact</a>'
        assert find_contact_links(html, slugs=frozenset({"contact"})) == set()


class TestRejection:
    @pytest.mark.parametrize(
        ("email", "marker"),
        [
            ("noreply@site-sample.com", "не принимает ответов"),
            ("your-email@site-sample.com", "заглушка вместо адреса"),
            ("hello@example.com", "домен сервиса"),
            ("owner@whoisguard.com", "регистратор"),
            ("logo@site-sample.com.png", "хвост имени файла"),
            ("совсем не адрес", "не похож на адрес"),
        ],
    )
    def test_named_reason(self, email: str, marker: str) -> None:
        """Причина называет правило: «отсеян фильтром» не даёт его настроить."""
        reason = rejection_reason(email)
        assert reason is not None
        assert marker in reason

    @pytest.mark.parametrize(
        "email",
        [
            "info@site-sample.com",
            "ads@site-sample.com",
            "vitaly@site-sample.com",
            "webmaster@gmail.com",
            # Издание о приватности — годный донор: сверяются метки домена,
            # а не подстроки.
            "editor@privacyinternational.org",
        ],
    )
    def test_usable_addresses_pass(self, email: str) -> None:
        assert rejection_reason(email) is None

    @pytest.mark.parametrize(
        ("email", "marker"),
        [
            ("xxx@xxx.xxx", "заглушка"),
            ("aaa@site-sample.com", "заглушка"),
            ("optout@experian.com", "чужой отдел"),
            ("unsubscribe@site-sample.com", "чужой отдел"),
            ("abuse@site-sample.com", "чужой отдел"),
            ("careers@site-sample.com", "чужой отдел"),
            ("legal@site-sample.com", "чужой отдел"),
            ("online@consumerprivacy.experian.com", "поддоменом"),
            ("hello@privacy.site-sample.com", "поддоменом"),
        ],
    )
    def test_found_by_the_live_run(self, email: str, marker: str) -> None:
        """Оба случая пришли с боевого прогона: заглушку
        `xxx@xxx.xxx` фильтр пропустил как обычный адрес, а адрес отписки —
        как рабочий контакт. Письмо в отписку — это не только бесполезно,
        это заявка на жалобу."""
        reason = rejection_reason(email)
        assert reason is not None
        assert marker in reason


class TestVendorSubdomains:
    """Домен сервиса на третьем уровне. Найдено боевым прогоном 27.09.2026.

    Ключ телеметрии выглядит как адрес и проходит любую проверку формы:
    списка доменов сервисов недостаточно, если сверять только точное
    совпадение — адрес сидит на поддомене.
    """

    @pytest.mark.parametrize(
        "email",
        [
            "a1b2c3d4e5f60718293a4b5c6d7e8f90@o123456.ingest.sentry.io",
            "0f1e2d3c4b5a69788796a5b4c3d2e1f0@sentry.example.net",
            "abc@www.google.com",
        ],
    )
    def test_service_subdomain_is_rejected(self, email: str) -> None:
        assert rejection_reason(email) is not None

    @pytest.mark.parametrize(
        "email",
        [
            # Sentry на СВОЁМ домене площадки: списком доменов не ловится.
            "1234567890abcdef1234567890abcdef@sentry.shop-sample.com",
            "fedcba9876543210fedcba9876543210@sentry.notes-sample.dev",
            # И на чужом домене без слова sentry вовсе — остаётся форма ключа.
            "a1b2c3d4e5f60718293a4b5c6d7e8f90@o123456.example-analytics.net",
        ],
    )
    def test_telemetry_key_is_not_a_mailbox(self, email: str) -> None:
        """32 шестнадцатеричных символа в локальной части — это DSN, не ящик.

        Признак по форме, а не по домену: боевой прогон 27.09.2026 отдал несколько
        вариантов подряд, и последний был Sentry на домене самой площадки.
        Сколько доменов в список ни добавь, следующий будет новый.
        """
        assert rejection_reason(email) is not None

    def test_mangled_telemetry_key_is_still_not_a_mailbox(self) -> None:
        """Сломанное JSON-экранирование приклеивает `u003e` к ключу.

        Такой адрес форму ключа уже не проходит — 32 hex перестают быть
        всей локальной частью, — и его ловит только то, что домен начинается
        на `sentry.`. В данных прогона этот мусор встретился живьём
        (`u003epress@notes-sample.dev` рядом с DSN того же сайта).
        """
        assert (
            rejection_reason("u003e1234567890abcdef1234567890abcdef@sentry.shop-sample.com")
            is not None
        )

    def test_hex_looking_but_short_local_part_survives(self) -> None:
        """Граница: `abc123@site-sample.com` — обычный адрес, а не ключ."""
        assert rejection_reason("abc123@site-sample.com") is None

    def test_own_domain_that_merely_ends_with_a_word_survives(self) -> None:
        """`sample-sentry.io` — не `sentry.io`: границей служит точка, а не подстрока."""
        assert rejection_reason("ads@sample-sentry.io") is None

    @pytest.mark.parametrize("email", ["contact@imaginarylane.example", "info@site.invalid"])
    def test_reserved_zone_is_rejected(self, email: str) -> None:
        """RFC 2606 держит эти зоны под примеры — со страниц они и приезжают."""
        assert rejection_reason(email) is not None

    def test_fixture_zone_stays_usable(self) -> None:
        """`.test` тем же RFC зарезервирована, но на ней стоят фикстуры репо.

        Запретив её, мы отняли бы у тестов единственный домен, по которому
        нельзя случайно уйти в живую сеть.
        """
        assert rejection_reason("ads@site.example.test") is None


class TestPlaceholderDomains:
    """Со страниц снимаются адреса из
    примеров — `support@yourcompany.com`, `you@yourbusiness.com`,
    `jane.doe@company.com`. Правило по форме имени домена, а не
    список: заглушек бесконечно много, ниши и страны разные."""

    @pytest.mark.parametrize(
        "email",
        [
            "support@yourcompany.com",
            "you@yourbusiness.com",
            "jane.doe@company.com",
            "info@my-site.co.uk",
            "hello@yourwebsite.de",
            "editor@acme.com",
        ],
    )
    def test_placeholder_domain_is_refused(self, email: str) -> None:
        reason = rejection_reason(email)
        assert reason is not None
        assert "домен-заглушка" in reason

    @pytest.mark.parametrize(
        "email",
        [
            # Настоящее издание: голый префикс `your`
            # отрезал бы его.
            "info@yourstory.com",
            "info@business.test",
            "press@companyname.test",
            "hello@websitebuilder.test",
            "team@mycompany-sample.com",
        ],
    )
    def test_real_sites_with_similar_names_pass(self, email: str) -> None:
        assert rejection_reason(email) is None


class TestNotTheSitesMailbox:
    """Прогон 27.09.2026 по площадкам: адреса, правдоподобные на вид и
    даже подтверждённые проверкой ящика, но принадлежащие не сайту — хостеру
    на странице-заглушке, платформе блогов в подвале публикации, юрфирме,
    которая представляет платформу в ЕС. Писать туда о размещении бессмысленно."""

    @pytest.mark.parametrize(
        ("email", "marker"),
        [
            ("support@beget.com", "хостера"),
            ("bills@beget.com", "хостера"),
            ("info@hostinger.com", "хостера"),
            ("support@ovh.com", "хостера"),
            # С 02.10.2026 его раньше хостера ловит отдел защиты данных: ящик
            # сверяется без разделителей (`data-protection` = `dataprotection`).
            ("data-protection@hetzner.com", "чужой отдел"),
            ("support@substack.com", "платформы, а не автора"),
            ("dsa@substackinc.com", "домен сервиса"),
            ("eurepresentative.substack@lawfirm-sample.com", "представитель"),
            ("ukrepresentative.substack@lawfirm-sample.com", "представитель"),
            ("substack-dsa@dsa-agent-sample.eu", "представитель"),
            ("mailaddress@client.com", "домен-заглушка"),
            ("info@sample-network.comif", "слипшимся хвостом"),
            ("info@longread-sample.comor", "слипшимся хвостом"),
        ],
    )
    def test_refused_with_its_reason(self, email: str, marker: str) -> None:
        reason = rejection_reason(email)
        assert reason is not None
        assert marker in reason

    @pytest.mark.parametrize(
        "email",
        [
            # Автор на платформе — законный адрес: ящик платформы отличается формой.
            "gardensample@substack.com",
            # `ovh` подстрокой в чужом имени — не хостер.
            "info@covhouse-sample.com",
            # Представитель по продажам — тот, кто нам и нужен.
            "salesrepresentative@site-sample.com",
            # Долгие живые зоны, которые начинаются на com/net/org.
            "hello@site-sample.company",
            "news@site-sample.community",
            "contact@star-sample.network",
            "info@sample-network.com",
            "editor@site-sample.com.au",
            "info@clientearth.org",
        ],
    )
    def test_similar_real_addresses_pass(self, email: str) -> None:
        assert rejection_reason(email) is None


class TestWeight:
    def test_money_page_beats_home(self) -> None:
        """Адрес со страницы «advertise» ведёт к тому, кто называет цену,
        а общий info@ с главной — в поддержку."""
        ads = Candidate("ads@site-sample.com", ContactSource.PAGE, PageKind.MONEY)
        info = Candidate("info@site-sample.com", ContactSource.PAGE, PageKind.HOME)
        assert best([info, ads], site_host="site-sample.com") is ads

    def test_own_domain_beats_free_mailbox(self) -> None:
        own = Candidate("editor@site-sample.com", ContactSource.PAGE, PageKind.CONTACT)
        free = Candidate("editor@gmail.com", ContactSource.PAGE, PageKind.CONTACT)
        assert best([free, own], site_host="site-sample.com") is own

    def test_contact_page_beats_about(self) -> None:
        contact = Candidate("a@site-sample.com", ContactSource.PAGE, PageKind.CONTACT)
        about = Candidate("b@site-sample.com", ContactSource.PAGE, PageKind.ABOUT)
        assert best([about, contact], site_host="site-sample.com") is contact

    def test_provider_confidence_counts(self) -> None:
        sure = Candidate("a@site-sample.com", ContactSource.PROVIDER, confidence=95)
        unsure = Candidate("b@site-sample.com", ContactSource.PROVIDER, confidence=70)
        assert weight(sure, site_host="site-sample.com") > weight(
            unsure, site_host="site-sample.com"
        )

    def test_nothing_found_is_legal(self) -> None:
        assert best([], site_host="site-sample.com") is None

    @pytest.mark.parametrize("domain", ["bk.ru", "web.de", "t-online.de", "ukr.net", "wp.pl"])
    def test_local_free_mail_weighs_as_free_mail(self, domain: str) -> None:
        """Ящик владельца на местной бесплатной почте весил как адрес чужого
        домена, а не как личный (находка «Продаж», 02.10.2026)."""
        local = Candidate(f"owner@{domain}", ContactSource.PAGE, PageKind.CONTACT)
        gmail = Candidate("owner@gmail.com", ContactSource.PAGE, PageKind.CONTACT)
        assert weight(local, site_host="site-sample.com") == weight(
            gmail, site_host="site-sample.com"
        )

    def test_tie_goes_to_the_domain_with_more_addresses(self) -> None:
        """Сайт с нулевым MX: все кандидаты сторонние, веса равны — раньше
        побеждал самый короткий адрес (ящик подписного сервиса), хотя несколько
        адресов лежали на домене самой организации (ревью e6, BACKLOG 02.10)."""
        org = [
            Candidate(f"{name}@org-of-site.example", ContactSource.PAGE, PageKind.CONTACT)
            for name in ("press", "office", "editorial", "partnerships")
        ]
        service = Candidate("hi@ml.example", ContactSource.PAGE, PageKind.CONTACT)
        chosen = best([service, *org], site_host="null-mx-site.example")
        assert chosen is not None
        assert chosen.mail_domain == "org-of-site.example"

    def test_site_domain_still_beats_a_crowd_of_foreign_addresses(self) -> None:
        """Частота домена — довод при ничьей, а не вместо веса за домен сайта."""
        crowd = [
            Candidate(f"{name}@other.example", ContactSource.PAGE, PageKind.CONTACT)
            for name in ("a", "b", "c")
        ]
        own = Candidate("owner@site-sample.com", ContactSource.PAGE, PageKind.CONTACT)
        assert best([*crowd, own], site_host="site-sample.com") is own

    def test_a_direct_address_beats_any_guess(self) -> None:
        """Догадка из обфускации — только когда прямого адреса нет: с весом
        за домен сайта ролевая догадка обгоняла настоящий ящик со страницы."""
        guess = Candidate("info@site-sample.com", ContactSource.PAGE, PageKind.MONEY, guessed=True)
        direct = Candidate("owner@gmail.com", ContactSource.PAGE, PageKind.HOME)
        assert best([guess, direct], site_host="site-sample.com") is direct
        assert best([guess], site_host="site-sample.com") is guess
