"""Перевод того, что прислала почтовая платформа, в наше входящее письмо.

Платформа приёма — SendGrid Inbound Parse: она отправляет
`multipart/form-data` с полями `from`, `to`, `cc`, `subject`, `text`, `html`,
`headers`, `envelope`, `charsets`, итогами проверок подлинности `dkim` и `SPF`,
списком вложений `attachment-info` и самими файлами `attachment1…N`, а в сыром
режиме — поле `email` с письмом целиком (конверт и итоги проверок — полями рядом).

**Перевод отделён от конвейера нарочно.** Смена платформы — это правка
одного этого файла, а не всего приёма: поля называются по-разному
у каждого, а «кто ответил и что написал» одинаково у всех.

**Подлинность отправителя — тоже перевод.** Итоги DKIM и SPF платформа пишет
своим видом (`{@a.example : pass, @b.example : fail}`, `softfail`), а привязке
по отправителю (`by_sender.py`) нужен смысл: домены подписей с итогом pass,
прошёл ли SPF и обратный адрес конверта. Непонятный вид не засчитывает ничего:
ответ уйдёт человеку, а не в чужой диалог. Заголовкам `Authentication-Results`
из самого письма не верим — их может написать и отправитель.

**Заголовки приходят одной строкой.** Их разбирают здесь, а не выше:
по ним узнаются автоответчик, отказ доставки и цепочка, и оставить их
блоком текста значило бы искать подстроки по всему письму.

**Длина режется после чтения, а не до.** Тело целиком ограничено ещё
в маршруте, до чтения; здесь режется уже прочитанный текст — обрезок байтов
до разбора терял бы структуру письма и рвал многобайтные буквы.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from email.header import decode_header, make_header
from email.utils import getaddresses
from typing import Any

from backend.features.replies.charsets import decode_fields
from backend.features.replies.form_data import FormFile, RawForm
from backend.features.replies.html_text import looks_like_markup, readable, text_from_html
from backend.features.replies.inbound import (
    MAX_BODY_CHARS,
    Attachment,
    Incoming,
    addresses_in,
    storable,
)
from backend.features.replies.raw_mime import RawLetter, read_raw

logger = logging.getLogger(__name__)

#: Заголовки, по которым мы что-то решаем. Остальные не храним: письмо
#: несёт их десятки, и ни один не участвует ни в привязке, ни в разборе.
KEPT_HEADERS = (
    "message-id",
    "in-reply-to",
    "references",
    "return-path",
    "auto-submitted",
    "precedence",
    "x-autoreply",
    "x-autorespond",
    "x-failed-recipients",
    "content-type",
    # Служебные признаки рассылок и автоответов: их читают правила вида
    # ответа (`classify`) — автоответчик Exchange, список рассылки, адрес
    # для ответа, отличный от отправителя.
    "x-auto-response-suppress",
    "list-id",
    "list-unsubscribe",
    "reply-to",
)

_HEADER_LINE = re.compile(r"^([A-Za-z0-9-]+):\s*(.*)$")
_MESSAGE_ID = re.compile(r"<[^>]+>")
#: Разделитель пути в имени файла: старые почтовые программы присылают
#: имя вместе с папкой отправителя.
_PATH = re.compile(r"[\\/]")
#: Подпись в поле `dkim`: «@домен : итог». Домен — метки через точку (точка в конце — то же
#: имя), итог — одно слово: pass, fail, neutral…
_DKIM_SIGNATURE = re.compile(r"@([\w-]+(?:\.[\w-]+)+)\.?\s*:\s*([a-z]+)", re.IGNORECASE)


def parse_headers(blob: str | None) -> dict[str, str]:
    """Блок заголовков в словарь.

    Продолжения строк (заголовок, перенесённый на следующую строку
    с отступом) приклеиваются к предыдущему: `References` переносится
    почти всегда, и разорванный пополам он не совпадёт ни с чем.
    """
    if not blob:
        return {}

    headers: dict[str, str] = {}
    last: str | None = None
    for line in blob.splitlines():
        if line[:1] in (" ", "\t") and last is not None:
            headers[last] = f"{headers[last]} {line.strip()}"
            continue
        found = _HEADER_LINE.match(line)
        if found is None:
            last = None
            continue
        name = found.group(1).lower()
        last = name if name in KEPT_HEADERS else None
        if last is not None:
            headers[last] = found.group(2).strip()
    return headers


def message_ids_in(value: str) -> tuple[str, ...]:
    """Идентификаторы писем из заголовка: они всегда в угловых скобках."""
    return tuple(_MESSAGE_ID.findall(value or ""))


def decoded(value: str) -> str:
    """Заголовок в читаемый вид — тема, имя файла, «От кого»: он приходит
    закодированным, если в нём есть что-то, кроме латиницы."""
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError, ValueError):
        # Непонятная кодировка — не повод потерять заголовок целиком, но
        # и не повод молчать: тема в кракозябрах на экране объясняется
        # только этой строкой в логе.
        logger.warning("приём: заголовок не удалось раскодировать — %r", value[:80])
        return value


def file_name(raw: str | None) -> str:
    """Имя файла, которое можно показать, сохранить и отдать.

    Закодированное слово (`=?UTF-8?B?…?=`) раскодируется, путь отбрасывается,
    невидимые символы убираются: с символом смены направления (U+202E)
    внутри имя «прайс…fdp.exe» читается глазом как «прайсexe.pdf», а проверка
    опасного расширения должна видеть то же, что система, которая файл откроет.
    """
    name = _PATH.split(storable(decoded(raw or "")))[-1]
    name = "".join(char for char in name if char.isprintable()).strip()
    return (name or "без имени")[:255]


def _attachment_info(raw: str | None) -> dict[str, dict[str, Any]]:
    """Поле `attachment-info`: «attachment1 → имя, тип». Размера в нём нет."""
    if not raw:
        return {}
    try:
        info = json.loads(raw)
    except ValueError:
        # Письмо важнее списка его файлов, но пропавшие имена надо
        # считать: «ответ без прайса» и «прайс потерялся» — разное.
        logger.warning("приём: список вложений не разобран — %r", raw[:120])
        return {}
    if not isinstance(info, dict):
        logger.warning("приём: список вложений не словарь — %r", raw[:120])
        return {}
    return {str(key): value for key, value in info.items() if isinstance(value, dict)}


def _name_said(meta: Mapping[str, Any], fallback: str | None = None) -> str:
    return str(meta.get("filename") or meta.get("name") or fallback or "")


def _type_said(meta: Mapping[str, Any], fallback: str | None = None) -> str | None:
    return str(meta.get("type") or fallback or "") or None


#: Больше размер в колонку не ляжет (целое в базе), а названный больше
#: тела запроса — заведомо не размер пришедшего файла.
_SIZE_CEILING = 2**31 - 1


def _size_said(meta: Mapping[str, Any]) -> int | None:
    """Размер, если его назвали. Платформа приёма его не называет, и тогда
    размер неизвестен, а не ноль. Несуразное число — тоже «неизвестен»:
    упавшая запись ответа стоила бы письма целиком."""
    said = str(meta.get("size", ""))
    return int(said) if said.isdigit() and int(said) <= _SIZE_CEILING else None


def _count_checked(declared: str | None, found: int) -> None:
    """Сколько файлов платформа назвала полем `attachments` и сколько пришло.

    Названный, но не пришедший файл обычно виден по списку вложений, но
    списка может не быть вовсе, — и тогда о потере говорит только этот лог.
    """
    said = (declared or "").strip()
    if said.isdigit() and int(said) > found:
        logger.warning("приём: платформа назвала вложений %s, дошло сведений о %s", said, found)


def attachments_from(
    raw_info: str | None, files: Sequence[FormFile] = ()
) -> tuple[Attachment, ...]:
    """Вложения: файлы формы с именами из `attachment-info`.

    Имя берётся из списка вложений (там оно в UTF-8 целиком), а нет его —
    из заголовка части. Размер — настоящий, по байтам. Названный в списке
    файл, которого в форме нет, остаётся сведениями без файла: так видно,
    что прайс был и потерялся, а не что его не присылали.
    """
    info = _attachment_info(raw_info)
    found: list[Attachment] = []
    for file in files:
        meta = info.pop(file.field_name, {})
        found.append(
            Attachment(
                name=_name_said(meta, file.filename),
                size=len(file.data),
                content_type=_type_said(meta, file.content_type),
                data=file.data,
            )
        )
    found.extend(
        Attachment(name=_name_said(meta), size=_size_said(meta), content_type=_type_said(meta))
        for meta in info.values()
    )
    return tuple(found)


def _cleaned(attachment: Attachment) -> Attachment:
    kind = storable(attachment.content_type or "").strip()[:255]
    return replace(attachment, name=file_name(attachment.name), content_type=kind or None)


#: Имя из «От кого» — не длиннее колонки ответа (`replies.from_name`).
MAX_SENDER_NAME = 255


def sender_name(value: str) -> str:
    """Имя из «От кого»: «Анна Петрова <anna@…>» — «Анна Петрова». Пусто — имени
    нет или на его месте адрес.

    Нужно маскированию перед моделью (требование: «адреса и имена заменяются метками»):
    разбор цены идёт задачей очереди после приёма, и имя, не сохранённое здесь,
    узнать там было бы неоткуда (12.10.2026).

    **Делится по адресам до раскодирования**, имя раскодируется потом: «Петрова, Анна»,
    закодированное по правилам почты, после раскодирования — запятая без кавычек,
    и деление по ней отрезало бы «Петрова» как отдельный адрес без имени.
    """
    for name, _ in getaddresses([value]):
        said = " ".join(storable(decoded(name)).split())
        if said and "@" not in said:
            return said[:MAX_SENDER_NAME]
    return ""


def sender_address(value: str) -> str:
    """Адрес из «От кого» — адрес ящика, строчными; пусто — адреса нет.

    Не первое похожее на адрес слово строки: в имени бывает адрес, и
    `"editor@donor.example" <someone@other.example>` пишет ящик someone@, а поиск
    по всей строке (`addresses_in`) брал editor@ из имени — его запоминал ответ,
    по нему узнавался робот и искался адресат по отправителю (ревью 23.11.2026).
    Строка делится по адресам, как у `sender_name`. Разбор её не взял (битая
    шапка) — прежний путь, первое похожее на адрес: ответ без отправителя не
    принимается вовсе, и терять его хуже.
    """
    for _, mailbox in getaddresses([value]):
        found = addresses_in(mailbox)
        if found:
            return found[0]
    return next(iter(addresses_in(value)), "")


def _envelope(raw: str | None) -> tuple[tuple[str, ...], str]:
    """Конверт письма: на какие адреса его доставили и обратный адрес.

    Адрес доставки есть только здесь, когда нас поставили в скрытую копию
    или письмо переслали: в заголовках «кому» и «копия» его тогда нет.
    """
    if not raw:
        return (), ""
    try:
        found = json.loads(raw)
    except ValueError:
        logger.warning("приём: конверт письма не JSON — %r", raw[:120])
        return (), ""
    if not isinstance(found, dict):
        return (), ""
    to = found.get("to")
    listed = to if isinstance(to, list) else [to]
    return (
        tuple(address for item in listed for address in addresses_in(str(item or ""))),
        str(found.get("from") or ""),
    )


def dkim_passed(said: str) -> tuple[str, ...]:
    """Домены подписей DKIM с итогом pass — строчными, без «@» и без повторов.

    Платформа пишет итоги одной строкой: `{@a.example : pass, @b.example : fail}`. Подпись —
    пара «@домен : итог»; регистр, пробелы и скобки не важны. Подписей нет — `none` или пусто.
    Хоть одна часть строки не такая пара — вид непонятен, и не засчитан ни один домен:
    домен, засчитанный по догадке, привязал бы ответ к диалогу (`by_sender`), а незасчитанный
    только отдаёт ответ человеку.
    """
    body = said.strip().removeprefix("{").removesuffix("}").strip()
    if body.lower() == "none":
        return ()
    passed: list[str] = []
    for part in filter(None, (piece.strip() for piece in body.split(","))):
        signature = _DKIM_SIGNATURE.fullmatch(part)
        if signature is None:
            logger.warning("приём: поле dkim не разобрано — подписи не засчитаны: %r", said[:120])
            return ()
        if signature.group(2).lower() == "pass":
            passed.append(signature.group(1).lower())
    return tuple(dict.fromkeys(passed))


def spf_passed(said: str) -> bool:
    """Прошёл ли SPF: засчитывается только `pass` — без оглядки на регистр и краевые пробелы.
    `softfail`, `neutral`, `none`, ошибки проверки и пустое поле — не прошёл."""
    return said.strip().lower() == "pass"


def _body_text(fields: Mapping[str, str]) -> str:
    """Текст письма: текстовая часть, а нет её — из HTML.

    Переводы строк — к одному виду: почта шлёт CRLF, и «\r» в конце строки
    мешал бы правилам, которые узнают цитату и подпись по концу строки.
    """
    text = _first(fields, "text", "plain", "body-plain")
    if not text or looks_like_markup(text):
        # «Текстовая» часть с разметкой (службы поддержки): HTML-часть письма вернее, нет её —
        # та же часть без тегов и стилей (`html_text.readable`).
        html = _first(fields, "html", "body-html")
        text = text_from_html(html, limit=MAX_BODY_CHARS) if html else readable(text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _merged(fields: Mapping[str, str], letter: RawLetter | None) -> dict[str, str]:
    """Поля платформы поверх прочитанного из сырого письма.

    Разобранные поля сильнее: их платформа уже прочитала. Сырое письмо
    дополняет то, чего в полях нет, — в сыром режиме это почти всё. Конверт
    и итоги проверок подлинности (`dkim`, `SPF`) — только поля: в письме их нет.
    """
    if letter is None:
        return dict(fields)
    merged = {
        "headers": letter.headers,
        "to": letter.to,
        "cc": letter.cc,
        "from": letter.sender,
        "subject": letter.subject,
        "text": letter.text,
        "html": letter.html,
    }
    merged.update({name: value for name, value in fields.items() if value.strip()})
    return merged


def from_form(
    fields: Mapping[str, str],
    *,
    files: Sequence[FormFile] = (),
    letter: RawLetter | None = None,
) -> Incoming:
    """Собрать входящее письмо из полей платформы и, если есть, сырого письма."""
    if letter is None and _first(fields, "email"):
        # Сырое письмо, пришедшее строкой (проверка руками, старый путь).
        letter = read_raw(fields["email"].encode("utf-8", "surrogateescape"))
    form = _merged(fields, letter)
    headers = parse_headers(_first(form, "headers"))
    envelope_to, envelope_from = _envelope(_first(form, "envelope"))
    returned = addresses_in(envelope_from)
    sender = sender_address(_first(form, "from")) or next(iter(returned), "")

    references = message_ids_in(headers.get("references", ""))
    in_reply_to = message_ids_in(headers.get("in-reply-to", ""))
    own_id = message_ids_in(headers.get("message-id", ""))
    attachments = (
        *attachments_from(form.get("attachment-info"), files),
        *(letter.attachments if letter else ()),
    )
    _count_checked(form.get("attachments"), len(attachments))

    return Incoming(
        # Идентификатор письма — то, чем отличается повтор от второго
        # ответа. Нет его — идемпотентности не будет, и это надо видеть.
        message_id=storable(own_id[0] if own_id else "")[:255],
        to=tuple(
            dict.fromkeys(
                (*envelope_to, *addresses_in(_first(form, "to")), *addresses_in(_first(form, "cc")))
            )
        ),
        # Без «от кого» в заголовке остаётся обратный адрес конверта:
        # письмо без отправителя не принимается вовсе, и терять его из-за
        # испорченного заголовка — хуже, чем взять адрес из конверта.
        from_email=storable(sender),
        from_name=sender_name(_first(form, "from")),
        subject=storable(decoded(_first(form, "subject")))[:512],
        text=storable(_body_text(form))[:MAX_BODY_CHARS],
        in_reply_to=storable(in_reply_to[0]) if in_reply_to else None,
        references=tuple(storable(ref) for ref in references),
        headers={name: storable(value) for name, value in headers.items()},
        attachments=tuple(_cleaned(attachment) for attachment in attachments),
        # Итоги проверок подлинности — смыслом, а не видом платформы: правило привязки
        # по отправителю (`by_sender`) формата платформы не знает.
        dkim_passed=dkim_passed(_first(form, "dkim", "DKIM")),
        spf_passed=spf_passed(_first(form, "SPF", "spf")),
        envelope_from=next(iter(returned), ""),
    )


def incoming_from(form: RawForm) -> Incoming:
    """Входящее письмо из формы вебхука: поля — в своей кодировке, сырое
    письмо — байтами, файлы — как есть."""
    raw = form.fields.get("email")
    fields = decode_fields({name: value for name, value in form.fields.items() if name != "email"})
    letter = read_raw(raw) if raw else None
    return from_form(fields, files=form.files, letter=letter)


def _first(form: Mapping[str, Any], *names: str) -> str:
    """Первое непустое поле из перечисленных.

    Имён несколько, потому что платформы называют одно и то же
    по-разному, а переписывать конвейер под каждую — не работа.
    """
    for name in names:
        value = form.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return ""
