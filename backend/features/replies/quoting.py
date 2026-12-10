"""Что в ответе написал человек, а что процитировала почта.

Файл существует из-за одной ловушки, и она дороже, чем кажется.
**В цитате лежит наше собственное письмо** — с вопросом про цену,
со списком ниш и «5–10 articles per month». Правила вида ответа нашли бы
в нём наши же слова и приписали их донору, а модель, получившая письмо
целиком, читает оба текста и отвечает на наш вопрос вместо ответа донора.

**Отрезаем по началу цитаты, а не по её содержимому.** Признаков цитаты
немного, они устойчивы и их видно целиком — список внизу. Угадывать,
какой абзац «похож на наш», значило бы отрезать написанное человеком.

**Шапку цитаты почта пишет на языке отправителя.** Outlook у немца
пишет «Von: / Gesendet: / An: / Betreff:», Gmail у француза — «… a écrit :».
Узнавая только английский и русский, мы отдавали модели наше письмо
как слова донора на шести рынках из восьми.

**Шапка — строка, которую написала почта, а не фраза, с которой она
начинается.** «El precio es 80 USD» начинается так же, как испанская
шапка «El lun, 28 sept 2026 … escribió:», а «De: …» — как французская
шапка Outlook. Поэтому шапка узнаётся по концу («написал:»), а блок
Outlook — по двум строкам-заголовкам подряд, а не по одной.

**Ответ снизу и между строк цитаты — тоже слова человека, если сверху их нет.**
Почта, которая метит цитату «>», метит каждую её строку; строка без «>» под
блоком или между его строками написана человеком. Её берём, кроме подписи после
«-- » (и «--» без пробела — его срезает почта), мобильной приписки и шапки
следующей цитаты. Наше письмо при этом не просачивается: его строки — в блоке «>».
У блока Outlook и черты меток нет — всё ниже них по-прежнему цитата. До проверки
прода 04.12.2026 текст снизу терялся: над цитатой оставалась только шапка
«… писал(а) <дата>:», её мы не узнавали, и модель видела одну эту строку вместо ответа.

Ответил сверху — под цитатой не он: там подвал рассылки («to unsubscribe from this
group…») или дисклеймер сервера с адресом. Взятые как его слова, они дали бы
ложную отписку и чужой адрес в автоответе (пробы стыка с `classify` и `redirect`,
07.12.2026), поэтому при своём тексте сверху берём только его, как прежде.

**Если своего текста нет вовсе, берём текст целиком.** Письмо, из которого
мы вырезали всё, хуже письма с лишней цитатой.
"""

from __future__ import annotations

import re

#: «Написал» на языках рынков — чем кончается шапка цитаты: «… wrote:»,
#: «… a écrit :», «… napisał(a):», «Folgendes geschrieben:».
_WROTE = (
    r"wrote|a\s+écrit|escribió|ha\s+scritto|escreveu|napisał\(-?a\)|napisała|napisał|pisze"
    r"|geschrieben|geschreven|написал\(а\)|написала|написал|пишет"
)
#: Немецкий и нидерландский ставят глагол перед именем: «schrieb Anna Ro <…>:».
_WROTE_BEFORE_NAME = r"schrieb|schreef"
#: Русский Roundcube ставит глагол перед датой: «Anna Ro писал(а) 28.09.2026 10:04:».
#: Из языков рынков так пишет ещё нидерландский («… schreef op <дата>:») — его узнаёт
#: `_WROTE_BEFORE_NAME`.
_WROTE_BEFORE_WHEN = r"писал\(а\)|писала|писал|написал\(а\)|написала|написал"
#: Под строкой — блок «>»: сразу или через пустую строку.
_MARKS_BELOW = r"(?=\n(?:[^\S\n]*\n)?>)"
#: Пробелы и не больше одного переноса строки — внутри угловых скобок адреса.
_BREAK = r"[^\S\n]*(?:\n[^\S\n]*)?"
#: Адрес в угловых скобках: им кончается шапка Gmail по-русски, Яндекса
#: и Mail.ru — там глагола нет вовсе. Перенос строки внутри скобок — та же шапка:
#: Gmail рвёт длинную строку и там — «… Alex <адрес» и «>:» строкой ниже. До
#: проверки прода 10.10.2026 цитата резалась со второй строки (она начинается
#: с «>»), и первая строка шапки оставалась в ответе донора.
_ADDRESS = rf"<{_BREAK}[^<>\s@]+@[^<>\s]+{_BREAK}>\)?"
#: Двоеточие в конце строки. Пробел перед ним — французская типографика,
#: часто неразрывный.
_COLON_END = r"[^\S\n]*:[^\S\n]*$"
#: Время или дата: в шапке, перенесённой на две строки, они есть всегда,
#: в строке ответа — редко.
_WHEN = r"(?:\d{1,2}:\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\b(?:19|20)\d{2}\b)"
#: Строка шапки — не длиннее этого. Граница нужна не для точности, а для
#: времени: два неограниченных «сколько угодно символов» подряд на одной
#: строке в двести тысяч знаков (текст из HTML бывает одной строкой)
#: разбирались минуту — внутри вебхука, который платформа повторит.
_LINE = r"[^\n]{0,300}"

_HEADER_END = (
    rf"(?:\b(?:{_WROTE})|\b(?:{_WROTE_BEFORE_NAME})\b[^\n]{{0,200}}?|{_ADDRESS}){_COLON_END}"
)

#: Шапка Outlook: первая строка «от кого», за ней сразу вторая строка
#: заголовка на том же языке. Одна строка «De: …» — ещё не шапка: так
#: начинается и обычная фраза.
_OUTLOOK_FIELDS: dict[str, str] = {
    "From": r"Sent|Date|To|Cc|Subject",
    "Von": r"Gesendet|Datum|An|Cc|Betreff",
    # Французский, испанский и португальский начинают одинаково.
    "De": r"Envoyé|Date|À|A|Cc|Objet|Enviado(?:\s+el)?|Fecha|Para|Asunto|Enviad[oa](?:\s+em)?|Data|Assunto",
    "Da": r"Inviato|Data|A|Cc|Oggetto",
    "Van": r"Verzonden|Datum|Aan|Cc|Onderwerp",
    "Od": r"Wysłano|Wysłane|Data|Do|DW|Temat",
    "От": r"Отправлено|Дата|Кому|Копия|Тема",
}


def _field(names: str) -> str:
    """Строка-заголовок: «From:», «De :», «*Von:*» — жирный Outlook после
    перевода в текст приходит звёздочками."""
    return rf"[^\S\n]*\*?(?:{names})\*?[^\S\n]*:\*?"


def _outlook_block(first: str, rest: str) -> re.Pattern[str]:
    return re.compile(rf"^{_field(first)}[^\S\n]*\S[^\n]*\n{_field(rest)}", re.M | re.I)


#: Разделители перед процитированным или пересланным письмом.
_SEPARATORS = (
    r"Original\s+Message|Forwarded\s+message|Ursprüngliche\s+Nachricht|Weitergeleitete\s+Nachricht"
    r"|Message\s+d['’]origine|Message\s+transféré|Mensaje\s+original|Mensaje\s+reenviado"
    r"|Messaggio\s+originale|Messaggio\s+inoltrato|Mensagem\s+original|Mensagem\s+encaminhada"
    r"|Oorspronkelijk\s+bericht|Doorgestuurd\s+bericht|Wiadomość\s+oryginalna|Oryginalna\s+wiadomość"
    r"|Przekazana\s+wiadomość|Wiadomość\s+przekazana(?:\s+dalej)?|Исходное\s+сообщение"
    r"|Пересылаемое\s+сообщение|Пересланное\s+сообщение|Перенаправленное\s+сообщение"
)

#: Начало пересланного письма у Apple Mail — на языке почты.
_FORWARDED = (
    r"Begin\s+forwarded\s+message|Anfang\s+der\s+weitergeleiteten\s+Nachricht"
    r"|Début\s+du\s+message\s+(?:réexpédié|transféré)|Inicio\s+del\s+mensaje\s+reenviado"
    r"|Inizio\s+(?:del\s+)?messaggio\s+inoltrato|Início\s+da\s+mensagem\s+(?:re)?encaminhada"
    r"|Begin\s+doorgestuurd\s+bericht|Początek\s+przekazywanej\s+wiadomości"
    r"|Начало\s+(?:переадресованного|пересылаемого)\s+сообщения"
)

#: Строка, с которой начинается цитата. Порядок значения не имеет:
#: берём самое раннее совпадение по тексту.
_QUOTE_STARTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^>", re.M), "строка с «>»"),
    (
        re.compile(rf"^[^\S\n]*-{{2,}}[^\S\n]*(?:{_SEPARATORS})[^\S\n]*-{{2,}}", re.M | re.I),
        "разделитель почты",
    ),
    (re.compile(rf"^[^\S\n]*(?:{_FORWARDED}){_COLON_END}", re.M | re.I), "пересланное письмо"),
    # «On Mon, 28 Sep 2026 at 10:04, Anna Ro <…> wrote:», «Anna Ro a écrit :».
    (
        re.compile(rf"^[^\S\n]*\S[^\n]{{0,300}}?\b(?:{_WROTE}){_COLON_END}", re.M | re.I),
        "… написал:",
    ),
    # «Am Mo., 28. Sept. 2026 um 10:04 schrieb Anna Ro <…>:».
    (
        re.compile(
            rf"^[^\S\n]*\S[^\n]{{0,300}}?\b(?:{_WROTE_BEFORE_NAME})\b[^\n]{{0,200}}?{_COLON_END}",
            re.M | re.I,
        ),
        "… schrieb …:",
    ),
    # «Anna Ro писал(а) 28.09.2026 10:04:». Глагол посреди строки бывает и во фразе
    # («Я писал вам 04.12:»), поэтому такая строка — шапка, только если под ней блок «>».
    (
        re.compile(
            rf"^[^\S\n]*\S[^\n]{{0,200}}?\b(?:{_WROTE_BEFORE_WHEN})[^\S\n]+(?={_LINE}{_WHEN})"
            rf"[^\n]{{0,120}}?{_COLON_END}{_MARKS_BELOW}",
            re.M | re.I,
        ),
        "… писал(а) <дата>:",
    ),
    # «пн, 28 сент. 2026 г. в 10:04, Anna Ro <…>:» — Gmail, Яндекс, Mail.ru.
    (
        re.compile(rf"^(?={_LINE}\d){_LINE}?{_ADDRESS}{_COLON_END}", re.M | re.I),
        "… <адрес>:",
    ),
    # Шапка, перенесённая почтой на вторую строку: «On Mon, … Anna Ro <…>» /
    # «wrote:». Первая строка — с датой или временем, не конец фразы и
    # стоит после пустой строки, как всякая шапка; во второй даты нет —
    # она осталась в первой. Иначе строка ответа «Price: $100, live on
    # 05.10.2026» над настоящей шапкой стала бы её началом, и цена ушла бы
    # вместе с цитатой.
    (
        re.compile(
            rf"(?:\A|(?<=\n\n)|(?<=\n\r\n))(?={_LINE}{_WHEN}){_LINE}[^.!?\s][^\S\n]*\n"
            rf"(?!{_LINE}{_WHEN}){_LINE}?{_HEADER_END}",
            re.M | re.I,
        ),
        "шапка в две строки",
    ),
    *((_outlook_block(first, rest), f"блок {first}:") for first, rest in _OUTLOOK_FIELDS.items()),
    (re.compile(r"^_{5,}\s*$", re.M), "черта из подчёркиваний"),
)

#: Признаки, под которыми почта метит цитату «>»: под их блоком ищем ответ снизу и между
#: строк (`_below_quote`). У блока Outlook, черты, разделителя и пересланного письма меток нет.
_MARKED_BELOW = frozenset(
    {
        "строка с «>»",
        "… написал:",
        "… schrieb …:",
        "… писал(а) <дата>:",
        "… <адрес>:",
        "шапка в две строки",
    }
)
#: Строка цитаты.
_QUOTE_LINE = re.compile(r"^>", re.M)
_QUOTE_LINE_TITLE = "строка с «>»"

#: Подпись отправителя: всё после неё принадлежит ему, а не разговору.
#: Отрезается отдельно от цитаты, потому что стоит до неё.
_SIGNATURE = re.compile(r"^-- \s*$", re.M)

#: Под цитатой подпись бывает и «--» без пробела: его срезают почты, которые чистят концы строк.
#: Там за ней часто подвал рассылки — ответ кончается. Над цитатой правило прежнее.
_TAIL_SIGNATURE = re.compile(r"^--[^\S\n]*$", re.M)

#: Номер для связи: семь цифр и больше, между ними пробелы, скобки, точки, дефисы и «+».
_PHONE_DIGITS = r"\d(?:(?:[-().+]|[^\S\n]){0,3}\d){6}"

#: Мобильная приписка почты: её пишет телефон или программа, а не человек. Под цитатой
#: она бывает единственной строкой без «>» — это не ответ. Строка с номером телефона — не
#: приписка: номер дописал человек, и под цитатой он бывает единственным способом связи
#: (стык с `sales/reply_kind`, самопроверка 07.12.2026).
_DEVICE_FOOTER = re.compile(
    rf"^(?![^\n]*{_PHONE_DIGITS})[^\S\n]*(?:[-—_]+[^\S\n]*)?"
    r"(?:Sent\s+(?:from|via|with)|Get\s+Outlook\s+for|Von\s+meinem|Gesendet\s+(?:von|mit|aus)"
    r"|Envoyé\s+(?:de|depuis|avec)|Obtenir\s+Outlook|Enviado\s+(?:desde|do|da|com)|Obtener\s+Outlook"
    r"|Inviato\s+da(?:l)?|Scarica\s+Outlook|Obter\s+o\s+Outlook|(?:Verzonden|Verstuurd)\s+(?:vanaf|met|via)"
    r"|Download\s+Outlook|Wysłan[eo]\s+z|Pobierz\s+(?:aplikację\s+)?Outlook|Отправлено\s+(?:с|из|через)"
    r"|Получите\s+Outlook|Скачайте\s+Outlook)"
    r"[^\n]{0,40}?\b(?:iPhone|iPad|Android|Samsung|Galaxy|Huawei|Xiaomi|Honor|Pixel|BlackBerry|Outlook"
    r"|Gmail|Yahoo|Mail|Почт[аыу]|Яндекс\w*|мобильн\w*|телефон\w*|смартфон\w*)\b[^\n]{0,60}$",
    re.M | re.I,
)


#: Заголовок блока Outlook на любом из языков — «To:», «Cc:», «Subject:» под первыми двумя строками.
_OUTLOOK_LINES = tuple(
    re.compile(rf"^{_field(f'{first}|{rest}')}", re.I) for first, rest in _OUTLOOK_FIELDS.items()
)


def quote_starts_at(text: str) -> tuple[int | None, str | None]:
    """Где начинается цитата и по какому признаку её узнали.

    Признак возвращается не для ветвления, а для отчёта: если цитаты
    вдруг перестали узнаваться, это видно по числу, а не по жалобе.
    """
    found = _quote_start(text)
    return (None, None) if found is None else (found[0], found[2])


def _quote_start(text: str) -> tuple[int, int, str] | None:
    """Самое раннее начало цитаты: (начало, конец признака, признак)."""
    best: tuple[int, int, str] | None = None
    for pattern, title in _QUOTE_STARTS:
        found = pattern.search(text)
        if found is not None and (best is None or found.start() < best[0]):
            best = (found.start(), found.end(), title)
    return best


def written_by_hand(text: str) -> str:
    """Та часть письма, которую написал человек: над цитатой, а без текста сверху — под её блоком «>».

    Пустой результат не возвращается никогда: письмо, из которого мы
    вырезали всё, хуже письма с лишней цитатой.
    """
    return own_text(text) or text.strip()


def own_text(text: str, *, keep_signature: bool = False) -> str:
    """Всё, что в письме написал человек: над цитатой, а если сверху своего нет (мобильная
    приписка не в счёт) — под её блоком «>» и между его строк.

    Пусто — своего текста нет, письмо целиком цитата: что делать тогда, решает
    вызывающий (`written_by_hand` берёт текст целиком). `keep_signature` — подпись
    после «-- » не отрезать: номер для связи часто только в ней (`sales/reply_kind`).
    """
    if not text:
        return ""
    found = _quote_start(text)
    if found is None:
        return _cut_signature(text, keep=keep_signature)[0].strip()
    start, end, title = found
    head = _cut_signature(text[:start], keep=keep_signature)[0].strip()
    if _DEVICE_FOOTER.sub("", head).strip():
        # Ответил сверху: под цитатой — подвал рассылки или дисклеймер, а не его слова.
        return head
    return _below_quote(text, start, end, title, keep_signature=keep_signature) or head


def _below_quote(text: str, start: int, end: int, title: str, *, keep_signature: bool) -> str:
    """Ответ снизу и между строк блока «>»; пусто — своего под цитатой нет.

    Цитата начинается на `start` с признака `title`, который кончается на `end`. Блок «>» —
    сама эта строка или строки сразу под шапкой, через пустые: если между шапкой и метками
    текст без меток, где в нём кончается наше письмо, не видно, и ответ снизу не ищем. Метку
    внутри самой шапки (Gmail переносит «>:» на вторую строку) за блок не берём. Отрезок строк
    без «>» обрывают шапка следующей цитаты и подпись — после них разбор блока кончается;
    мобильная приписка выбрасывается.
    """
    first = _block_start(text, start, end, title)
    return "" if first is None else _answer_in_block(text[first:], keep_signature=keep_signature)


def _block_start(text: str, start: int, end: int, title: str) -> int | None:
    """Где начинается блок «>» цитаты; None — блока под признаком нет или до него чужой текст."""
    if title not in _MARKED_BELOW:
        return None
    if title == _QUOTE_LINE_TITLE:
        return start
    marks = _QUOTE_LINE.search(text, end)
    if marks is None or text[end : marks.start()].strip():
        return None
    return marks.start()


def _answer_in_block(block: str, *, keep_signature: bool) -> str:
    """Строки без «>» внутри и под блоком — до шапки следующей цитаты или подписи."""
    parts: list[str] = []
    for left, right in _unquoted(block):
        # Окно — отрезок и первый знак следующей строки «>»: шапке над блоком нужна его метка.
        found, _ = quote_starts_at(block[left : right + 1])
        stop = found is not None and found < right - left
        piece = block[left : left + found] if stop and found is not None else block[left:right]
        piece, signed = _cut_signature(piece, keep=keep_signature, signature=_TAIL_SIGNATURE)
        piece = _DEVICE_FOOTER.sub("", piece).strip()
        if piece:
            parts.append(piece)
        if stop or signed:
            break
    return "\n\n".join(parts)


def _unquoted(block: str) -> list[tuple[int, int]]:
    """Отрезки строк без «>» внутри и под блоком цитаты — (начало, конец) в `block`."""
    spans: list[tuple[int, int]] = []
    start: int | None = None
    pos = 0
    for line in block.splitlines(keepends=True):
        if line.startswith(">"):
            if start is not None:
                spans.append((start, pos))
                start = None
        elif start is None:
            start = pos
        pos += len(line)
    if start is not None:
        spans.append((start, pos))
    return spans


def _cut_signature(
    text: str, *, keep: bool, signature: re.Pattern[str] = _SIGNATURE
) -> tuple[str, bool]:
    """Текст до подписи и была ли она; `signature` — её разделитель. `keep` — подпись оставить, но
    только до следующего разделителя: за подписью часто подвал рассылки со своим «--». Подпись
    была — и при `keep`: разбор под цитатой на ней кончается (`_answer_in_block`)."""
    found = signature.search(text)
    if found is None:
        return text, False
    if not keep:
        return text[: found.start()], True
    footer = signature.search(text, found.end())
    return (text if footer is None else text[: footer.start()]), True


def without_footer(text: str) -> str:
    """Текст без мобильных приписок почты («Sent from my iPhone», «Von meinem iPhone gesendet»)."""
    return _DEVICE_FOOTER.sub("", text)


def mail_lines(text: str) -> set[int]:
    """Номера строк `text` (с нуля, по «\\n»), которые написал не человек: цитата «>», шапки цитат,
    разделители и черта, заголовки блока Outlook подряд, мобильная приписка и подпись после «-- » —
    до следующей цитаты или шапки.

    Нужно проверке пустого ответа (`empty_reply.py`, 10.12.2026): письмо пустое, только если каждая
    его непустая строка — чья-то, кроме человека. Остальные строки — наше письмо без меток (его
    Outlook цитирует без «>») или ответ человека; что из них наше, решает вызывающий.
    """
    lines = text.split("\n")
    marked = _header_lines(text, lines)
    signed = False
    for number, line in enumerate(lines):
        if line.startswith(">") or number in marked:
            marked.add(number)
            signed = False
        elif _SIGNATURE.match(line) is not None:
            signed = True
        if signed or _DEVICE_FOOTER.match(line) is not None:
            marked.add(number)
    return marked


def _header_lines(text: str, lines: list[str]) -> set[int]:
    """Строки признаков цитаты, кроме «>»: шапки, разделители, черта — и заголовки блока Outlook
    под его первыми двумя строками, подряд."""
    marked: set[int] = set()
    for pattern, title in _QUOTE_STARTS:
        if title == _QUOTE_LINE_TITLE:
            continue
        for found in pattern.finditer(text):
            first = text.count("\n", 0, found.start())
            last = text.count("\n", 0, max(found.start(), found.end() - 1))
            marked.update(range(first, last + 1))
            if title.startswith("блок "):
                last += 1
                while last < len(lines) and any(f.match(lines[last]) for f in _OUTLOOK_LINES):
                    marked.add(last)
                    last += 1
    return marked
