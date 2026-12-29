import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import type { JudgePassView } from '../api/judgePass';
import { renderWith } from '../test/render';
import { serve } from '../test/server';
import { JudgePassStatus } from './JudgePass';

/** Завершённый проход на синтетических данных. Запуск задачи не требуется. */
async function showOutcome(changes: Partial<JudgePassView>) {
  const view: JudgePassView = {
    estimate: { cases: 0, lines: [], refusal: null },
    state: 'done',
    done: 2,
    total: 2,
    by: null,
    ended_at: null,
    lines: [],
    advice: {},
    why: null,
    ...changes,
  };
  serve({ 'GET /api/advertisers/judge-pass': { body: view } });
  renderWith(<JudgePassStatus />);
  return screen.findByRole('status');
}

describe('итог прохода судьи', () => {
  it('отказ модели виден сразу, расход остаётся в подробностях', async () => {
    const status = await showOutcome({
      lines: ['модель не ответила: 2', 'токенов: 0'],
    });

    expect(status).toBeVisible();
    expect(status).toHaveTextContent('модель не ответила: 2');
    expect(status).not.toHaveTextContent('советов нет');
    expect(status).not.toHaveTextContent('токенов:');

    await userEvent.click(screen.getByRole('button', { name: 'Итог разбора целиком' }));
    expect(await screen.findByText('токенов: 0')).toBeInTheDocument();
  });

  it('пустая выборка объяснена, даже если воркер записал только расход', async () => {
    const status = await showOutcome({ done: 0, total: 0, lines: ['токенов: 0'] });

    expect(status).toHaveTextContent('разбирать было некого');
    expect(status).not.toHaveTextContent('советов нет');
  });

  it('при наличии советов сохраняется прежняя сводка', async () => {
    const status = await showOutcome({
      advice: { write: 1, skip: 1 },
      lines: ['рассужены: 2', 'советы: пишем 1, не пишем 1', 'токенов: 240'],
    });

    expect(status).toHaveTextContent('Разбор: советов 2 (пишем 1 · не пишем 1)');
    expect(status).not.toHaveTextContent('рассужены');
    expect(screen.getByRole('button', { name: 'Итог разбора целиком' })).toBeVisible();
  });

  it('незнакомый исход и остальные причины видны словами сервера', async () => {
    const status = await showOutcome({
      advice: { write: 0, skip: 0, unclear: 0 },
      lines: ['новый исход проверки: 1', 'модель не ответила: 1', 'токенов: 0'],
    });

    expect(status).toHaveTextContent('новый исход проверки: 1');
    expect(status).toHaveTextContent('модель не ответила: 1');
    expect(status).not.toHaveTextContent('разбирать было некого');
  });

  it('старый отчёт без счётчиков сохраняет прежний итог и подробности', async () => {
    const status = await showOutcome({ advice: null, lines: ['советы: пишем 2'] });

    expect(status).toHaveTextContent('Разбор окончен');
    expect(status).not.toHaveTextContent('советов нет');
    await userEvent.click(screen.getByRole('button', { name: 'Итог разбора целиком' }));
    expect(await screen.findByText('советы: пишем 2')).toBeInTheDocument();
  });
});
