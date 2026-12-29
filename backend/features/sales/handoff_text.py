"""Тексты передачи лида: сообщение телемаркетологу и примечание к сделке в Kommo.

**Сообщение — три строки** в формате, который просили:
«Новый лид / Эмейл Рассылка / Ссылка на сделку в коммо: …». Ссылки на сделку нет —
Kommo не подключён, не ответил или ответ потерян — третья строка несёт ссылку на
диалог в сервисе и пометку, что со сделкой: телемаркетолог не остаётся в тишине.
Формат «Новый лид» — только для нового лида: о новом письме лида, уже переданного,
— те же три строки с первой «Лид написал снова» (`AGAIN`).

**Человек дал телефон — строка «Телефон: …»** (слово владельца 26.10) последней в сообщении и
после «От:» в примечании: все номера, которые проверил разбор ответов диалога
(`handoff_card.phones`); номеров нет — строки нет, сообщение — прежние три строки.
У единственного номера указываем автора, если последнее письмо прислал другой человек.
Несколько номеров подписываем по-прежнему, когда их дали разные люди.

**Причина передачи — строка «Причина: …»** только у лида, которого агент передал по вопросу, когда
ссылок менеджера нет («задал вопрос, ссылок менеджера нет», решение 02.12): перед
«Телефон:» в сообщении и после него в примечании. Причину кладёт в снимок ответа сама передача
(`WHY_KEY`, `reply_handoff.Ask.told`); у остальных передач её нет — сообщение в прежнем формате.

**Письма нет в сделке — четвёртая строка, где его читать** (решение владельца 13.10): через
шлюз Kommo новое письмо переданного лида примечанием не ложится, и ссылка на сделку ведёт туда,
где его нет, — к ней добавляется ссылка на диалог в сервисе (`LETTER_IN_SERVICE`). Отдельного
сообщения нет: строка — в том же «Лид написал снова».
При отказе или потере подтверждения примечания даём ссылку на диалог без утверждения,
что письмо точно отсутствует в Kommo: запись могла состояться.

**Личное сообщение не дошло — пометка в копии для группы** (`undelivered`, решение владельца
13.10): группа узнаёт о лиде тем же сообщением и строкой, кому не доставлено и почему.

**Примечание — что есть в данных:** последнее письмо (только написанное человеком,
без цитаты нашего), сводка переписки числами, компания и сайт, проект и услуги — что
сказал о них разбор ответов дословно из писем и по базе знаний (`handoff_card.told`), —
гипотеза, ГЕО и язык, ссылка на диалог. Не названо — так и написано: выдумывать нельзя.

**«От:» — адрес, с которого письмо пришло.** Первое письмо спрашивает, кто у компании отвечает
за маркетинг, и ответить может коллега лида со своего адреса: «От: <адрес лида>» отправил бы
телемаркетолога не к тому человеку (ревью стыков, круг 2). Не адрес лида — так и сказано.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from backend.config import sales as cfg
from backend.features.sales.kommo import NewLead
from backend.features.sales.models import HandoffKommo
from backend.shared.net.idn import shown_address, shown_host

#: Первые две строки сообщения — дословно, третья — ссылка.
HEAD = ("Новый лид", "Эмейл Рассылка")
#: Те же две строки о новом письме лида, уже переданного телемаркетологу.
AGAIN = ("Лид написал снова", "Эмейл Рассылка")

#: Четвёртая строка, когда письма лида в сделке нет (шлюз Kommo примечаний не пишет).
LETTER_IN_SERVICE = "Письмо в сервисе (в Kommo его нет): "
#: Начало пометки в копии для группы, когда личное сообщение телемаркетологу не дошло.
UNDELIVERED = "Личное сообщение телемаркетологу не доставлено: "
#: Начало строки с номерами для связи — в сообщении и в примечании; номеров нет — строки нет.
PHONE = "Телефон: "
#: Начало строки с причиной передачи — в сообщении и в примечании; причины нет — строки нет.
WHY = "Причина: "
#: Ключ снимка ответа (`model_parse`) с причиной передачи для телемаркетолога.
WHY_KEY = "handoff_why"

#: Сколько текста письма уходит в примечание: письмо целиком с цитатой не нужно.
TEXT_LIMIT = 3000

#: Что со сделкой, когда вместо неё — ссылка на диалог.
_WHY_NO_DEAL = {
    HandoffKommo.OFF: "",
    HandoffKommo.PENDING: " — сделка в Kommo не создана, повторяем",
    HandoffKommo.RETRY: " — сделка в Kommo не создана, повторяем",
    HandoffKommo.UNCONFIRMED: " — сделка в Kommo не подтверждена, проверяем",
    HandoffKommo.FAILED: " — сделка в Kommo не создана, разбираемся",
    HandoffKommo.DONE: "",
}


@dataclass(frozen=True, slots=True)
class Card:
    """Что известно о лиде и диалоге в момент передачи."""

    thread_id: int
    lead_id: int
    email: str
    name: str
    company: str
    site: str
    hypothesis: str
    country: str
    language: str
    #: Последний ответ человека в диалоге; `None` — ответа нет (передачу позвали руками).
    reply_id: int | None
    reply_at: datetime | None
    reply_subject: str
    reply_text: str
    #: Сводка переписки: писем от нас ушло, ответов человека пришло, когда ушло первое.
    sent: int
    replies: int
    first_sent_at: datetime | None
    #: О чём проект лида — его словами из письма; услуги — по базе знаний. Пусто — не названы.
    project: str = ""
    services: tuple[str, ...] = ()
    #: С какого адреса пришло последнее письмо; пусто — не известно (тогда «От:» — адрес лида).
    reply_from: str = ""
    #: Номера для связи из ответов диалога; пусто — человек телефона не давал.
    phones: tuple[str, ...] = ()
    #: Причина передачи для телемаркетолога из снимка последнего ответа (`WHY_KEY`); пусто — нет.
    why: str = ""

    @property
    def new_lead(self) -> NewLead:
        return NewLead(
            email=self.email,
            site=self.site,
            hypothesis=self.hypothesis,
            company=self.company,
            name=self.name,
        )


def dialog_link(thread_id: int) -> str:
    """Ссылка на диалог в сервисе; без адреса сервиса — номер и имя настройки."""
    if cfg.APP_URL:
        return f"{cfg.APP_URL}/threads/{thread_id}"
    return f"диалог №{thread_id} (SALES_APP_URL не задан)"


def message(
    deal_url: str | None,
    thread_id: int,
    kommo: HandoffKommo,
    *,
    again: bool = False,
    unnoted: bool = False,
    note_unconfirmed: bool = False,
    phones: Sequence[str] = (),
    why: str = "",
) -> str:
    """Три строки телемаркетологу: ссылка на сделку, а без неё — на диалог с пометкой.
    `again` — о новом письме лида, уже переданного: первая строка «Лид написал снова».
    `unnoted` — письма в сделке нет (шлюз Kommo примечаний не пишет): к ссылке на сделку —
    строка со ссылкой на диалог, где письмо. `note_unconfirmed` — ссылка на письмо при
    отсутствии подтверждения записи. `why` — причина передачи: строкой «Причина: …»
    после ссылок. `phones` — номера для связи: последней строкой «Телефон: …»."""
    if deal_url:
        links = [f"Ссылка на сделку в коммо: {deal_url}"]
        if unnoted:
            links.append(f"{LETTER_IN_SERVICE}{dialog_link(thread_id)}")
        elif note_unconfirmed:
            links.append(f"Письмо в сервисе: {dialog_link(thread_id)}")
    else:
        links = [f"Ссылка на диалог: {dialog_link(thread_id)}{_WHY_NO_DEAL[kommo]}"]
    return "\n".join((*(AGAIN if again else HEAD), *links, *why_line(why), *phone_line(phones)))


def why_line(why: str) -> tuple[str, ...]:
    """Строка «Причина: …»; причины нет — строки нет."""
    return (f"{WHY}{why.strip()}",) if why.strip() else ()


def _needs_phone_labels(entries: Sequence[tuple[str, str]], reply_from: str) -> bool:
    """Для одного номера сравниваем двух известных авторов, для нескольких — авторов номеров."""
    if len(entries) == 1:
        sender = entries[0][1].strip().casefold()
        latest = reply_from.strip().casefold()
        return bool(sender and latest and sender != latest)
    return len({sender.casefold() for _, sender in entries}) > 1


def attributed_phones(
    entries: Sequence[tuple[str, str]], *, reply_from: str = ""
) -> tuple[str, ...]:
    """Общие подписи номеров для примечания Kommo и сообщения Telegram."""
    if not _needs_phone_labels(entries, reply_from):
        return tuple(phone for phone, _ in entries)
    return tuple(
        f"{phone} ({shown_address(sender) if sender else 'автор неизвестен'})"
        for phone, sender in entries
    )


def phone_line(phones: Sequence[str]) -> tuple[str, ...]:
    """Строка «Телефон: …» со всеми номерами через запятую; номеров нет — строки нет."""
    return (f"{PHONE}{', '.join(phones)}",) if phones else ()


def undelivered(words: str, why: str) -> str:
    """Копия для группы, когда личное сообщение телемаркетологу не дошло: то же сообщение и
    строка, почему не доставлено (`why` — слова отказа Telegram, без токена)."""
    return f"{words}\n{UNDELIVERED}{why}"


def note(card: Card) -> str:
    """Примечание к сделке: последнее письмо и всё, что о лиде известно."""
    when = f" — {card.reply_at:%d.%m.%Y %H:%M} UTC" if card.reply_at else ""
    first = f"{card.first_sent_at:%d.%m.%Y}" if card.first_sent_at else "—"
    lines = [
        f"Ответ из рассылки{when}",
        _sender(card),
        *phone_line(card.phones),
        *why_line(card.why),
        f"Тема: {card.reply_subject or '—'}",
        "",
        card.reply_text[:TEXT_LIMIT] or "(текста ответа нет)",
        "",
        f"Переписка: писем от нас — {card.sent}, ответов — {card.replies}; первое письмо — {first}",
        f"Компания: {card.company or '—'} · {shown_host(card.site)}",
        *_told(card),
        f"Гипотеза: {card.hypothesis}",
        f"ГЕО: {card.country or '—'}; язык: {card.language or '—'}",
        f"Диалог в сервисе: {dialog_link(card.thread_id)}",
    ]
    return "\n".join(lines)


def _sender(card: Card) -> str:
    """Кто написал: адрес, с которого письмо пришло; не адрес лида — так и сказано."""
    sender = card.reply_from.strip()
    lead = shown_address(card.email)
    if not sender or sender.lower() == card.email.strip().lower():
        return f"От: {lead}"
    return f"От: {shown_address(sender)} (не адрес лида {lead})"


def _told(card: Card) -> tuple[str, str]:
    """Проект и услуги лида — что сказал разбор ответов; не названо — так и написано."""
    return (
        f"Проект: {card.project or 'не описан'}",
        f"Услуги: {', '.join(card.services) or 'не названы'}",
    )
