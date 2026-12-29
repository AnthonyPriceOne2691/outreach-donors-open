"""№2323. Разделитель таблицы и номера строк общего читателя CSV."""

from __future__ import annotations

from pathlib import Path

import pytest
from backend.features.contacts.sweep_input import read_list, records_of
from backend.features.donors.bulk_file import Column, read_table


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_blank_first_lines_keep_semicolon_and_file_numbers(
    tmp_path: Path,
    encoding: str,
) -> None:
    source = tmp_path / "sites.csv"
    text = "\r\n  \r\nимя;сайт\r\nФирма;one.example.test\r\nДругая;ошибка\r\n"
    source.write_bytes(text.encode(encoding))

    listed = read_list(source)

    assert listed.hosts == ["one.example.test"]
    assert listed.unreadable == [(5, "ошибка")]
    assert listed.empty == 0


@pytest.mark.parametrize("sep", [";", "\t", "|"])
def test_quoted_comma_does_not_choose_the_separator(sep: str) -> None:
    text = f'"ООО, Ромашка"{sep}сайт\nКомпания{sep}one.example.test\n'

    assert records_of(text.encode("utf-8-sig"), "sites.csv") == [
        (1, ["ООО, Ромашка", "сайт"]),
        (2, ["Компания", "one.example.test"]),
    ]


def test_escaped_quotes_and_multiline_first_record_keep_physical_lines() -> None:
    text = '"ООО ""Ромашка, Север"",\nотдел";сайт\n\nФирма;one.example.test\n'

    assert records_of(text.encode(), "sites.csv") == [
        (1, ['ООО "Ромашка, Север",\nотдел', "сайт"]),
        (4, ["Фирма", "one.example.test"]),
    ]


def test_quoted_semicolon_in_single_column_keeps_default_separator() -> None:
    text = '"сайт;пометка"\none.example.test;архив\n'

    assert records_of(text.encode(), "sites.csv") == [
        (1, ["сайт;пометка"]),
        (2, ["one.example.test;архив"]),
    ]


def test_explicit_tab_overrides_inferred_semicolon() -> None:
    data = "\nсайт;название;группа\tномер\n".encode("utf-8-sig")

    assert records_of(data, "sites.csv", delimiter="tab") == [
        (2, ["сайт;название;группа", "номер"]),
    ]
    assert records_of(data, "sites.csv") == [(2, ["сайт", "название", "группа\tномер"])]


def test_donor_upload_keeps_columns_and_original_line_number() -> None:
    data = '\nдомен;цена;заметка\n\none.example.test;150;"Север, отдел"\n'.encode("utf-8-sig")

    [line] = read_table(data, "donors.csv")

    assert line.number == 4
    assert line.get(Column.HOST) == "one.example.test"
    assert line.get(Column.PRICE) == "150"
    assert line.get(Column.NOTE) == "Север, отдел"
