"""Правила проекта для исходников и тестов продаж на стенде без Git.

Список путей собирается из дерева файлов. Каждый новый тест продаж автоматически
попадает под проверку вместе с этим модулем. Все нарушения возвращает штатный gates.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from scripts import complexity, gates


def test_sales_contour() -> None:
    here = Path(__file__).resolve()
    root = here.parents[1]
    sales = root / "backend/features/sales"
    tests = sorted((root / "tests").glob("test_sales_*.py"))

    assert sales.is_dir()
    assert any(sales.rglob("*.py"))
    assert here in tests
    assert gates.run([sales, *tests]) == []


def _dynamic_imports(source: str) -> list[int]:
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr == "import_module":
            found.add(node.lineno)
        if isinstance(node, ast.Name) and node.id == "import_module":
            found.add(node.lineno)
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "importlib"
            and any(alias.name in {"import_module", "*"} for alias in node.names)
        ):
            found.add(node.lineno)
    return sorted(found)


def test_sales_no_dynamic_imports() -> None:
    sales = complexity.ROOT / "backend/features/sales"
    paths = sorted(sales.rglob("*.py"))
    assert paths, "Не найдены исходники Продаж"
    problems = [
        f"{path.relative_to(sales)}:{line} — import_module"
        for path in paths
        for line in _dynamic_imports(path.read_text(encoding="utf-8"))
    ]
    assert not problems, "\n".join(problems)


def test_dynamic_import_detection() -> None:
    assert _dynamic_imports("import importlib as lib\nlib.import_module('example')") == [2]
    assert _dynamic_imports("from importlib import import_module as load") == [1]
    assert _dynamic_imports("from importlib import *") == [1]
    assert _dynamic_imports("import_module('example')") == [1]
    assert not _dynamic_imports("# import_module\nlabel = 'import_module'")


def _check_sales_complexity(root: Path, snapshot: dict[str, dict[str, object]]) -> None:
    """Сравниваем только сложность файлов, для которых уже записан уровень."""
    sales = root / "backend/features/sales"
    checked = 0
    problems: list[str] = []
    for path in sorted(sales.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if name not in snapshot:
            continue
        limit = snapshot[name].get("complexity")
        assert type(limit) is int, f"{name}: неверный тип сложности в снимке"
        assert limit >= 0, f"{name}: отрицательная сложность в снимке"
        metrics = complexity.measure_file(path)
        checked += 1
        if metrics.complexity > limit:
            problems.append(f"{name}: {metrics.worst}, сложность {limit} → {metrics.complexity}")
    assert checked, "Нет общих исходников Продаж в дереве и снимке"
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("module", ["close_manual.py", "resume_day.py"])
def test_sales_decision_and_forecast_complexity(module: str) -> None:
    """№2679. Проверка предела сложности доступна и на стенде без снимка."""
    path = complexity.ROOT / "backend/features/sales" / module
    metrics = complexity.measure_file(path)
    assert metrics.complexity <= 10, (module, metrics.worst, metrics.complexity)


def test_sales_complexity_against_snapshot() -> None:
    if not complexity.SNAPSHOT_PATH.exists():
        pytest.skip("На стенде отсутствует delivery/complexity-snapshot.json")
    _check_sales_complexity(complexity.ROOT, complexity.load_snapshot())


def test_sales_complexity_rejects_growth(tmp_path: Path) -> None:
    name = "backend/features/sales/agent/example.py"
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    path.write_text("def simple(x):\n    return x\n", encoding="utf-8")
    snapshot = {name: complexity.measure_file(path).as_snapshot()}
    assert snapshot[name]["complexity"] == 1
    _check_sales_complexity(tmp_path, snapshot)

    path.write_text(
        "def simple(x):\n    return x\n\n"
        "def tangled(items):\n"
        "    for item in items:\n"
        "        if item and item > 2:\n"
        "            return item\n"
        "    return None\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError) as failure:
        _check_sales_complexity(tmp_path, snapshot)
    message = str(failure.value)
    assert name in message
    assert "tangled" in message
    assert "1 → 4" in message

    _check_sales_complexity(tmp_path, {name: {"complexity": 4}})
    _check_sales_complexity(tmp_path, {name: {"complexity": 5}})
