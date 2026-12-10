"""DonorModel и ContactModel — донор как роль домена и его адреса."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    DECIMAL,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import DateTime

from backend.features.core.domain import ContactSource, DonorStatus
from backend.features.core.models._mixins import ContactAttemptMixin, TimestampedMixin
from backend.features.core.models._mixins import sql_enum as _enum
from backend.shared.database.base import Base

if TYPE_CHECKING:
    from backend.features.core.models.domain import DomainModel


class DonorModel(TimestampedMixin, ContactAttemptMixin, Base):
    """Роль домена в нашем процессе: проверен, отобран, опрошен по цене."""

    __tablename__ = "donors"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain_id: Mapped[int] = mapped_column(
        ForeignKey("domains.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    status: Mapped[DonorStatus] = mapped_column(
        _enum(DonorStatus), nullable=False, default=DonorStatus.UNCHECKED
    )
    # По какому именно порогу отсеян — требование отчёта прогона; у «не проверен» —
    # почему (с 11.10.2026): «страны не получены» добирает следующий прогон,
    # «Ahrefs не знает домен» — нет. У подходящего — пусто.
    reject_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Вердикт последнего замера — его страной и порогами (аудит 20.10.2026), строкой
    # `DonorStatus`, и его причина. `status` выше — вердикт для выходов: у непринятого
    # донора тот же, а принятому его понижает только вердикт прогона, где приняли
    # (`donors/held.py`). Снятое решение возвращает донору этот (`review/accepted.py`).
    # Пусто — Ahrefs донора не мерил: заведён руками или липовый.
    measured_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    measured_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- Метрики Ahrefs ---
    # Сырой ответ в JSONB: набор полей ещё будет меняться.
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Пусто при непустой отметке = «проверяли, данных нет». Без этой
    # пары каждый прогон заново жёг бы юниты на доменах вне индекса.
    metrics_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Подняты из метрик отдельными колонками: по ним фильтруем и сортируем.
    dr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # BigInteger, а не Integer: у крупных доноров органический трафик
    # переваливает за два миллиарда и в 32 бита не влезает. Поймано боевым
    # прогоном — reddit.com отдаёт сотни миллионов, и это ещё не предел.
    org_traffic: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # --- Гео ---
    geo: Mapped[str | None] = mapped_column(String(8), nullable=True)  # ISO-2 нижним регистром
    # ТОП-5 стран с долями, по убыванию: [{"country": "us", "share": 0.62}, ...].
    # Именно пять, а не только крупные доли: правило требует проверить
    # вхождение в топ-5, и страна с небольшой долей на третьем месте нам подходит.
    geo_breakdown: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    geo_top_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Разбивка неполная: в ней одна верхняя страна пакета, топ-5 не спрошен — до
    #: 16.10.2026 так было, когда она совпадала со страной прогона, теперь — когда
    #: запрос по странам не удался. Одна строка у полного ответа и одна у неполного —
    #: разные вещи. Докупает остальные страны `outreach geo-top5`.
    geo_partial: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    geo_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- Цена (срок годности — `FILTERS_PRICE_TTL_DAYS`) ---
    # Цена хранится в той валюте, в которой её назвали, и валюта лежит
    # рядом. Колонка называлась `last_price_usd`, а конвертации у нас нет
    # и в требованиях её нет: первый же ответ в евро лёг бы в поле
    # «в долларах» как есть. Имя, обещающее конвертацию, обещает работу,
    # которой никто не делал.
    last_price: Mapped[Decimal | None] = mapped_column(DECIMAL(10, 2), nullable=True)
    last_price_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    last_price_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Все цены того же ответа, что `last_price`, — список ответа как есть
    # (`ReplyModel.offers`): вставка ссылки, главная, свои цены для ниш.
    # Пусто — цена записана до 06.10.2026 или из ответа без разбора моделью.
    last_offers: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    # Откуда последняя цена (`PriceSource`): `reply` — разобранный ответ
    # донора, `manual` — указал человек (`donors/manual_price.py`). Пусто —
    # цена записана до 07.10.2026, когда её давал только ответ. Заметка
    # «откуда цена» и автор — у ручной; у цены из ответа источник — сам ответ.
    last_price_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_price_note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_price_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Что донор сказал рядом с ценой — того же ответа или той же записи руками, что
    # `last_price` (сверка ТЗ 12.10.2026: «разбирает … белая цена, серая цена, способы
    # оплаты — и кладёт в ту же базу»). До неё на донора ложилась одна цена, а серая,
    # оплата, срок и тип ссылки оставались только у ответа — карточка, таблица и выгрузка
    # их не знали. Главная цена — по-прежнему `last_price` (белая, а без неё серая):
    # её читают обход, скоринг и офферы. Валюта у белой и серой одна, `last_price_currency`:
    # у ответа она одна на обе цены (`replies.currency`). Пусто — цена записана раньше.
    last_price_white: Mapped[Decimal | None] = mapped_column(DECIMAL(10, 2), nullable=True)
    last_price_grey: Mapped[Decimal | None] = mapped_column(DECIMAL(10, 2), nullable=True)
    last_payment_methods: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    #: Срок публикации в днях и тип ссылки (`dofollow` / `nofollow`) — словами донора.
    last_placement_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_link_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: Ответ, из которого цена (`replies.id`); пусто — цена руками или записана раньше.
    #: Карточка ведёт в его переписку. Без внешнего ключа, как `domains.seller_answer_reply_id`:
    #: номер удалённого ответа остаётся, и карточка ответа просто не находит.
    last_price_reply_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- Контакт: исход поиска — колонки `ContactAttemptMixin` ---
    # Поиск глубже по кнопке (`contacts/deeper.py`): когда был и чем кончился — словами.
    # Глубже ищут раз после обычного поиска: снова — после следующего обычного.
    contact_deeper_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    contact_deeper_note: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # --- Решение человека ---
    # Пороги отвечают «годен ли по цифрам», человек — «берём ли». Цифры
    # у бренда отличные по построению: прогон 23.09.2026 признал годными
    # microsoft.com и x.com. Контакты ищутся и письма собираются только
    # принятым. Здесь — ПОСЛЕДНЕЕ решение по домену; история по прогонам —
    # в `run_candidates`. `None` — ещё не решали.
    review: Mapped[str | None] = mapped_column(String(16), nullable=True)
    review_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Заведён человеком вручную, с ценой, а не принят в очереди прогона:
    # кем (почта). Пусто — донор из прогона Этапа 1. Само решение — в тех же
    # `review*`: донор — принятый человеком, где бы его ни приняли.
    entered_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        Index("idx_donors_status", "status"),
        Index("idx_donors_geo", "geo"),
        Index("idx_donors_dr", "dr"),
        # Отбор «кому пора обновить метрики» — по этой паре.
        Index("idx_donors_metrics_refreshed", "metrics_refreshed_at"),
        Index("idx_donors_review", "review"),
    )

    domain: Mapped[DomainModel] = relationship("DomainModel", back_populates="donor")


class ContactModel(TimestampedMixin, Base):
    """Адрес сайта. Принадлежит домену, а не донору: в Этапе 2 тот же адрес
    может понадобиться, когда сайт выступает рекламодателем."""

    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain_id: Mapped[int] = mapped_column(
        ForeignKey("domains.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[ContactSource] = mapped_column(_enum(ContactSource), nullable=False)

    verification_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    verification_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Дешёвая проверка задержки перед отправкой, без похода в письма.
    last_contacted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Когда с этого адреса ответили. Отвечающий адрес важнее найденного:
    # дальше пишем тому, кто отвечает, а не в ящик, где письмо пролежало
    # неделю. Отметка, а не флаг «предпочтительный»: она говорит ещё и когда.
    last_replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("domain_id", "email", name="uq_contacts_domain_email"),
        Index("idx_contacts_domain_id", "domain_id"),
    )

    domain: Mapped[DomainModel] = relationship("DomainModel", back_populates="contacts")
