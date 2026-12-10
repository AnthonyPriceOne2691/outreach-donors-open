"""Промпты судьи, переписывания письма и разбора ответа — файлами, байт в байт.

До 07.10.2026 эти тексты стояли строками в модулях, и поверхность модели
(`model_surface`) могла назвать только модуль целиком: правка разбора или
проверок рядом с промптом тоже требовала бы блока об изменении поведения
модели. Теперь текст лежит в `prompts/` рядом с модулем, а имя в модуле
прежнее: его берут сборка запроса и тесты.

Хэш ниже — текст, который уходил модели до переноса. Он держит две вещи:
перенос не поменял ни байта, и правка промпта не пройдёт молча.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import ModuleType

import pytest
from backend.features.donors import publisher_judge
from backend.features.letters import rewrite
from backend.features.replies import extract

#: Файл в `prompts/`, модуль, имя в нём и sha256 текста, каким он уходил
#: модели до переноса (main 58b9806). Хэш не секрет: detect-secrets считает
#: ключом любую длинную hex-строку, отсюда пометки.
PINNED: list[tuple[str, ModuleType, str, str]] = [
    (
        "judge",
        publisher_judge,
        "SYSTEM",
        "4365fcd9b0133639a62ec5dbe5a94680d2d9c55a11b6bcfd7a86acc279c3b96e",  # pragma: allowlist secret
    ),
    (
        "arbiter",
        publisher_judge,
        "ARBITER_SYSTEM",
        "9db7081c02f28b65827c5f965b0d134ca36bbf0cfcc07100b70bebea7d5667ca",  # pragma: allowlist secret
    ),
    # Переписывание — правленое после переноса (21.10.2026): лицо и число говорящего — как в зоне.
    (
        "rewrite",
        rewrite,
        "SYSTEM",
        "cdfb5711081012500eb0e43fc4ed12eda2a352cb7c91d930852e10b4a533fd31",  # pragma: allowlist secret
    ),
    # Разбор ответа — правленый после переноса: v7 (09.10.2026), тексты вложений; v8 (03.12.2026), «declines».
    (
        "extract",
        extract,
        "SYSTEM",
        "a08ca6e53d4741d82e267c3cb276abc1ab76b73b5babb3d9475e3ee887a8e0f0",  # pragma: allowlist secret
    ),
]


@pytest.mark.parametrize(
    ("stem", "module", "name", "digest"), PINNED, ids=[case[0] for case in PINNED]
)
def test_prompt_is_the_file_next_to_the_module(
    stem: str, module: ModuleType, name: str, digest: str
) -> None:
    path = Path(str(module.__file__)).with_name("prompts") / f"{stem}.md"
    text = getattr(module, name)

    assert text == path.read_text(encoding="utf-8").strip()
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == digest, (
        f"{module.__name__}.{name} разошёлся с зафиксированным текстом. Правка "
        f"prompts/{stem}.md — это правка поведения модели: новая PROMPT_VERSION, "
        "где она есть, прогон scripts/eval_*.py, где он есть, и новый хэш здесь"
    )
