"""Ключи прогона сбора (`sales/segment_keywords.py`): отсев — только мусор и точный повтор, почти
повтор — пометка с именем похожего ключа; в отчёте прогона — взятые, отсеянные, пропавшие и пустые.

Общий ключ не отсеивает как почти повторы свои «… + город»: у каждого
города своя выдача. Наборы — разных ниш и языков (правка — под любую нишу и рынок, а не под
один пул). Домены и ключи выдуманы.
"""

from __future__ import annotations

from typing import Any

import pytest
from backend.features.sales.segment_keywords import (
    FIRM,
    NEAR_LEAD,
    REPEAT,
    clean_keywords,
    run_keywords,
)
from backend.features.sales.segment_models import SalesSegmentRunModel


def run_of(
    *, estimate: Any = None, report: Any = None, keywords: list[str] | None = None
) -> SalesSegmentRunModel:
    """Строка прогона без базы: отчёт ключей читает только её поля."""
    return SalesSegmentRunModel(
        hypothesis_id=1,
        keywords=keywords or ["plumber london", "emergency plumber london"],
        country="gb",
        language="en",
        depth_pages=1,
        mode="shadow",
        estimate=estimate if estimate is not None else {},
        report=report if report is not None else {},
    )


@pytest.mark.parametrize(
    ("text", "taken", "twins"),
    [
        (
            "доставка грузов\nдоставка грузов москва\nдоставка грузов казань\nдоставка грузов по россии",
            [
                "доставка грузов",
                "доставка грузов москва",
                "доставка грузов казань",
                "доставка грузов по россии",
            ],
            {
                "доставка грузов москва": "доставка грузов",
                "доставка грузов казань": "доставка грузов",
            },
        ),
        (
            "dentist berlin\ndentist munich\nzahnarzt berlin",
            ["dentist berlin", "dentist munich", "zahnarzt berlin"],
            {},
        ),
        (
            "abogado laboral madrid\nabogado laboral\nabogado laboral barcelona",
            ["abogado laboral madrid", "abogado laboral", "abogado laboral barcelona"],
            {"abogado laboral": "abogado laboral madrid"},
        ),
    ],
    ids=["ru-cargo-cities", "de-dentists-distinct", "es-lawyers-general-after-city"],
)
def test_a_near_repeat_stays_with_a_note_naming_its_twin_and_the_order_is_kept(
    text: str, taken: list[str], twins: dict[str, str]
) -> None:
    found = clean_keywords(text)

    assert found.taken == taken
    assert found.rejected == {}
    assert {phrase: note.split("«")[1].split("»")[0] for phrase, note in found.notes.items()} == (
        twins
    )


def test_the_note_counts_the_shared_words_like_the_shared_rule() -> None:
    found = clean_keywords("стоматологическая клиника\nстоматологическая клиника алматы")

    assert found.notes == {
        "стоматологическая клиника алматы": "похож на «стоматологическая клиника» — общих слов 2 "
        "из 3: выдача может частично совпасть, ключ взят",
    }


@pytest.mark.parametrize(
    ("text", "taken", "repeat"),
    [
        ("Plumber London\nplumber   london", ["plumber london"], "plumber   london"),
        (
            "пиццерия — доставка\nпиццерия – доставка",
            ["пиццерия - доставка"],
            "пиццерия – доставка",
        ),
        ("straße kaufen\nSTRASSE kaufen", ["straße kaufen"], "STRASSE kaufen"),
        ("café paris\ncafé  PARIS", ["café paris"], "café  PARIS"),
    ],
    ids=["case-and-spaces", "dashes", "casefold-of-the-serp", "diacritics-kept"],
)
def test_an_exact_repeat_is_cut_with_its_reason(text: str, taken: list[str], repeat: str) -> None:
    """Точный повтор — тот же ключ после общей нормализации и для выдачи: регистр, пробелы,
    виды тире; `ß` и `ss` выдача считает одним запросом — платить за второй не за что. В
    отсеянных — фраза, как её вписал человек, и строка взятой."""
    found = clean_keywords(text)

    assert found.taken == taken
    assert found.rejected == {repeat: REPEAT.format(line=1)}
    assert found.notes == {}


def test_a_repeat_names_the_line_of_the_taken_phrase_as_the_human_wrote_it() -> None:
    """Повтор под нормализованным ключом стоял бы на экране и во «взятых», и в «отсеянных — повтор»:
    в отсеянных — фраза, как вписана, и номер строки взятой (пустые строки — тоже строки поля)."""
    found = clean_keywords(
        "купить велосипед\n\nремонт велосипедов\nКупить  Велосипед\nремонт велосипедов"
    )

    assert found.taken == ["купить велосипед", "ремонт велосипедов"]
    assert found.rejected == {
        "Купить  Велосипед": REPEAT.format(line=1),
        "ремонт велосипедов": REPEAT.format(line=3),
    }


def test_garbage_keeps_the_hygiene_reason_even_when_repeated() -> None:
    found = clean_keywords(
        "site:shop.example.test купить\nSite:shop.example.test купить\nкупить велосипед"
    )

    assert found.taken == ["купить велосипед"]
    assert found.rejected == {
        "site:shop.example.test купить": "поисковый оператор: так пользователи не ищут"
    }


def test_blank_lines_are_not_keywords() -> None:
    assert clean_keywords(" \n\n\t\n").taken == []


def test_the_run_report_names_taken_rejected_lost_and_empty_keywords() -> None:
    run = run_of(
        estimate={
            "rejected": {
                "Plumber  London": REPEAT.format(line=1),
                "site:x.example.test": "поисковый оператор",
            },
            "notes": {"emergency plumber london": "похож на «plumber london»"},
        },
        report={
            "serp": {
                "keywords": 1,
                "lost_keywords": ["emergency plumber london"],
                "empty_keywords": ["plumber london"],
            }
        },
    )

    found = run_keywords(run)

    assert found.taken == ["plumber london", "emergency plumber london"]
    assert found.rejected == {
        "Plumber  London": REPEAT.format(line=1),
        "site:x.example.test": "поисковый оператор",
    }
    assert found.notes == {"emergency plumber london": "похож на «plumber london»"}
    assert (found.lost, found.empty) == (["emergency plumber london"], ["plumber london"])


@pytest.mark.parametrize(
    ("estimate", "report"),
    [
        ({}, {}),
        ({"rejected": "не словарь", "notes": None}, {"serp": "не словарь"}),
        ({"lines": ["смета"]}, {"serp": {"lost_keywords": None}}),
    ],
    ids=["before-serp", "malformed", "old-estimate"],
)
def test_a_run_before_the_serp_or_of_an_old_estimate_has_no_lists_instead_of_failing(
    estimate: dict[str, Any], report: dict[str, Any]
) -> None:
    found = run_keywords(run_of(estimate=estimate, report=report))

    assert (found.notes, found.rejected, found.lost, found.empty) == ({}, {}, [], [])
    assert found.taken == ["plumber london", "emergency plumber london"]


# --- отчёт: почти повторы группами, прочие пометки --------------------------------------------


@pytest.mark.parametrize(
    ("keywords", "twins"),
    [
        (
            ["доставка грузов", "доставка грузов москва", "доставка грузов казань", "грузчики"],
            {
                "доставка грузов москва": "доставка грузов",
                "доставка грузов казань": "доставка грузов",
            },
        ),
        (["dentist berlin", "dentist munich", "zahnarzt berlin"], {}),
        (
            ["abogado laboral madrid", "abogado laboral", "abogado laboral barcelona"],
            {"abogado laboral": "abogado laboral madrid"},
        ),
    ],
    ids=["ru-cargo-cities", "de-dentists-distinct", "es-lawyers-general-after-city"],
)
def test_the_report_groups_near_repeats_by_the_rule_of_the_launch(
    keywords: list[str], twins: dict[str, str]
) -> None:
    """В отчёте почти повтор стоит группой под ключом, на который похож, — тем же правилом, что
    пометка на запуске: в группах ровно те ключи, которым смета сказала «похож на «…»»."""
    found = run_keywords(run_of(keywords=keywords))

    launch = clean_keywords("\n".join(keywords)).notes
    assert found.twins == twins
    assert set(found.twins) == {key for key, words in launch.items() if words.startswith(NEAR_LEAD)}


def test_other_remarks_stay_without_the_near_repeat_part() -> None:
    """Ключ, похожий на другой и с формой фирмы, теряет в отчёте только «похож на «…»» — её
    заменяет группа; ключ, у которого была лишь она, пометок не держит."""
    launch = clean_keywords(
        "plumber london\nplumber london Ltd\nAcme GmbH Berlin\nplumber london city"
    )

    found = run_keywords(run_of(keywords=launch.taken, estimate={"notes": launch.notes}))

    assert found.remarks == {
        "plumber london ltd": FIRM.format(form="Ltd"),
        "acme gmbh berlin": FIRM.format(form="GmbH"),
    }
    assert found.twins == {
        "plumber london ltd": "plumber london",
        "plumber london city": "plumber london",
    }
