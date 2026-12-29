"""Строка 52. Числовые пределы сложности без снимка и обращения к git."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.complexity import measure_file

ROOT = Path(__file__).resolve().parents[1]
ALARM_LINE_LIMIT = 500
ALARM_LIMITS = {
    "backend/features/ops/alarm_feed.py": 7,
    "backend/features/ops/alarm_redis.py": 10,
}
LIMITS = {
    "backend/api/replies/lead_kommo_api.py": 5,
    "backend/features/replies/lead_auto.py": 5,
    "backend/features/replies/price_purpose.py": 10,
    "backend/features/crawl/judge_normalize.py": 10,
    "backend/features/crawl/judge_pass.py": 12,
    "backend/features/runs/planning.py": 7,
    "backend/features/serp/dataforseo_answers.py": 13,
    **ALARM_LIMITS,
}


def _check_limit(path: Path, limit: int) -> None:
    metrics = measure_file(path)
    assert metrics.complexity <= limit, (
        f"{path.name} {metrics.worst}, сложность {metrics.complexity} выше предела {limit}"
    )


@pytest.mark.parametrize(("relative", "limit"), list(LIMITS.items()))
def test_growth_limit(relative: str, limit: int) -> None:
    """Рост любой функции файла сверх установленного предела запрещён."""
    _check_limit(ROOT / relative, limit)


@pytest.mark.parametrize("relative", list(ALARM_LIMITS))
def test_alarm_source_length(relative: str) -> None:
    """Каждый исходник ленты тревог должен укладываться в 500 строк."""
    metrics = measure_file(ROOT / relative)
    assert metrics.lines <= ALARM_LINE_LIMIT, f"{relative} содержит {metrics.lines} строк"


def test_growth_by_one_is_rejected(tmp_path: Path) -> None:
    """Поломка — лишнее ветвление проходит при ошибке на единицу в сравнении."""
    path = tmp_path / "sample.py"
    source = "def check(a, b, c, d, e, f):\n    return a and b and c and d and e"
    path.write_text(source + "\n", encoding="utf-8")
    assert measure_file(path).complexity == 5
    _check_limit(path, 5)

    path.write_text(source + " and f\n", encoding="utf-8")
    assert measure_file(path).complexity == 6
    with pytest.raises(AssertionError, match="сложность 6 выше предела 5"):
        _check_limit(path, 5)
