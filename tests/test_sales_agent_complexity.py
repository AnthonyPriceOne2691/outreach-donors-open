"""Пределы сложности правил агента продаж проверяются и без общего снимка."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import complexity


@pytest.mark.parametrize(
    ("module", "limit"),
    [("facts.py", 8), ("judge_rules.py", 6), ("reading.py", 5)],
)
def test_sales_agent_function_complexity(module: str, limit: int) -> None:
    root = Path(__file__).resolve().parents[1]
    path = root / "backend/features/sales/agent" / module
    metrics = complexity.measure_file(path)
    assert 0 < metrics.complexity <= limit, (
        f"{module} {metrics.worst}, сложность {metrics.complexity}, предел {limit}"
    )
