"""Пауза ящика между письмами у прохода добивок: ящик доноров и рекламодателей шлёт их по одной.

Слово владельца 16.11.2026. Потолки добивок (`outreach/followup_caps.py`) держат объём, а не
темп: часовой запас ящик выбирал за несколько минут — в начале окна и в начале каждого часа
добивки с ящиков уходили всплеском, и в такой пачке сервер получателя придержал письма
ящика за «high spam score». Почта судит рассылку по темпу ящика, а не только по объёму.

**Темп — как у автоотправки первых писем** (`autosend.py`, `core/window.Pace`): с ящика — не больше
добивки за проход, следующая — не раньше паузы `OUTREACH_FOLLOWUP_GAP_MIN` (по умолчанию 15 минут,
почему так — у настройки) с разбросом ±50%. Пауза меряется от последнего письма ящика любого вида,
отданного почте любым путём, — первого (кнопкой, пачкой, проходом), добивки, перезапроса цены, —
чтобы два письма с ящика не уходили подряд. Письмо «отправляется» отдано с минуты захвата, как у
автоотправки. Ответ в переписке паузы не задаёт: собеседник написал сам, и отнимать у ящика, где
человек ведёт разговор, темп добивок незачем — то же правило, что у часового лейна
(`followup_caps.this_hour_of`).

**Разброс у каждого письма свой и один на всех проходах**: зерно — ящик и письмо (`seeded`). Новый
разброс на каждом проходе раз в минуту сводил бы паузу к её нижнему краю. Генератор разброса
подставляемый (`Gaps.draw`): тест ставит свой.

**Добивка ящика на паузе не захватывается и не теряется** (`Rest`). Захват берёт добивки только тех
ящиков, что сейчас не отдыхают, а подошедшим добивкам отдыхающих ящиков проход переносит срок на
конец паузы (`followups.Chain.hold`: срок добивки пишет модуль цепочки). Срок, оставленный в
прошлом, сторож «Добивки стоят» (`ops/stage_silence.py` — срок прошёл больше часа назад) принял бы
за остановленный проход — а утренний завал ящик теперь отдаёт часами. Отложенные за выходные к утру
понедельника расходятся той же паузой: по письму с ящика, а не все в одну минуту.

**Потолки — верхняя граница, как были**: захваченную добивку судят часовой и суточный потолки
ящика (`waits`, здесь же: то же «может ли ящик отдать добивку сейчас»). При паузе 15 минут ±50%
часовой запас в 10 писем не выбрать.

**Пауза — у ящиков всех этапов** (`PACED`), продаж тоже: самый крупный всплеск утра 16.11.2026 был
как раз у добивок продаж, и пауза с разбросом — их же просьба (согласовано: сессия продаж, 16.11).
Первым письмам продаж темп по-прежнему задаёт их автоотправка; пауза добивки меряется и от них.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core.window import Pace
from backend.features.letters import followup_rules
from backend.features.letters.followup_report import PassReport

if TYPE_CHECKING:
    from backend.features.letters.followups import Chain, Claimed

logger = logging.getLogger(__name__)

# Прежние импорты прохода и прогноза остаются доступны.
PACED = followup_rules.PACED
SPREAD = followup_rules.SPREAD
Draw = followup_rules.Draw
Gaps = followup_rules.Gaps
Rules = followup_rules.Rules
Rest = followup_rules.Rest
seeded = followup_rules.seeded
gaps = followup_rules.gaps

#: На сколько откладывается добивка, если отправить её сейчас нельзя:
#: ящик на паузе, почта отказала временно, лейн выбран. Час — потому что
#: все три причины проходят сами, и спрашивать чаще значит долбить базу.
POSTPONE = timedelta(hours=1)


async def waits(session: AsyncSession, chain: Chain, claimed: Claimed, report: PassReport) -> bool:
    """Добивке сейчас не уйти — ящик переписки удалён или выбрал запас, суточный (ждать до завтра)
    или часовой: срок возвращается, и `True`. Ящик удалён — проход ещё и говорит почему."""
    delay = POSTPONE
    if claimed.sender_id is None:
        # Письма теряют номер ящика, когда ящик удаляют. С другого ящика
        # добивка не уходит (`mailbox.py`): она ждёт, и проход говорит почему.
        logger.warning(
            "добивки: %s — ящик переписки неизвестен (удалён): добивка ждёт, "
            "с другого ящика она не уйдёт",
            claimed.host,
        )
    elif (till_tomorrow := await chain.day_wait(claimed.sender_id)) is not None:
        delay = till_tomorrow
        report.capped[claimed.sender_id] += 1
    elif await chain.sent_this_hour(claimed.sender_id) < cfg.FOLLOWUP_PER_SENDER_PER_HOUR:
        return False
    await chain.restore(claimed, delay=delay)
    await session.commit()
    report.postponed += 1
    return True


def pace(gap_min: int | None = None) -> Pace | None:
    """Пауза добивок для прогноза. При нуле ограничение по темпу отключено."""
    found = gaps(gap_min).pace
    return found if found.gap > timedelta(0) else None
