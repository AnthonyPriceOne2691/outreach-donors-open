"""Проверка правил проекта на полном дереве Python без обращения к git."""

from __future__ import annotations

from scripts import gates


def test_gates_tree() -> None:
    """Все три каталога должны присутствовать и проходить действующие проверки."""
    targets = [gates.ROOT / name for name in ("backend", "tests", "scripts")]
    for directory in targets:
        assert directory.is_dir(), directory
        assert any(path.is_file() for path in directory.rglob("*.py")), directory

    violations = gates.run(targets)
    assert violations == [], "\n".join(str(violation) for violation in violations)
