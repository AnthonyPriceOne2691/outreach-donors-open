"""Подстановки и сборка письма из зон.

Здесь письмо превращается из шаблона в текст, который увидит человек.
Уникализация живёт отдельно (`rewrite.py`): она работает уже с готовыми
зонами, потому что вступление под контент донора нельзя написать, не зная
имени сайта.

**Незаполненное обязательное значение не молчит.** Подставить пустоту
на место имени отправителя значило бы собрать письмо, которое выглядит
готовым и подписано никем. Вместо этого в текст встаёт громкая метка,
а `missing()` называет недостающее — по нему отправка и отказывает.

Физический адрес и ссылка отписки обязательными были, пока в письме стоял
юридический блок. Юридические требования сняты 23.09.2026, блока в шаблонах
больше нет. Адрес вернулся строкой подписи —
решение Anthony 11.10.2026: он снова обязателен, и пустой `OUTREACH_POSTAL_ADDRESS`
держит отправку так же, как имя. Ссылка отписки — только заголовком письма, и она
снова обязательна (сверка ТЗ 12.10.2026, `okf/unsubscribe.md`): без неё письмо
доноров и рекламодателей не уходит (`unsubscribe.refusal`), а `missing_settings`
называет недостающее до сборки и на экране. Подстановка в тексте осталась, и шаблон,
который её использует, получит громкую метку.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from backend.config import outreach as cfg
from backend.features.donors.wording import country_name_en
from backend.features.letters import unsubscribe
from backend.features.letters.template import (
    PLACEHOLDER_RE,
    Template,
    Zone,
    ZoneKind,
)
from backend.shared.net.idn import has_ace, shown_host


class ComposeError(ValueError):
    """Собрать письмо нельзя: не хватает значения для подстановки."""

    #: Повтор задачи это не исправит (`runs/failures.py`).
    permanent = True


#: Значения, без которых письмо не отправляется. Домен донора есть всегда,
#: имя отправителя, его почтовый адрес и ссылка отписки приходят из настроек.
#: Ссылка — заголовком, а не текстом: её отсутствие держит отправка, а не метка.
REQUIRED_VALUES = ("sender_name", "postal_address", "unsubscribe_url")

#: Как выглядит незаполненное обязательное значение в предпросмотре.
#: Заглавными и по-русски — чтобы его нельзя было не заметить в письме,
#: написанном строчными и по-английски.
_UNSET = "«{title}»"

_UNSET_TITLES = {
    "sender_name": "ИМЯ ОТПРАВИТЕЛЯ НЕ ЗАДАНО",
    "postal_address": "ФИЗИЧЕСКИЙ АДРЕС НЕ ЗАДАН",
    "unsubscribe_url": "АДРЕС ОТПИСКИ НЕ ЗАДАН",
    "donor_host": "ПЛОЩАДКА ССЫЛКИ НЕ ЗАДАНА",
    "page_url": "СТРАНИЦА ССЫЛКИ НЕ ЗАДАНА",
    "anchor": "АНКОР ССЫЛКИ НЕ ЗАДАН",
    "donor_country": "СТРАНА АУДИТОРИИ НЕ ЗАДАНА",
}

#: Необязательные фразы: пустая — фразы в письме нет, и это не дыра.
#: Подставляются как есть, без обрезки: хвостовой пробел — часть фразы.
#: Обрезка его съедала, и оффер склеивал предложения («…the United
#: States.I buy placements…», первое письмо Этапа 2, 07.10.2026), а пустая
#: фраза становилась меткой «НЕ ЗАДАНО» прямо в тексте письма.
OPTIONAL_VALUES = frozenset({"donor_audience"})

#: Метка пустого значения без своего названия: `_substitute` пишет имя
#: подстановки заглавными. Отправлять её так же нельзя, а проверка до
#: 07.10.2026 знала только названия из `_UNSET_TITLES` и такую пропускала.
_ANY_UNSET_RE = re.compile(r"«([A-Z0-9_]+ НЕ ЗАДАНО)»")

#: Подстановки найденной ссылки. Есть только у письма рекламодателю.
LINK_VALUES = ("donor_host", "page_url", "anchor")

#: Подстановки с именем сайта (у доноров и рекламодателей — `host`, `donor_host`, `example_host`,
#: у продаж — `site`). В базе имя в ASCII, а домен IDN там — `xn--…`: 18.11.2026 все письма
#: продаж лидам с кириллическим доменом ушли с ним в теме или тексте. В тексте письма имя —
#: письменностью сайта (`shown_host`); в ссылке и в адресе почты — ASCII, как в базе: по ним
#: переходят и пишут, человеку там читать нечего (`_in_link`). Значения не трогаются — ASCII
#: остаётся у всех, кто их берёт (`values_for`, `sales/letter.values_of`).
HOST_VALUES = frozenset({"host", "donor_host", "example_host", "site"})

#: «Слово» перед подстановкой — до пробела, скобки, кавычки или угловой скобки: так видно, стоит
#: ли она в ссылке (`https://{{host}}/…`, `href="//{{host}}"`) или в адресе (`info@{{host}}`).
_WORD_BEFORE = re.compile(r"""[^\s<>()\[\]"'«»]*\Z""")


def _in_link(text: str, at: int) -> bool:
    """Подстановка на месте `at` — часть ссылки или адреса почты: в её «слове» до неё есть «//»
    (`https://`, `//`) или «@»."""
    word = _WORD_BEFORE.search(text, 0, at)
    before = word.group(0) if word else ""
    return "//" in before or "@" in before


def _shown(text: str, at: int, name: str, value: str) -> str:
    """Значение подстановки `name`, каким оно встаёт на место `at` текста: имя сайта
    (`HOST_VALUES`) в тексте — письменностью сайта (`shown_host`), в ссылке и в адресе почты —
    ASCII, как в базе (`_in_link`); прочие — как есть. Одно правило у подстановки
    (`_substitute`) и у готового текста (`shown_sites`)."""
    if name in HOST_VALUES and not _in_link(text, at):
        return shown_host(value)
    return value


#: Как выглядит пустая ссылка в тексте. Отдельно от настроек: пустую
#: ссылку не лечит подключение почты — её лечит пересборка очереди.
LINK_TITLES = frozenset(_UNSET_TITLES[name] for name in LINK_VALUES)


@dataclass(frozen=True, slots=True)
class FoundLink:
    """Ссылка, под которую пишется письмо рекламодателю.

    Требование — персонализация «под конкретную найденную ссылку — страницу
    и анкор». Все три значения идут в письмо дословно: они стоят только
    в неизменяемых зонах (`template.ADVERTISER`), и модель их не видит.
    """

    donor_host: str
    page_url: str
    anchor: str
    #: Страна аудитории площадки (ISO-2 из гео донора). Пусто — не знаем:
    #: тогда и фразы про аудиторию в письме нет (`values_for`).
    donor_geo: str | None = None


@dataclass(frozen=True, slots=True)
class NicheOffer:
    """Оффер бизнесу ниши из выдачи (`crawl/niche.py`): ссылки, которую «мы
    видели», нет — есть пример нашей площадки и тема, по которой бизнес нашёлся.

    Все три значения стоят в неизменяемой зоне (`template.NICHE`).
    """

    example_host: str
    #: Тема: ключи, по которым бизнес нашёлся в выдаче прогона.
    niche: str
    #: Страна аудитории (ISO-2) — страна прогона. Пусто — фразы про
    #: аудиторию в письме нет.
    donor_geo: str | None = None


@dataclass(frozen=True, slots=True)
class Rendered:
    """Шаблон с подставленными значениями, ещё без уникализации."""

    subject: str
    zones: tuple[Zone, ...]

    @property
    def body(self) -> str:
        return "\n\n".join(z.text for z in self.zones)

    def rewritable(self) -> tuple[Zone, ...]:
        return tuple(z for z in self.zones if z.kind is ZoneKind.REWRITE)


@dataclass(frozen=True, slots=True)
class Letter:
    """Готовое письмо и то, чем оно отличается от шаблона."""

    subject: str
    body: str
    #: Текст того же письма без уникализации — против него меряется отличие.
    plain_body: str


#: Номер донора для проверки настроек: сама ссылка при этом никуда
#: не ведёт, и это не важно — проверяется, собирается ли она вообще.
_PROBE_DOMAIN_ID = 0


def values_for(
    *,
    host: str,
    domain_id: int | None = None,
    link: FoundLink | None = None,
    niche: NicheOffer | None = None,
) -> dict[str, str]:
    """Значения подстановок.

    **Ящика здесь нет намеренно.** Письмо подписано именем человека, а
    ящик выбирается в момент отправки из тех, что сегодня ещё могут
    писать. Подставь мы ящик в текст — очередь пришлось бы нарезать
    по отправителям, и вставший ящик блокировал бы свою часть очереди
    вместо того, чтобы отдать работу остальным.

    **Ссылка отписки у каждого донора своя** — в ней подписанная метка,
    по которой страница узнаёт, кого отписывать. Без номера донора
    (предпросмотр шаблона) ссылки нет — предпросмотр не письмо, его
    не отправляют; письмо донору без ссылки отправка не пропустит.

    **Найденная ссылка — только у письма рекламодателю.** Письмо донору
    её не знает, и `{{anchor}}` в нём — опечатка, а не пустота: без
    `link` подстановки нет вовсе, и сборка скажет «значения нет».
    """
    values = {
        "host": host,
        "sender_name": cfg.SENDER_NAME,
        "postal_address": cfg.POSTAL_ADDRESS,
        "unsubscribe_url": unsubscribe.url_for(domain_id),
    }
    if link is not None:
        country = country_name_en(link.donor_geo)
        values |= {
            "donor_host": link.donor_host,
            "page_url": link.page_url,
            "anchor": link.anchor,
            # Страна аудитории — из гео донора-площадки: у рекламодателя прогона
            # нет, а оффер без страны звучал «куда-то». Фраза целиком, чтобы при
            # неизвестном гео в письме не оставалось дыры (решение Anthony 04.10).
            "donor_country": country,
            "donor_audience": _audience(country),
        }
    if niche is not None:
        # Бизнес ниши: вместо найденной ссылки — пример площадки и тема.
        country = country_name_en(niche.donor_geo)
        values |= {
            "example_host": niche.example_host,
            "niche": niche.niche,
            "donor_country": country,
            "donor_audience": _audience(country),
        }
    return values


def _audience(country: str) -> str:
    """Фраза про аудиторию целиком — без дыры в тексте, когда страна неизвестна."""
    return f"Its readers are mostly in {country}. " if country else ""


def missing(values: dict[str, str]) -> list[str]:
    """Обязательные значения, которых нет. Пусто — письмо можно отправлять."""
    return [name for name in REQUIRED_VALUES if not values.get(name, "").strip()]


#: Настройка, из которой берётся каждое обязательное значение. Нужна ровно
#: для сообщений: «не заполнено sender_name» отправляет искать по коду,
#: «не заполнено OUTREACH_SENDER_NAME» — в окружение.
SETTING_NAMES = {
    "sender_name": "OUTREACH_SENDER_NAME",
    "postal_address": "OUTREACH_POSTAL_ADDRESS",
    "unsubscribe_url": "OUTREACH_UNSUBSCRIBE_URL",
}


def missing_settings() -> list[str]:
    """Незаполненные обязательные настройки письма, по именам в окружении.

    Ссылка отписки собирается из двух настроек сразу, и названа будет та,
    которой не хватает: «не заполнено OUTREACH_UNSUBSCRIBE_URL» при живом
    адресе и пустом секрете отправило бы искать не там.
    """
    values = values_for(host="", domain_id=_PROBE_DOMAIN_ID)
    return [
        unsubscribe.missing_setting() if name == "unsubscribe_url" else SETTING_NAMES[name]
        for name in missing(values)
    ]


def _substitute(text: str, values: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise ComposeError(
                f"В шаблоне подстановка {{{{{name}}}}}, а значения для неё нет. "
                "Либо опечатка в шаблоне, либо значение надо добавить в values_for()"
            )
        if name in OPTIONAL_VALUES:
            return values[name]
        value = values[name].strip()
        if value:
            return _shown(text, match.start(), name, value)
        return _UNSET.format(title=_UNSET_TITLES.get(name, f"{name.upper()} НЕ ЗАДАНО"))

    return PLACEHOLDER_RE.sub(replace, text)


def shown_sites(text: str, values: Mapping[str, str]) -> str:
    """Имена сайтов в уже собранном тексте — тем же правилом, что у подстановки (`_shown`): в
    тексте — письменностью сайта, в ссылке и в адресе почты — ASCII.

    Нужно тексту, который собран до 18.11.2026 и хранится: тогда `{{site}}` вставал в ASCII и в
    тексте, а добивки продаж уходят текстом, сохранённым при сборке первого письма
    (`sales/followup_texts.py`). Раскодируется только точное значение подстановки с именем сайта
    (`HOST_VALUES`), у которого есть метка `xn--`, и только целым именем, а не куском чужой метки;
    прочий `xn--…` в тексте — как есть: что это имя сайта, знает только подстановка. Повтор
    ничего не меняет: в тексте имя уже раскодировано, в ссылке и в адресе — снова ASCII."""
    names = {value.strip(): name for name, value in values.items() if name in HOST_VALUES}
    sites = sorted((site for site in names if has_ace(site)), key=len, reverse=True)
    if not sites:
        return text
    # Целым именем: буква, цифра, «_» или «-» рядом — это кусок чужой метки (`…-shop.example`);
    # точка рядом — можно: `www.` перед именем и точка в конце фразы.
    choices = "|".join(map(re.escape, sites))
    found = re.compile(rf"(?<![\w-])(?:{choices})(?![\w-])")
    return found.sub(lambda match: _shown(text, match.start(), names[match[0]], match[0]), text)


def unset_in(text: str) -> list[str]:
    """Незаполненные обязательные значения, оставшиеся в готовом письме.

    Проверяется текст, а не настройки: отправляем мы текст. Настройку
    могли заполнить после того, как письмо собрали, — и в письме всё
    равно стоит метка.
    """
    known = [title for title in _UNSET_TITLES.values() if _UNSET.format(title=title) in text]
    other = [title for title in dict.fromkeys(_ANY_UNSET_RE.findall(text)) if title not in known]
    return known + other


def unset_reason(unset: list[str]) -> str:
    """Отказ отправке словами для экрана: что не задано и чем это лечится."""
    names = ", ".join(title.split(" НЕ ЗАДАН")[0].lower() for title in unset)
    if LINK_TITLES & set(unset):
        # Пустую ссылку подключение почты не лечит: у рекламодателя
        # не нашлось, под что писать, и письмо собирается заново.
        cure = "письмо стоит убрать и собрать очередь заново"
    elif _UNSET_TITLES["donor_country"] in unset:
        cure = (
            "у площадки неизвестна страна аудитории: поправьте письмо или возьмите в шаблоне "
            "{{donor_audience}} — эта фраза без страны пропадает"
        )
    else:
        cure = "настраивается при подключении почты, после него очередь собирается заново"
    return f"не задано {names} — {cure}"


def render(template: Template, values: dict[str, str]) -> Rendered:
    """Подставить значения во все зоны и в тему."""
    return Rendered(
        subject=_substitute(template.subject, values),
        zones=tuple(
            Zone(name=z.name, kind=z.kind, text=_substitute(z.text, values)) for z in template.zones
        ),
    )


def assemble(rendered: Rendered, rewrites: dict[str, str]) -> Letter:
    """Собрать письмо, подменив переписанные зоны.

    Зона, которой в `rewrites` нет, остаётся шаблонной — это законный
    исход: модель могла отказать, а подбор под коридор — не принять её
    переписанный текст (`selection.py`). Письмо шаблонным текстом лучше,
    чем письмо без абзаца.
    """
    parts = [
        rewrites.get(z.name, z.text).strip() if z.kind is ZoneKind.REWRITE else z.text
        for z in rendered.zones
    ]
    return Letter(
        subject=rendered.subject,
        body="\n\n".join(parts),
        plain_body=rendered.body,
    )
