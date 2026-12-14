"""Копии воркеров (`deploy.replicas`): число — строкой `.env`, умолчание — как было.

Копий у сервиса несколько, только если каждая — сама по себе: без своего имени контейнера и
опубликованного порта (вторая копия на них не поднялась бы), а здоровье проверяет воркер ЭТОЙ
копии — по имени хоста (`workers/health.worker_problems`), иначе зависшую копию прикрыла бы живая.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from backend.workers import health

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "docker-compose.yml"
EXAMPLE = ROOT / ".env.example"

#: `${ИМЯ:-число}` — число копий из `.env` с умолчанием.
FROM_ENV = re.compile(r"^\$\{([A-Z_]+):-(\d+)\}$")


def _services() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return loaded["services"]


def _copied() -> dict[str, dict[str, Any]]:
    return {
        name: spec for name, spec in _services().items() if "replicas" in spec.get("deploy", {})
    }


def test_sales_bulk_copies_come_from_env_and_default_to_one() -> None:
    """Без строки `.env` у воркера долгих задач продаж одна копия — как до копий."""
    replicas = _services()["worker-sales-bulk"]["deploy"]["replicas"]
    found = FROM_ENV.match(str(replicas))
    assert found is not None, replicas
    assert found.groups() == ("SALES_BULK_WORKERS", "1")


@pytest.mark.parametrize("service", ["crawler", "worker-sales-bulk"])
def test_copied_service_stands_on_its_own(service: str) -> None:
    """Копия не держит общее имя и порт, а проверка здоровья смотрит воркер своей копии."""
    copied = _copied()
    assert service in copied
    spec = copied[service]
    assert "container_name" not in spec
    assert "ports" not in spec
    probe = spec["healthcheck"]["test"]
    assert probe[-3:-1] == ["-m", "backend.workers.health"]
    assert probe[-1] in health.WORKER_QUEUES


def test_every_copy_count_is_documented_in_the_example() -> None:
    """Число копий настраивают строкой `.env`: в образце она есть, с тем же умолчанием."""
    example = EXAMPLE.read_text(encoding="utf-8").splitlines()
    for name, spec in _copied().items():
        found = FROM_ENV.match(str(spec["deploy"]["replicas"]))
        assert found is not None, name
        variable, default = found.groups()
        assert f"# {variable}={default}" in example or f"{variable}={default}" in example, variable
