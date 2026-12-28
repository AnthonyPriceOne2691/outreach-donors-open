"""Правила проекта для исходников и тестов продаж на стенде без Git.

Список путей собирается из дерева файлов. Каждый новый тест продаж автоматически
попадает под проверку вместе с этим модулем. Все нарушения возвращает штатный gates.
"""

from __future__ import annotations

from pathlib import Path

from scripts import gates


def test_sales_contour() -> None:
    here = Path(__file__).resolve()
    root = here.parents[1]
    sales = root / "backend/features/sales"
    tests = sorted((root / "tests").glob("test_sales_*.py"))

    assert sales.is_dir()
    assert any(sales.rglob("*.py"))
    assert here in tests
    assert gates.run([sales, *tests]) == []
