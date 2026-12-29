"""Границы подтверждения и прерывания консольных команд судьи."""

from __future__ import annotations

from collections import Counter
from unittest.mock import AsyncMock, Mock

import pytest
from backend.cli import advertiser_judge as judge
from backend.cli import main as cli
from backend.features.crawl.judge_pass import JudgePlan
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.parametrize("relabel", [False, True], ids=["judge", "relabel"])
async def test_judge_eof_declines_nonempty_plan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, relabel: bool
) -> None:
    """Поломка — конец ввода разрешает расход модели или запись пересчитанных советов."""
    prompt = Mock(side_effect=EOFError)
    monkeypatch.setattr("builtins.input", prompt)
    result = await _planned_command(monkeypatch, relabel=relabel)
    assert result == judge.EXIT_DECLINED == 1
    prompt.assert_called_once()
    printed = capsys.readouterr()
    assert printed.err == ""
    assert "Нет терминала для подтверждения" in printed.out
    assert "--yes" in printed.out
    assert ("Не пересчитывали." if relabel else "Не запускали.") in printed.out


@pytest.mark.parametrize("relabel", [False, True], ids=["judge", "relabel"])
async def test_judge_dry_run_wins_over_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, relabel: bool
) -> None:
    """Поломка — автоматическое подтверждение превращает предварительный просмотр в запись."""
    prompt = Mock(side_effect=AssertionError("План не требует подтверждения"))
    monkeypatch.setattr("builtins.input", prompt)
    result = await _planned_command(monkeypatch, "--dry-run", "--yes", relabel=relabel)
    assert result == judge.EXIT_OK == 0
    prompt.assert_not_called()
    printed = capsys.readouterr()
    assert printed.err == ""
    assert "Это план" in printed.out
    assert "в базе ничего не изменилось" in printed.out
    assert ("строк 1" if relabel else "к суду: 1") in printed.out
    assert "Итог:" not in printed.out
    assert "Пересчитано строк:" not in printed.out


async def _planned_command(monkeypatch: pytest.MonkeyPatch, *flags: str, relabel: bool) -> int:
    options = ["--relabel"] if relabel else []
    args = cli.build_parser().parse_args(["advertisers-judge", *options, *flags])
    assert args.relabel is relabel
    assert args.dry_run is ("--dry-run" in flags)
    assert args.yes is ("--yes" in flags)
    session = AsyncMock(spec=AsyncSession)
    client = Mock(model="synthetic-judge")
    http = Mock()
    plan = JudgePlan(
        ids=[71],
        sampled=1,
        by_verdict={"pending": 1},
        fresh=0,
        without_page=0,
        donors=1,
        per_case=120,
        from_history=False,
        cohort=Mock(model=client.model, prompt_version="synthetic"),
    )
    preview = AsyncMock(return_value=plan)
    moves = AsyncMock(return_value=Counter({("write", "write"): 1}))
    execute = AsyncMock(side_effect=AssertionError("Проход не разрешён"))
    rewrite = AsyncMock(side_effect=AssertionError("Пересчёт не разрешён"))
    monkeypatch.setattr(judge, "plan_pass", preview)
    monkeypatch.setattr(judge, "relabel_moves", moves)
    monkeypatch.setattr(judge, "run_pass", execute)
    monkeypatch.setattr(judge, "relabel", rewrite)
    if relabel:
        result = await judge.run_relabel(session, args)
        moves.assert_awaited_once_with(session)
        preview.assert_not_called()
    else:
        result = await judge.run_advertisers_judge(session, args, client=client, http=http)
        preview.assert_awaited_once()
        moves.assert_not_called()
    execute.assert_not_called()
    rewrite.assert_not_called()
    session.commit.assert_not_called()
    assert session.method_calls == []
    assert client.method_calls == []
    assert http.method_calls == []
    return result


def test_main_keyboard_interrupt_requires_audit_before_repeat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Поломка — Ctrl-C выдаёт успех или обещает откат при неизвестном исходе фиксации."""
    interrupted = AsyncMock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(cli, "setup_logging", Mock())
    monkeypatch.setitem(cli._COMMANDS, "judge-normalize", interrupted)
    assert cli.main(["judge-normalize", "--apply"]) == cli.EXIT_CANCELLED == 6
    interrupted.assert_awaited_once()
    assert interrupted.await_args.args[0].apply is True
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "Прервано." in printed.err
    assert "сверьте журнал действий" in printed.err
    assert "без --apply" in printed.err
    assert "ничего не изменилось" not in printed.err
