"""Каркас Ф1: схема собирается, конфиг читается, инварианты на месте."""

from __future__ import annotations

from backend.config import ahrefs, filters, outreach, serp, storage
from backend.features.core import models
from backend.shared.database.base import Base

EXPECTED_TABLES = {
    "domains",
    "donors",
    "contacts",
    "senders",
    # Домены рассылки: лимит домена, выдержка, пауза (Ф4, 4.5a).
    "sending_domains",
    # Журнал здоровья ящика: мягкие сигналы и паузы (Ф4, 4.5b).
    "sender_health",
    "campaigns",
    # Очередь, которая уходит сама (`letters/autosend.py`): запуски режима.
    "queue_autosend",
    "threads",
    "messages",
    "replies",
    # Переадресация в диалоге рекламодателя: решение по ответу «пишите на …» (16.11.2026).
    "lead_redirects",
    # Письма лиду рекламодателя без человека: уточнение предложения и таймер (02.12.2026).
    "lead_letters",
    # Лид рекламодателя в Kommo: сделка через шлюз агентства, одна на переписку (07.12.2026).
    "lead_kommo",
    "runs",
    "run_settings",
    "usage_records",
    # Кап юнитов Ahrefs с экрана «Расход»: строка на каждую смену (16.10.2026).
    "ahrefs_caps",
    # Потолки модели с экрана «Расход»: общий и лимиты разделов, строка на смену (29.10.2026).
    "llm_caps",
    # Потолок проверок Hunter с настроек администратора: строка на смену (02.11.2026).
    "hunter_caps",
    # Снимок учётки Hunter — последний ответ об остатке кредитов: для экрана и сигнала (02.11.2026).
    "hunter_account_snapshot",
    # Снимок ключа Ahrefs — последний ответ об остатке: от него кап и его цикл (16.10.2026).
    "ahrefs_key_snapshot",
    "suppressions",
    # Срез доступа: учётки и журнал действий.
    "users",
    "audit_log",
    # Коды восстановления входа с кодом — только хешами (23.11.2026, `access/recovery_codes.py`).
    "user_recovery_codes",
    # Второй этап: обход донора, его исходящие ссылки и кандидаты.
    "crawl_runs",
    "crawl_backlog",
    # Ночной круг обхода: строка на дату — и замок, и след (02.11.2026).
    "crawl_nights",
    # Обход 24/7 (`crawl/always.py`, 17.11.2026): выключатель строками истории, сколько прошла цепочка
    # частей по донору и откуда её продолжить, и «пройдено всё», сказанное в Telegram, — раз на эпоху.
    "crawl_always_switches",
    "crawl_depths",
    "crawl_always_signals",
    # Партия доноров: откуда пришла загрузка и какие домены в ней (31.10.2026).
    "donor_loads",
    "donor_load_hosts",
    "outlinks",
    "advertiser_candidates",
    # Память донора: решение человека и DR по паре «донор + домен» переживают повтор обхода.
    "candidate_memory",
    # Суд модели о спорных кандидатах (`crawl/judge.py`): факты с цитатами и совет таблицы правил.
    "advertiser_judgements",
    # Судья сам, каждую ночь (`crawl/judge_night.py`, 11.11.2026): история полос автоприменения —
    # кто и когда включил — и строка шага на дату: и замок, и след, как у ночного круга.
    "advertiser_judge_bands",
    "advertiser_judge_nights",
    # Автокруг рекламодателей (`crawl/auto_round.py`, 17.11.2026): выключатель и суточный потолок
    # писем строками истории и строка круга на дату — замок и след, как у шага судьи.
    "advertiser_auto_round_switches",
    "advertiser_auto_rounds",
    "advertisers",
    "supplier_donors",
    # Прогон кончается очередью на рассмотрение: кандидаты прогона.
    "run_candidates",
    # Вердикт домена в прогоне — страной и порогами прогона (аудит 20.10.2026).
    "run_verdicts",
    # Вложения ответов вместе с файлами: другой копии письма нет.
    "reply_attachments",
    # Файлы нашего ответа в переписке: приложены заранее, уходят с письмом ответа.
    "outgoing_attachments",
    # Модуль «Продажи»: свои таблицы, у лида — ссылки на общие домен и адрес;
    # ручной стоп-лист продаж — своя таблица, пока в `Stage` нет значения `sales`.
    "sales_hypotheses",
    "sales_leads",
    "sales_stoplist",
    # Агент переписки: версии настроек по этапам и черновики ответов.
    "agent_settings",
    "agent_drafts",
    # База знаний агента продаж и отправитель — тексты только в базе: репозиторий публичный.
    "sales_kb_entries",
    "sales_settings",
    # Цепочка писем продаж — тексты только в базе, как и база знаний.
    "sales_chain_templates",
    # Передача лида продаж: сделка в Kommo и сообщение телемаркетологу, ключ — диалог.
    "sales_handoffs",
    # Диалог продаж и его лид — явная связь, которую заводит сборка очереди продаж.
    "sales_threads",
    # Журнал сообщений о черновиках агента продаж в группу продаж.
    "sales_draft_notices",
    # Сбор новой базы продаж: прогон гипотезы, кандидаты сбора, вердикты судьи сегмента.
    "sales_segment_runs",
    "sales_segment_candidates",
    "sales_segment_verdicts",
    # Ответы помощника описания сегмента: кэш по черновику, версии промпта и модели (16.10.2026).
    "sales_segment_helps",
    # Журнал отправки недельного отчёта продаж в группу продаж: строка на неделю.
    "sales_weekly_reports",
    # План работ продаж: план, его гипотезы и реестр ключей с купленной глубиной (16.11.2026).
    "sales_plans",
    "sales_plan_hypotheses",
    "sales_plan_keywords",
    # Текст письма для контактной формы сайта: вызов модели стоит денег, текст хранится.
    "form_letters",
}


def test_all_entities_registered() -> None:
    """Все таблицы видны метаданным.

    Не косметика: Alembic генерирует миграции из этого же реестра, и модель,
    забытая в `models/__init__.py`, молча не попадёт в схему.
    """
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_models_exported() -> None:
    assert len(models.__all__) == len(EXPECTED_TABLES)


def test_domain_host_is_unique() -> None:
    """Хост — ключ дедупликации. Без уникальности повторный прогон
    заведёт второй домен и заплатит за него юнитами второй раз."""
    assert Base.metadata.tables["domains"].c.host.unique is True


def test_message_idempotency_key_is_unique() -> None:
    """Защита от второго письма тому же донору при ретрае задачи."""
    constraints = {c.name for c in Base.metadata.tables["messages"].constraints}
    assert "uq_messages_idempotency" in constraints


def test_donor_one_per_domain() -> None:
    """Донор — роль домена, а не отдельная его копия."""
    assert Base.metadata.tables["donors"].c.domain_id.unique is True


def test_filters_defaults_match_spec() -> None:
    """Пороги по умолчанию — по ТЗ."""
    assert filters.MIN_DR == 20
    assert filters.MIN_ORG_TRAFFIC == 500
    assert filters.MIN_REFDOMAINS == 100
    assert filters.MIN_KEYWORDS == 300
    assert filters.GEO_TOP_N == 5
    assert filters.GEO_MIN_SHARE == 0.20
    assert filters.METRICS_TTL_DAYS == 90
    assert filters.PRICE_TTL_DAYS == 150


def test_outreach_defaults_match_spec() -> None:
    """Сроки добивок и уникализация — по ТЗ.

    Срок добивки считается от предыдущего письма (`letters/chain.py`), поэтому
    умолчание — сдвиги от предыдущего письма: прежнее, отсчитанное от первого,
    отправляло вторую добивку позже срока (сверка ТЗ 12.10.2026)."""
    assert outreach.FOLLOWUP_DAYS == (7, 7)
    assert outreach.UNIQUENESS_TARGET_MIN == 0.15
    assert outreach.UNIQUENESS_TARGET_MAX == 0.25


def test_config_modules_load() -> None:
    """Конфиг читается без .env — умолчания самодостаточны."""
    assert storage.DSN.startswith("postgresql+asyncpg://")
    assert serp.DEPTH_PAGES == 1  # топ-10
    # Кап — от ключа Ahrefs, а не из окружения (16.10.2026): в конфиге его нет.
    assert ahrefs.RATE_LIMIT_PER_MIN == 50
