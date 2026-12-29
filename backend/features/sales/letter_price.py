"""Единая сверка цены письма продаж для прогноза и проверки перед отправкой."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.outreach import MessageModel
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.sending import NotReadyError
from backend.features.sales import chain, followup_texts, letter, sender
from backend.features.sales.agent import reading
from backend.features.sales.models import SalesLeadModel, SalesThreadModel


def matches(text: str, template: str) -> bool | None:
    """False — подтверждённое расхождение суммы или валюты, None — нужна сверка."""
    actual = reading.prices_in(text)
    current = reading.prices_in(template)
    for source, prices in ((text, actual), (template, current)):
        if reading.amounts_in(source) - {amount for amount, _ in prices}:
            return None
    if actual == current:
        return True
    if not actual or not current:
        return None
    return False


def first_matches(
    message: MessageModel,
    signer: sender.Sender,
    current: chain.Chain,
    values: Mapping[str, str],
) -> bool | None:
    """Сравниваем тему и тело без подписи с первым шагом набора переписки."""
    step = letter.template_step(message.step)
    template = current.steps.get(step)
    if template is None:
        return None
    reference = followup_texts.text_of(None, current, step, values)
    body = (message.body or "").removesuffix(f"\n\n{letter.block(signer)}")
    text = f"{message.subject or ''}\n{body}"
    return matches(text, f"{template.subject or ''}\n{reference}")


async def check_first(
    session: AsyncSession,
    message: MessageModel,
    signer: sender.Sender,
    link: SalesThreadModel,
    lead: SalesLeadModel,
    host: str,
) -> None:
    """Сверяем цену первого письма до захвата, сохраняя текст очереди."""
    if message.step != FIRST_STEP or message.answers_reply_id is not None:
        return
    current = await chain.of_set(session, link.chain_hypothesis_id, link.language)
    values = letter.values_of(lead, host)
    if first_matches(message, signer, current, values) is False:
        raise NotReadyError(
            f"Письмо №{message.id} не уходит: старая цена. "
            "Сверьте цену с текущим шагом цепочки и обновите текст."
        )
