"""Главная как вторая сторона судьи: что считается признаком магазина.

Ловушка здесь одна и дорогая: признак, который есть и у изданий.
Замер 23.09 по главным — раздел `/shop` у многих изданий, `/checkout`
у тех, кто продаёт подписку. Признаком магазина они стали бы ложным
обвинением многим донорам.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from backend.features.contacts.pages import FetchedPage, PageFetcher
from backend.features.core.domain import PageKind
from backend.features.donors.home_signals import (
    MAX_HOME_TEXT,
    check_home,
    looks_denied,
    read_home,
    visible_text,
)
from backend.features.donors.site_index import index_homes
from backend.features.serp.protocol import SerpResult
from tests.protection_pages import IMPERVA_BLOCK, PARDON_ARTICLE, answering


def page(body: str, head: str = "") -> str:
    return f"<html><head><title>Главная</title>{head}</head><body>{body}</body></html>"


@pytest.mark.parametrize(
    ("html", "mark"),
    [
        (page('<a href="/warenkorb">Warenkorb</a>'), "cart:/warenkorb"),
        (page('<a href="https://x.test/cart?ref=1">Cart</a>'), "cart:/cart"),
        (page('<a href="/panier/">Panier</a>'), "cart:/panier"),
        (
            page(
                "",
                '<script type="application/ld+json">{"@type": "Product", "sku": "A1"}</script>',
            ),
            "schema:Product",
        ),
        (
            page(
                "",
                '<script type="application/ld+json">'
                '{"@graph": [{"@type": ["Organization", "ElectronicsStore"]}]}</script>',
            ),
            "schema:ElectronicsStore",
        ),
        (page("", '<meta name="generator" content="Shopware 6">'), "engine:shopware"),
        (page("", '<meta property="og:type" content="product">'), "og:product"),
    ],
)
def test_shop_mark_is_found(html: str, mark: str) -> None:
    assert mark in read_home(html).shop


@pytest.mark.parametrize(
    "href",
    ["/shop", "/shop/abo", "/store", "/checkout", "/produkte", "/cartoons/", "/basketball"],
)
def test_publisher_shop_section_is_not_a_mark(href: str) -> None:
    """Подписка, мерч и слова, начинающиеся с «cart», — не корзина."""
    signals = read_home(page(f'<nav><a href="{href}">Раздел</a></nav>'))
    assert signals.shop == ()
    assert not signals.is_shop


def test_broken_markup_does_not_break_parsing() -> None:
    html = page(
        '<a href="/basket">Basket</a>',
        '<script type="application/ld+json">{не json</script>',
    )
    assert read_home(html).shop == ("cart:/basket",)


def test_arbiter_sees_menu_and_marks() -> None:
    html = page(
        '<nav><a href="/kaffee">Kaffee</a><a href="/maschinen">Maschinen</a>'
        '<a href="/warenkorb">Warenkorb</a></nav>',
        '<meta name="description" content="Rösterei aus Wien">',
    )
    text = read_home(html).as_text()
    assert "Rösterei aus Wien" in text
    assert "Kaffee · Maschinen" in text
    assert "cart:/warenkorb" in text


def test_product_with_only_rating_is_a_review_not_a_shop() -> None:
    """Так размечают обзор, а не товар на продажу. Замер 23.09: сообщество
    с такой разметкой арбитр отрезал как магазин."""
    html = page(
        "",
        '<script type="application/ld+json">'
        '{"@type": "Product", "name": "X", "aggregateRating": {"ratingValue": 4}}</script>',
    )
    assert read_home(html).shop == ()


@pytest.mark.parametrize(
    ("html", "mark"),
    [
        (page('<a href="/pricing">Pricing</a>'), "path:/pricing"),
        (page('<a href="https://x.test/contact-sales/">Talk to sales</a>'), "path:/contact-sales"),
        (page('<a href="/book-appointment">Book</a>'), "path:/book-appointment"),
        (
            page("", '<script type="application/ld+json">{"@type": "Dentist"}</script>'),
            "schema:Dentist",
        ),
        (
            page(
                "", '<script type="application/ld+json">{"@type": "SoftwareApplication"}</script>'
            ),
            "schema:SoftwareApplication",
        ),
    ],
)
def test_service_mark_is_found(html: str, mark: str) -> None:
    """Услуга без корзины: стоматология, агентство, программный сервис.
    23.09 модель пропустила несколько таких блогов как издания."""
    signals = read_home(html)
    assert mark in signals.service
    assert signals.sells


@pytest.mark.parametrize("href", ["/login", "/signup", "/register", "/subscribe", "/newsletter"])
def test_login_and_signup_are_not_service_marks(href: str) -> None:
    """Вход и регистрация есть у изданий — nerdwallet, investopedia, wallethub."""
    assert read_home(page(f'<a href="{href}">x</a>')).service == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title",
    [
        "Just a moment...",
        "DDoS-Guard",
        "Human Verification",
        # 15.10.2026 — главные сбора продаж: судья сегмента читал их как сам сайт.
        "BotBlocker security plugin",
        "Checking your connection",
        "Checking…",
        "Проверка браузера",
        "Подождите...",
        "Einen Moment …",
        "Un momento...",
        "403",
        "Ошибка 403",
        "DDoS protection by Cloudflare",
        "Überprüfung, ob Sie ein Mensch sind",
        "Vérification que vous êtes un humain",
        "Carregando...",
        "请稍候…",
        "Зачекайте...",
    ],
)
async def test_protection_stub_is_a_closed_home(
    monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    """Заглушка защиты с кодом 200 — это закрытая главная, а не её текст:
    23.09 сайты из прогона отдали такие вместо главной, 15.10 — главные сбора продаж
    («BotBlocker security plugin», «Checking your connection», «Checking…»)."""

    async def stub(self: PageFetcher, host: str) -> FetchedPage:
        return FetchedPage(
            url=f"https://{host}/", kind=PageKind.HOME, html=page("", "").replace("Главная", title)
        )

    monkeypatch.setattr(PageFetcher, "home", stub)
    signals = await check_home(None, "closed.test")  # type: ignore[arg-type]
    assert (signals.reached, signals.text) == (False, "")


async def test_imperva_block_page_is_a_closed_home() -> None:
    """Страница блокировки Imperva с кодом 200 — закрытая главная, а не её текст: 20.10.2026
    судья сегмента продаж читал «Pardon Our Interruption» как главную сайта."""
    async with httpx.AsyncClient(transport=answering(IMPERVA_BLOCK)) as client:
        signals = await check_home(client, "shop.example.com")

    assert (signals.reached, signals.error, signals.text) == (
        False,
        "заглушка защиты: 'Pardon Our Interruption'",
        "",
    )


async def test_the_word_pardon_alone_is_not_a_stub() -> None:
    """Маркер — фраза защиты целиком: статья о помиловании, «Pardon our dust» и передача
    «Pardon the Interruption» — главная сайта, а не заглушка."""
    async with httpx.AsyncClient(transport=answering(PARDON_ARTICLE)) as client:
        signals = await check_home(client, "law.example.com")

    assert (signals.reached, signals.error) == (True, "")
    assert signals.title == "Presidential Pardon: How Clemency Works | Law Notes"


@pytest.mark.parametrize(
    ("status", "html", "title"),
    [
        (
            200,
            "<html><head><title>Just a moment...</title></head><body></body></html>",
            "Just a moment...",
        ),
        (
            403,
            "<html><head><title>Just a moment...</title></head><body></body></html>",
            "Just a moment...",
        ),
        (
            202,
            "<html><head><script>window.gokuProps = {};</script>"
            "<script src='https://x.token.awswaf.com/x/challenge.js'></script></head><body></body></html>",
            "",
        ),
    ],
    ids=["Cloudflare 200", "Cloudflare 403", "AWS WAF 202"],
)
async def test_challenge_the_walk_recognised_is_still_a_protection_stub(
    status: int, html: str, title: str
) -> None:
    """Страницу проверки «вы не робот» обход узнаёт сам (`pages.is_challenge`) и главной
    её не отдаёт — для разбора главной это та же заглушка защиты, со своим заголовком."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, html=html, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        signals = await check_home(client, "closed.example.test")

    assert (signals.reached, signals.error) == (False, f"заглушка защиты: {title!r}")


async def test_the_home_is_asked_in_the_given_language_and_as_before_without_it() -> None:
    """`check_home` передаёт язык загрузчику: с ним главная просится на нём — так её просит судья
    сегмента продаж, на языке писем прогона; без него — с прежним английским заголовком, как у
    доноров, дверей и досудов."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["Accept-Language"])
        return httpx.Response(200, html=page("<p>Γεωργικά μηχανήματα</p>"), request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        greek = await check_home(client, "agro-sample.gr", language="el")
        plain = await check_home(client, "agro-sample.gr")

    assert asked == ["el,en;q=0.9", "en-US,en;q=0.9"]
    assert (greek.reached, plain.reached) == (True, True)


#: Главная с кодом, стилями, меню, вектором и повтором абзаца — образец судьи сегмента продаж
#: (eval v3 с текстом главной, 20.10.2026).
LAW_FIRM = """<html lang="ru"><head><title>Юрист Пример — юридические услуги</title>
<meta name="description" content="Ведём дела компаний"><script>var x = 1;</script>
<style>.a{color:red}</style></head><body><header>Юрист Пример · +000 00 00</header>
<nav><a href="/">Главная</a><a href="/uslugi">Услуги</a></nav>
<main><h1>Юридические услуги для бизнеса</h1><p>Договоры, споры и регистрация компаний.</p>
<p>Договоры, споры и регистрация компаний.</p><svg><text>logo</text></svg></main></body></html>"""


def test_visible_text_drops_code_menus_and_repeats() -> None:
    """Видимый текст — тело без кода, стилей, вектора и меню, блоки через « · », повтор
    абзаца подряд — один раз."""
    assert visible_text(LAW_FIRM) == (
        "Юрист Пример · +000 00 00 · Юридические услуги для бизнеса · "
        "Договоры, споры и регистрация компаний."
    )


def test_visible_text_keeps_a_word_whole_across_inline_tags() -> None:
    """Строчный тег посреди слова слово не рвёт — как у браузера: пустой тег внутри слова,
    выделенная первая буква. Пробел — тот, что есть в HTML; абзацы и перенос строки по-прежнему
    разделены (проверка на проде 22.10.2026: «ком пания» в тексте главной)."""
    html = page(
        "<p>Наша ком<strong></strong>пания оказывает <strong>экспедиторские услуги.</strong></p>"
        "<p><b>Г</b>рузоперевозки по <em>всей стране</em><br>Звоните</p>"
    )

    assert visible_text(html) == (
        "Наша компания оказывает экспедиторские услуги. · Грузоперевозки по всей стране · Звоните"
    )


def test_home_text_travels_apart_from_record_and_arbiter() -> None:
    """Текст главной едет в сигналах, но ни в запись на домен, ни арбитру доноров не идёт;
    меню, снятое до вычистки дерева, на месте."""
    signals = read_home(LAW_FIRM)

    assert signals.text == visible_text(LAW_FIRM)
    assert signals.nav == ("Главная", "Услуги")
    assert "text" not in signals.as_dict()
    assert "Договоры, споры" not in signals.as_text()


def test_home_text_does_not_hide_shop_marks() -> None:
    """Текст снимается последним: разметка товара в скрипте по-прежнему признак магазина."""
    html = page(
        "<p>Кофе и кофемашины с доставкой по всей стране.</p>",
        '<script type="application/ld+json">{"@type": "Product", "sku": "A1"}</script>',
    )
    signals = read_home(html)

    assert signals.shop == ("schema:Product",)
    assert signals.text == "Кофе и кофемашины с доставкой по всей стране."


def test_home_text_is_capped() -> None:
    """Потолок — против аномальной страницы: текст не длиннее `MAX_HOME_TEXT`."""
    html = page("".join(f"<p>Абзац номер {n} о садоводстве.</p>" for n in range(2000)))

    assert len(read_home(html).text) == MAX_HOME_TEXT


def test_index_home_takes_root_and_page_titles() -> None:

    class Provider:
        spent = 0.0

        async def search(
            self, keywords: list[str], country: str, **_: object
        ) -> dict[str, list[SerpResult]]:
            self.spent += 0.01
            return {
                "site:shop.test": [
                    SerpResult(1, "https://shop.test/cctv", "CCTV, harga murah"),
                    SerpResult(2, "https://shop.test/", "Shop Test", "Toko online"),
                    SerpResult(3, "https://shop.test/hp", "Beli Handphone"),
                ]
            }

    homes, cost = asyncio.run(index_homes(Provider(), ["shop.test", "none.test"]))  # type: ignore[arg-type]
    home = homes["shop.test"]
    assert home.title == "Shop Test", "корень, а не первая позиция"
    assert home.nav == ("CCTV, harga murah", "Beli Handphone")
    assert home.via == "index"
    assert "none.test" not in homes
    assert cost == pytest.approx(0.01)


@pytest.mark.parametrize("label", ["Giỏ hàng", "Keranjang (2)", "Cart", "Warenkorb 0"])
def test_cart_word_on_a_button_is_a_shop_mark(label: str) -> None:
    """Корзина, нарисованная скриптом: ссылки нет, есть кнопка со словом."""
    assert "cart:слово" in read_home(page(f"<button>{label}</button>")).shop


def test_cart_word_inside_a_sentence_is_not_a_mark() -> None:
    """«Корзина потребителя подорожала» — статья, а не магазин."""
    html = page('<a href="/news/1">Корзина потребителя подорожала на 5%</a>')
    assert read_home(html).shop == ()


@pytest.mark.parametrize(
    "text",
    [
        "Заголовок главной: BotBlocker security plugin",
        "Заголовок в выдаче: Международная логистика\nЗаголовок главной: Checking your connection",
        "Заголовок главной: Проверка, человек ли вы",
        "Доступ запрещён",
        "Checking…",
        "Подождите...",
        "403",
        "请稍候…",
        "DDoS protection by Cloudflare",
    ],
)
def test_a_protection_stub_is_a_denial(text: str) -> None:
    """Фраза защиты — вхождением, в любой строке; слово ожидания — строкой целиком."""
    assert looks_denied(text)


def test_line_labels_are_the_callers_business() -> None:
    """Подписи строк функция не знает (ревью #399): иначе «Сервис: Проверка» в заголовке
    выдачи стал бы заглушкой. Текст с подписями вызывающий проверяет по строкам — словами."""
    assert looks_denied("Checking…")
    assert not looks_denied("Заголовок главной: Checking…")


@pytest.mark.parametrize(
    "text",
    [
        "Заголовок главной: Checking account for small business",
        "Описание в выдаче: Склад, загрузка и выгрузка фур в Алматы, ул. Примерная 403",
        "Описание главной: Звоните +7 (000) 403-00-00",
        "Заголовок в выдаче: Грузоперевозки от 403 тг/кг",
        "Заголовок главной: Проверка контрагентов по БИН",
        "Заголовок главной: Loading docks and warehouse rental",
        "Меню главной: Главная · Загрузка · Контакты",
        "Заголовок в выдаче: Cloud hosting with DDoS protection",
        "Описание главной: Хостинг с защитой DDoS-Guard",
        "Anti-DDoS protection for game servers",
        "DDoS protection by our engineers for every server plan",
        "Der Laden am Markt",
        "Сервис: Проверка",
    ],
)
def test_a_real_site_text_with_stub_words_is_not_a_denial(text: str) -> None:
    """Слово ожидания или «403» внутри текста — не заглушка: до 15.10.2026 голое «403»
    отдавало человеку сайт с таким адресом, телефоном или ценой мимо судьи. «DDoS protection»
    и «DDoS-Guard» в описании — вся ниша хостинга (ревью #399), не заглушка."""
    assert not looks_denied(text)
