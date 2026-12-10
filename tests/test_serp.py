"""Адаптер выдачи: что берём из ответа и чего не берём."""

from __future__ import annotations

from typing import ClassVar
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from backend.features.ahrefs.client import AhrefsClient
from backend.features.serp.ahrefs_serp import AhrefsSerpProvider
from backend.features.serp.protocol import (
    SerpPages,
    SerpProvider,
    distinct_keywords,
    keyword_key,
)

COST = {"x-api-units-cost-total-actual": "74", "x-api-units-cost-row": "2"}


def _provider(rows: list[dict], seen: dict | None = None) -> AhrefsSerpProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(parse_qs(urlparse(str(request.url)).query))
        return httpx.Response(200, json={"positions": rows}, headers=COST)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.test")
    return AhrefsSerpProvider(AhrefsClient(api_key="k", http=http))


def test_adapter_satisfies_the_protocol() -> None:
    """Второй провайдер встанет на это место без правок вызывающего кода."""
    assert isinstance(_provider([]), SerpProvider)


class TestRequest:
    async def test_metrics_are_not_requested(self) -> None:
        """С метриками тот же запрос в разы дороже, а DR и трафик
        дешевле взять пакетом."""
        seen: dict[str, list[str]] = {}
        await _provider([], seen).search(["best crm"], "us")

        assert seen["select"] == ["position,url"]
        assert "domain_rating" not in seen["select"][0]
        assert "traffic" not in seen["select"][0]

    async def test_country_goes_lowercase(self) -> None:
        seen: dict[str, list[str]] = {}
        await _provider([], seen).search(["best crm"], "US")

        assert seen["country"] == ["us"]


class TestParsing:
    ROWS: ClassVar[list[dict]] = [
        {"position": 1, "url": None},  # блок выдачи, не органический результат
        {"position": 1, "url": "https://a.com/x"},
        {"position": 2, "url": "https://b.com/y"},
        {"position": 3, "url": "https://c.com/z"},
    ]

    async def test_rows_without_url_are_skipped(self) -> None:
        """Ahrefs отдаёт и строки без адреса — «люди также спрашивают»
        и прочие блоки. Это не доноры."""
        results = (await _provider(self.ROWS).search(["k"], "us"))["k"]

        assert [r.url for r in results] == ["https://a.com/x", "https://b.com/y", "https://c.com/z"]

    async def test_depth_is_counted_in_pages_of_ten(self) -> None:
        """Единица тарификации у провайдеров — страница из десяти результатов,
        а не позиция. По  нам нужна одна страница."""
        results = (await _provider(self.ROWS).search(["k"], "us", depth_pages=1))["k"]
        assert len(results) == 3

    async def test_zero_depth_is_a_mistake_not_an_empty_result(self) -> None:
        """Запрос без глубины бессмысленен и почти наверняка ошибка вызова.
        Тихо вернуть пусто — значит отдать прогон без доноров и не сказать почему."""
        with pytest.raises(ValueError, match="минимум одна"):
            await _provider(self.ROWS).search(["k"], "us", depth_pages=0)

    async def test_every_keyword_is_present_in_the_answer(self) -> None:
        """Ключ без результатов возвращается с пустым списком, а не пропадает:
        иначе «ничего не нашлось» неотличимо от «ключ потерялся по дороге»."""
        answer = await _provider([]).search(["a", "b"], "us")
        assert set(answer) == {"a", "b"}
        assert answer["a"] == []

    async def test_results_are_capped_by_depth(self) -> None:
        rows = [{"position": i, "url": f"https://d{i}.com"} for i in range(1, 26)]
        results = (await _provider(rows).search(["k"], "us", depth_pages=1))["k"]
        assert len(results) == 10


class TestOneQueryOneKeyword:
    """Повтор ключа — одна покупка (проверка прода 10.10.2026): смета считала два
    одинаковых ключа и вариант с заглавными «3 ключами», выдача покупала два — за
    вариант с заглавными второй раз. Правило одно — у сметы, запуска и провайдеров."""

    def test_case_and_extra_spaces_make_no_new_keyword(self) -> None:
        typed = ["budget tips", "budget tips", "Budget Tips", "  budget   tips ", "", "   "]

        assert distinct_keywords(typed) == ["budget tips"]
        assert {keyword_key(one) for one in typed if one.strip()} == {"budget tips"}

    def test_first_spelling_stays_and_spaces_are_squeezed(self) -> None:
        assert distinct_keywords(["Budget  Tips", "budget tips", " saving "]) == [
            "Budget Tips",
            "saving",
        ]

    async def test_ahrefs_source_asks_a_repeat_once(self) -> None:
        """Запасной источник платит юнитами за каждый вызов — повтор тоже."""
        asked: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            asked.extend(parse_qs(urlparse(str(request.url)).query)["keyword"])
            return httpx.Response(200, json={"positions": []}, headers=COST)

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.test"
        )
        provider = AhrefsSerpProvider(AhrefsClient(api_key="k", http=http))

        answer = await provider.search(["budget tips", "Budget  Tips", "saving"], "us")

        assert asked == ["budget tips", "saving"]
        assert list(answer) == ["budget tips", "saving"]


class TestPagesWithoutOffset:
    """У Ahrefs смещения нет, и отказом оно не стало: вызов тот же, что без смещения, а
    страницы `start_page..depth_pages` — срез ответа. Платит Ahrefs за ключ, не за страницу."""

    ROWS: ClassVar[list[dict]] = [
        {"position": rank, "url": f"https://site{rank}.example.test/"} for rank in range(1, 61)
    ]

    async def test_later_pages_are_the_answer_without_the_first(self) -> None:
        answer = await _provider(self.ROWS).search(["k"], "us", depth_pages=5, start_page=4)
        assert [r.position for r in answer["k"]] == list(range(31, 51))

    async def test_the_call_is_the_one_without_offset(self) -> None:
        plain: dict[str, list[str]] = {}
        offset: dict[str, list[str]] = {}
        await _provider(self.ROWS, plain).search(["k"], "us", depth_pages=2)
        await _provider(self.ROWS, offset).search(["k"], "us", depth_pages=2, start_page=2)
        # Дата — сегодняшняя: у двух вызовов она может разойтись ровно в полночь.
        plain.pop("date")
        offset.pop("date")
        assert offset == plain

    async def test_first_page_is_the_old_answer(self) -> None:
        old = await _provider(self.ROWS).search(["k"], "us", depth_pages=2)
        assert await _provider(self.ROWS).search(["k"], "us", depth_pages=2, start_page=1) == old

    async def test_page_outside_the_depth_is_refused(self) -> None:
        with pytest.raises(ValueError, match="Первая страница выдачи"):
            await _provider(self.ROWS).search(["k"], "us", depth_pages=1, start_page=2)


class TestSerpPages:
    """Какие страницы покупаются — одно правило у обоих источников (`protocol.SerpPages`)."""

    def test_counts_only_the_bought_pages(self) -> None:
        assert (SerpPages(first=4, last=5).results, SerpPages(first=4, last=5).skipped) == (20, 30)
        assert (SerpPages(first=1, last=3).results, SerpPages(first=1, last=3).skipped) == (30, 0)

    @pytest.mark.parametrize(
        ("first", "last", "said"),
        [(1, 0, "минимум одна"), (0, 1, "Первая страница"), (2, 1, "Первая страница")],
    )
    def test_impossible_pair_is_a_mistake(self, first: int, last: int, said: str) -> None:
        with pytest.raises(ValueError, match=said):
            SerpPages(first=first, last=last)
