"""Чем был ответ: человеком, автоответчиком, отказом доставки, отпиской.

От этого зависит, останавливать ли цепочку, и обе ошибки стоят дорого
в разные стороны.

**Автоответчик, принятый за ответ, обрывает цепочку ни на чём.**
«Я в отпуске до понедельника» не значит «мне неинтересно», а добивки
после него не уйдут — и половина цепочек умрёт молча.

**Ответ, принятый за служебное письмо, теряет цену молча.** Цену модель
разбирает только у ответов людей; автоответ и отписка человека не ждут,
отказ доставки хоронит адрес, отписка кладёт его в стоп-лист. Эта
ошибка дороже обратной: служебное письмо, принятое за живое, уходит
модели, цены в нём нет, и ответ ждёт человека — минута разбора.
Поэтому **живой ответ важнее**: признак, который встречается и в живом
ответе, служебным письмо не делает.

Отсюда три правила, которых нет в очевидном «ищем слова»:

* **отказ доставки по тексту — только у писем почты.** «550» в живом
  ответе — цена, «does not exist» — про страницу. Код и формулировку
  сервера смотрим только у письма, которое написала почта: от
  mailer-daemon, отчётом о доставке, с пустым обратным путём. Строгость
  здесь ничего не стоит: настоящий отказ платформа ловит на своём
  обратном адресе и сообщает событием доставки, сюда он почти не доходит;
* **фразы, а не слова** (`phrases`). «Vacation» пишет о себе тревел-блог,
  а «не пишите статьи про казино» — условие публикации;
* **сумма с валютой важнее фразы без служебных заголовков.** «I'm out of
  the office until Monday, but the price is $100» — живой ответ: его
  написал человек, и цену в нём надо разобрать. Автомат, подписавший
  письмо заголовками, фразой не перевешивается: его подпись — факт,
  а не слово.

**Письмо с адреса робота** (noreply, почтовая служба — `robots`) без суммы
и без файла — автоответчик: уведомление службы о настройках или «заявка
принята» не ответ человека, и добивки по нему не обрываются (проверка прода
10.10.2026: уведомление с `…-noreply@` стояло «ответом человека»). Сумма или
файл перевешивают адрес, как фразу: прайс от робота тикет-системы — цена
донора, и её разбирает модель.

**Подтверждение заявки системой поддержки** — автоответчик, с какого бы
адреса оно ни пришло: служба пишет и с `support@`, а не только с noreply
(проверка прода 06–09.11.2026: подтверждения служб поддержки с `support@`
стояли ответом человека и ждали его на экране, добивки по ним оборвались). Нужны
оба признака сразу — фраза о приёме обращения (`ticket_phrases.TICKET_RECEIPT`) и
номер заявки в теме или тексте (`ticket_phrases.TICKET_NUMBER_RE`): «письмо получили,
передал коллеге» пишет и человек, а в заявку с номером отвечает и живой
сотрудник. Содержательное дополнение или номер заказа в подписи исключают
подтверждение. Сумма и файл перевешивают, как у робота.

**Служба обещает ответить позже** — автоответчик и без номера заявки (проверка прода
25.11.2026: среди ответов рекламодателей, ждавших человека, — подтверждения служб
поддержки без номера, оценка чата и письмо из одной точки). Нужны обещание ответить в срок
(глагол и срок одной фразой, `ticket_phrases.ANSWER_LATER_RE`) и фраза о приёме обращения
или лицо службы («our support team», `SERVICE_TEAM`) в той же фразе, что и срок, — только
в коротком письме (`PROMISE_MAX_CHARS`) и без первого лица единственного числа («I», «ich»,
«я»): служба о себе говорит «мы». Каждый признак по отдельности пишет и человек: «служба поддержки
ответит вам», «наша команда посмотрит на следующей неделе», «we have opened a request with
our procurement department» (ревью продаж 25.11.2026). **Оценка разговора** («Rate your
conversation») — в письме из одной строки, **письмо из знаков препинания** — «.» (эмодзи и
пустое тело — ответ). Сумма и файл перевешивают все три: живой сотрудник поддержки,
назвавший цену, — ответ.

Правила лежат списком и разбираются по порядку, а не цепочкой `if`:
список видно целиком, и переставить в нём строку — значит изменить
правило осознанно. Каждое правило называет себя, и название попадает
в отчёт: по нему видно, чем именно мы отличаем одно от другого, и какая
доля писем не подошла ни под одно.

**Смотрим на то, что написал человек, а не на письмо целиком.**
В цитате лежит наше собственное письмо — поиск по всему тексту находил
бы в нём наши же слова и приписывал их донору.

**Почему автоответ — лежит у ответа** (`Verdict.reason` → `replies.kind_reason`, 27.11.2026).
Заголовков письма в базе нет, и спорный автоответ (ответ продаж: по тексту — человек, по
подписи автомата — нет) проверить было нечем. Причина — название правила, а у подписи автомата
ещё и заголовок с его значением из нашего же списка (`Precedence: bulk`): только наши слова,
ни строки из письма и ни адреса.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from backend.features.core.domain import ReplyKind
from backend.features.replies import phrases, robots, ticket_phrases
from backend.features.replies.inbound import Incoming
from backend.features.replies.money import amounts_in
from backend.features.replies.quoting import written_by_hand


@dataclass(frozen=True, slots=True)
class Verdict:
    """Чем был ответ и по какому признаку мы это решили."""

    kind: ReplyKind
    #: Название сработавшего правила. Пусто — не сработало ни одно,
    #: и письмо считается написанным человеком.
    rule: str | None = None
    #: Чем именно подписал письмо автомат: заголовок и значение из `_MACHINE_SIGNS`
    #: («Precedence: bulk»). Пусто у остальных правил — им хватает названия.
    sign: str | None = None

    @property
    def reason(self) -> str | None:
        """Почему ответ — автоответ, словами для экрана (`replies.kind_reason`): правило и
        подпись автомата. У других видов пусто: их значок причины не спрашивает."""
        if self.kind is not ReplyKind.AUTO_REPLY or self.rule is None:
            return None
        return f"{self.rule} ({self.sign})" if self.sign else self.rule

    @property
    def guessed(self) -> bool:
        """Решено по умолчанию, а не по признаку.

        Отдельное число в отчёте: доля «не знаю» у ступени, которая ничего
        не отсеивает, — единственный способ заметить, что она сломалась.
        """
        return self.rule is None


_Check = Callable[[Incoming, str], bool]

#: Имя правила «мёртвый ящик»: по нему приём ищет в автоответе новый
#: адрес донора (`redirect`) — строка в двух местах разошлась бы молча.
DEAD_MAILBOX = "мёртвый ящик"
#: Имя правила подписи автомата: у него причина называет и сам заголовок (`Verdict.sign`).
BY_HEADERS = "автоответчик по заголовкам"

#: Чем автомат подписывает своё письмо: заголовок и значения, из которых
#: хватит любого. Пустая строка — хватит самого заголовка.
_MACHINE_SIGNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Auto-Submitted", ("auto-generated", "auto-replied", "auto-notified")),
    ("Precedence", ("auto_reply", "bulk", "junk")),
    ("X-Autoreply", ("",)),
    ("X-Autorespond", ("",)),
)

#: Адрес сайта в теме: «vacationguide.example». Последняя часть — буквы,
#: чтобы «5.1.1» и «e.g.» адресом не считались.
_HOST = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}\b")
#: Граница фразы: после точки, восклицательного или вопросительного знака — или перевод строки.
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _header_says(incoming: Incoming, name: str, *values: str) -> bool:
    got = incoming.header(name).strip().lower()
    return bool(got) and any(v in got for v in values)


def _has_header(incoming: Incoming, name: str) -> bool:
    return bool(incoming.header(name).strip())


def _content_type(incoming: Incoming) -> str:
    """Тип письма без кавычек и пробелов: `report-type="delivery-status"`
    пишут и так, и подстрока без кавычек его не находила."""
    return re.sub(r"[\s\"']", "", incoming.header("Content-Type")).lower()


def _subject(incoming: Incoming) -> str:
    """Тема без адресов сайтов.

    Тема ответа — наша тема с «Re:» спереди, а в нашей теме стоит адрес
    донора: «Guest article on vacationguide.example». Без этой чистки домен
    тревел-блога делал автоответом каждый ответ с него.
    """
    return _HOST.sub(" ", incoming.subject or "")


def _machine_sign(incoming: Incoming) -> str | None:
    """Чем подписал письмо автомат — заголовок и значение из нашего списка («Precedence: bulk»;
    у заголовка, которому хватает самого себя, — одно имя). Не подписал — `None`."""
    for name, values in _MACHINE_SIGNS:
        for value in values:
            if _header_says(incoming, name, value):
                return f"{name}: {value}" if value else name
    return None


def _signed_by_machine(incoming: Incoming, _body: str = "") -> bool:
    """Письмо подписал автомат: заголовки, которых живое письмо не несёт."""
    return _machine_sign(incoming) is not None


def _from_mail_system(incoming: Incoming) -> bool:
    """Письмо написала почта, а не человек.

    Пустой обратный путь сюда, а не в отказ по заголовкам: с ним же уходят
    и автоответы — отпускной ответ по Sieve отправляется именно так, — и
    отпуск, принятый за отказ, хоронил бы живой адрес.
    """
    return (
        robots.mail_system(incoming.from_email)
        or _content_type(incoming).startswith("multipart/report")
        or incoming.header("Return-Path").strip() == "<>"
    )


def _bounce_by_headers(incoming: Incoming, _body: str) -> bool:
    """Отчёт о доставке или список не доставленных — это пишет только почта."""
    return _has_header(incoming, "X-Failed-Recipients") or (
        "report-type=delivery-status" in _content_type(incoming)
    )


def _bounce_by_text(incoming: Incoming, body: str) -> bool:
    return _from_mail_system(incoming) and bool(phrases.BOUNCE_TEXT_RE.search(body))


def _robot_sender(incoming: Incoming) -> bool:
    """Отправитель сам говорит, что он робот: обратный адрес noreply или
    просьба Exchange не отвечать ему автоматически — её ставит автоответ,
    чтобы два автоответчика не переписывались до бесконечности."""
    return robots.no_reply(incoming.from_email) or _has_header(incoming, "X-Auto-Response-Suppress")


def _looks_automatic(incoming: Incoming) -> bool:
    """Автоответ по признакам, которых не пишет человек: заголовки
    автомата, отправитель-робот, тема автоответчика."""
    return _signed_by_machine(incoming) or _robot_sender(incoming) or _auto_subject(incoming)


def _unread_here(incoming: Incoming, body: str) -> bool:
    """«Ящик не читается» — но не от робота noreply: он говорит о себе,
    а адрес, которому мы писали, жив — по нему уже завели заявку."""
    return not robots.no_reply(incoming.from_email) and bool(phrases.NOT_READ_RE.search(body))


def _dead_mailbox(incoming: Incoming, body: str) -> bool:
    """Автоответ «ящик больше не читается», «человек ушёл».

    Вид — отказ доставки, потому что нужны его последствия: адрес негоден,
    и открывается следующий адрес донора. Как автоответ такое письмо
    оставляло добивки мёртвому ящику, а другие адреса донора
    не пробовались никогда. Живой ответ сюда не попадает: «больше
    не активна» в нём — про страницу, поэтому смотрим только письма
    автомата.
    """
    return _looks_automatic(incoming) and (
        bool(phrases.NO_LONGER_RE.search(body)) or _unread_here(incoming, body)
    )


def _sent_to_a_list(incoming: Incoming) -> bool:
    """Заголовки рассылки: слово «unsubscribe» в таком письме — её подвал."""
    return _has_header(incoming, "List-Unsubscribe") or _has_header(incoming, "List-Id")


def _without_footer_lines(body: str) -> str:
    return "\n".join(line for line in body.splitlines() if not phrases.FOOTER_LINE_RE.search(line))


def _asks_to_unsubscribe(incoming: Incoming, body: str) -> bool:
    """Просьба больше не писать — фразой, а слово «unsubscribe» — только
    вне подвала рассылки."""
    if phrases.UNSUBSCRIBE_RE.search(body):
        return True
    return not _sent_to_a_list(incoming) and bool(
        phrases.UNSUBSCRIBE_WORD_RE.search(_without_footer_lines(body))
    )


def _auto_subject(incoming: Incoming, _body: str = "") -> bool:
    return bool(phrases.AUTO_SUBJECT_RE.search(_subject(incoming)))


def _absent_in_text(_incoming: Incoming, body: str) -> bool:
    return bool(phrases.ABSENCE_RE.search(body))


def _ticket_receipt(incoming: Incoming, body: str) -> bool:
    """Подтверждение заявки: фраза о приёме обращения и номер заявки — в теме или в тексте.

    Файл перевешивает: прайс приходит и в заявку, и его разбирает модель."""
    return (
        not incoming.has_price_file
        and ticket_phrases.numbered_receipt(_subject(incoming), body)
        and _receipt_context(body)
    )


def _receipt_context(body: str) -> bool:
    """Сумму по-прежнему разбирает более раннее правило с собственной причиной."""
    return bool(amounts_in(body)) or ticket_phrases.receipt_only(body)


#: Длиннее — уже не подтверждение службы, а деловое письмо: обещание ответить в нём — часть
#: дела. Подтверждения с прода 25.11.2026 — заметно короче этого.
PROMISE_MAX_CHARS = 800
#: Оценка разговора приходит одной строкой.
RATING_MAX_CHARS = 200


def _flat_length(body: str) -> int:
    return len(" ".join(body.split()))


def _service_promise(incoming: Incoming, body: str) -> bool:
    """Служба обещает ответить в срок — вместе с фразой о приёме обращения или лицом службы в
    той же фразе. Только в коротком письме без файла и без «я»: первое лицо — человек."""
    if incoming.has_price_file or _flat_length(body) > PROMISE_MAX_CHARS:
        return False
    if ticket_phrases.personal_context(body):
        return False
    if ticket_phrases.TICKET_RECEIPT_RE.search(body) and ticket_phrases.ANSWER_LATER_RE.search(
        body
    ):
        return _receipt_context(body)
    # Лицо службы и срок — одной фразой: «Our support team uses a similar tool. We'll get back to
    # you within 2 weeks» — интерес человека, а не подтверждение (ревью продаж 25.11.2026).
    return any(
        ticket_phrases.SERVICE_TEAM_RE.search(sentence)
        and ticket_phrases.ANSWER_LATER_RE.search(sentence)
        for sentence in _SENTENCE.split(body)
    )


def _support_notice(incoming: Incoming, body: str, pattern: re.Pattern[str]) -> bool:
    """Короткое самостоятельное уведомление службы без содержательного дополнения."""
    if incoming.has_price_file or _flat_length(body) > PROMISE_MAX_CHARS:
        return False
    text = body.strip()
    if pattern is ticket_phrases.SUPPORT_SURVEY_RE:
        text = ticket_phrases.SURVEY_LINK_RE.sub("", text)
    return pattern.fullmatch(text.rstrip(".!? \t\r\n")) is not None


def _support_receipt(incoming: Incoming, body: str) -> bool:
    return _support_notice(incoming, body, ticket_phrases.SUPPORT_RECEIPT_RE)


def _support_delay(incoming: Incoming, body: str) -> bool:
    return _support_notice(incoming, body, ticket_phrases.SUPPORT_DELAY_RE)


def _support_survey(incoming: Incoming, body: str) -> bool:
    return _support_notice(incoming, body, ticket_phrases.SUPPORT_SURVEY_RE)


def _chat_rating(incoming: Incoming, body: str) -> bool:
    """Оценка разговора в чате поддержки — письмо из одной строки."""
    return (
        not incoming.has_price_file
        and _flat_length(body) <= RATING_MAX_CHARS
        and ticket_phrases.standalone_rating(body)
    )


def _only_punctuation(incoming: Incoming, body: str) -> bool:
    """Письмо из одних знаков препинания — «.» из чата поддержки, а не ответ. Эмодзи — ответ
    («👍» — да), пустое тело — тоже: ответ бывает написан в теме (ревью продаж 25.11.2026)."""
    text = body.strip()
    return (
        bool(text)
        and not incoming.has_price_file
        and all(unicodedata.category(char)[0] in "PZC" for char in text)
        and any(unicodedata.category(char)[0] == "P" for char in text)
    )


#: Слова служебного письма — то, что сумма в тексте перевешивает (`_sum_outweighs_phrase`).
_SERVICE_PHRASES: tuple[_Check, ...] = (
    _asks_to_unsubscribe,
    _auto_subject,
    _absent_in_text,
    _ticket_receipt,
    _service_promise,
    _support_receipt,
    _support_delay,
    _support_survey,
    _chat_rating,
)


def _service_phrase(incoming: Incoming, body: str) -> bool:
    return any(check(incoming, body) for check in _SERVICE_PHRASES)


def _weak_sign(incoming: Incoming, body: str) -> bool:
    """Признак служебного письма, который сумма перевешивает: фраза или адрес робота."""
    return _service_phrase(incoming, body) or robots.robot(incoming.from_email)


def _sum_outweighs_phrase(incoming: Incoming, body: str) -> bool:
    """Фраза автоответчика или отписки — или адрес робота — рядом с суммой
    в валюте: живой ответ.

    «Я в отпуске до понедельника, но цена — $100»: цену назвал человек,
    и отдать её модели дешевле, чем потерять. Автоответ с прайсом тоже
    бывает — и цена в нём тоже цена донора. Письмо с подписью автомата
    фразой не перевешивается: заголовки — факт, а не слово.
    """
    return (
        not _signed_by_machine(incoming) and _weak_sign(incoming, body) and bool(amounts_in(body))
    )


def _robot_without_file(incoming: Incoming, _body: str) -> bool:
    """Письмо с адреса робота без файла: уведомление службы, а не ответ.

    Сумму в нём проверило правило выше; файл — прайс, который приходит файлом
    чаще, чем текстом, и его разбирает модель (`inbound.has_price_file`).
    """
    return robots.robot(incoming.from_email) and not incoming.has_price_file


#: Правило: имя, вид ответа и проверка. Порядок и есть договорённость.
#:
#: Отказы доставки первыми: уведомление почты несёт и признаки
#: автоответчика — служебные заголовки у них общие.
#:
#: Мёртвый ящик — сразу за отказами и раньше отписки: «ящик больше
#: не читается, уберите его из списка» — про ящик, а не про донора,
#: и следующий адрес донора надо пробовать, а не закрывать.
#:
#: Сумма в тексте — раньше отписки и автоответчика по тексту и теме:
#: против неё стоят только слова. Против заголовков автомата она не
#: стоит — поэтому проверка сама их исключает.
#:
#: Отписка раньше автоответчика: требование «больше не пишите», присланное
#: автоматом, остаётся требованием, и последствие у него сильнее.
#:
#: Подтверждение заявки — после фраз автоответчика: те узнаются без номера.
#:
#: Адрес робота — последним: всё, что он мог бы перебить, уже решено выше.
RULES: tuple[tuple[str, ReplyKind, _Check], ...] = (
    ("отказ доставки по заголовкам", ReplyKind.BOUNCE, _bounce_by_headers),
    (
        "отказ доставки по теме",
        ReplyKind.BOUNCE,
        lambda inc, _: bool(phrases.BOUNCE_SUBJECT_RE.search(_subject(inc))),
    ),
    ("отказ доставки по тексту письма почты", ReplyKind.BOUNCE, _bounce_by_text),
    (DEAD_MAILBOX, ReplyKind.BOUNCE, _dead_mailbox),
    ("сумма в тексте важнее фразы", ReplyKind.HUMAN, _sum_outweighs_phrase),
    ("отписка в тексте", ReplyKind.UNSUBSCRIBE, _asks_to_unsubscribe),
    (BY_HEADERS, ReplyKind.AUTO_REPLY, _signed_by_machine),
    ("автоответчик по теме", ReplyKind.AUTO_REPLY, _auto_subject),
    ("автоответчик по тексту", ReplyKind.AUTO_REPLY, _absent_in_text),
    ("подтверждение заявки", ReplyKind.AUTO_REPLY, _ticket_receipt),
    ("служба обещает ответить", ReplyKind.AUTO_REPLY, _service_promise),
    ("приём обращения службой поддержки", ReplyKind.AUTO_REPLY, _support_receipt),
    ("задержка обработки обращения", ReplyKind.AUTO_REPLY, _support_delay),
    ("опрос удовлетворённости поддержкой", ReplyKind.AUTO_REPLY, _support_survey),
    ("оценка разговора", ReplyKind.AUTO_REPLY, _chat_rating),
    ("письмо из знаков препинания", ReplyKind.AUTO_REPLY, _only_punctuation),
    ("письмо робота без суммы и файла", ReplyKind.AUTO_REPLY, _robot_without_file),
)


def classify(incoming: Incoming) -> Verdict:
    """Чем был ответ. Ни одно правило не сработало — значит, человек.

    Правила читают тот же текст, что и модель, — начало письма, а не
    двести тысяч знаков: ответ и автоответ пишут сверху, а словари девяти
    языков на письме предельной длины стоили бы секунды внутри вебхука.
    """
    body = written_by_hand(incoming.for_model)
    for name, kind, matches in RULES:
        if matches(incoming, body):
            sign = _machine_sign(incoming) if name == BY_HEADERS else None
            return Verdict(kind=kind, rule=name, sign=sign)
    return Verdict(kind=ReplyKind.HUMAN)


#: Виды, которые останавливают цепочку добивок.
#:
#: Автоответчик не останавливает намеренно: «я в отпуске до понедельника»
#: не значит «мне неинтересно», и оборвать на нём цепочку — потерять
#: донора ни на чём. Отказ доставки останавливает, но по другой причине:
#: писать на несуществующий адрес значит жечь репутацию своего домена.
STOPS_THE_CHAIN = frozenset({ReplyKind.HUMAN, ReplyKind.UNSUBSCRIBE, ReplyKind.BOUNCE})


def stops_chain(kind: ReplyKind) -> bool:
    return kind in STOPS_THE_CHAIN
