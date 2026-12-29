import { useQueryClient } from '@tanstack/react-query';
import { screen, within } from '@testing-library/react';
import { useEffect } from 'react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import type { QueueAutosend } from '../api/autosend';
import type { UnknownLettersView } from '../api/unknownOutcome';
import { formatDateTime } from '../format';
import { renderWith } from '../test/render';
import { serve } from '../test/server';
import { QueueAutosendLine, passLine, unknownOutcomeHeld } from './QueueAutosend';
import { SendQueue } from './SendQueue';

// Синтетический ответ по образцу autosend._unknown.
const UNKNOWN =
  'проход стоит: исход письма №42 неизвестен — ушло ли оно, не сказала почта. ' +
  'Исход решит событие платформы или человек в блоке «Исход неизвестен» выше';

const HELD: QueueAutosend = {
  available: true,
  running: true,
  since: '2026-10-29T07:05:00Z',
  started_by: 'operator@example.test',
  sent: 3,
  state: UNKNOWN,
  passed_at: '2026-10-29T07:10:00Z',
  off: null,
  stopped_at: null,
  stopped_by: null,
  stop_reason: null,
};

const ETA = 'GET /api/letters/forecast?stage=donors&days=31&back=0';

/** Синтетическое обновление общего кэша, как после ответа списка UnknownOutcome. */
function UnknownList({ ids }: { ids: number[] }) {
  const client = useQueryClient();
  useEffect(() => {
    const view: UnknownLettersView = {
      stage: 'donors',
      after_minutes: 5,
      letters: ids.map((id) => ({
        id,
        host: 'example.test',
        email: 'recipient@example.test',
        sender_email: 'sender@example.test',
        campaign: 'Проверка',
        what: 'первое письмо',
        since: '2026-10-29T07:05:00Z',
        thread_id: null,
      })),
    };
    client.setQueryData(['letters', 'unknown', 'donors', 'links'], view);
  }, [client, ids]);
  return null;
}

function show(autosend: QueueAutosend, canStop = false, ids?: number[]) {
  const recorded = serve({
    [ETA]: {
      body: { queue_eta: { day: '2026-11-01', sending_days: 3, hours: 50, words: '' } },
    },
  });
  renderWith(
    <>
      {ids === undefined ? null : <UnknownList ids={ids} />}
      <QueueAutosendLine
        stage="donors"
        autosend={autosend}
        canStop={canStop}
        onChanged={() => undefined}
      />
    </>,
  );
  return recorded;
}

describe('неизвестный исход письма останавливает проход', () => {
  it('показывает полный итог, действия человека и затем прогноз', async () => {
    const recorded = show(HELD, true, [42]);
    expect(screen.getByText(/^Автоотправка включена с/)).toBeVisible();
    const reason = screen.getByText(/исход письма №42 неизвестен/);
    expect(reason).toBeVisible();
    expect(reason.textContent).toBe(`${formatDateTime(HELD.passed_at)}: ${UNKNOWN}`);
    const action = await screen.findByText(/Проверьте журнал платформы по адресу и времени/);
    expect(action).toBeVisible();
    expect(action).toHaveTextContent('«Ушло», если письмо найдено');
    expect(action).toHaveTextContent('«Вернуть в очередь», только если его нет в журнале');
    expect(action).toHaveTextContent('не отправляйте письмо повторно');
    const forecast = await screen.findByText('Прогноз для остатка очереди — ≈ 3 дня, к 01.11');
    expect(reason.compareDocumentPosition(action) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(action.compareDocumentPosition(forecast) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(screen.queryByText(/Очередь уходит сама|Остаток уйдёт/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Остановить' })).toBeEnabled();
    expect(recorded.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('без права отправки объясняет, кто решает исход, даже если письмо уже в списке', async () => {
    const recorded = show(HELD, false, [42]);
    expect(await screen.findByText(/Прогноз для остатка очереди/)).toBeVisible();
    const reason = screen.getByText(/исход письма №42 неизвестен/);
    expect(reason.textContent).toBe(`${formatDateTime(HELD.passed_at)}: ${UNKNOWN}`);
    const hint = screen.getByText(/сотрудник с правом на отправку/);
    expect(hint).toBeVisible();
    expect(hint).toHaveTextContent('Дождитесь сообщения платформы');
    expect(hint).toHaveTextContent('не отправляйте письмо повторно');
    expect(screen.queryByText(/выберите «Ушло»/)).not.toBeInTheDocument();
    expect(screen.queryByText(/«Вернуть в очередь»/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Остановить' })).not.toBeInTheDocument();
    expect(recorded.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it.each([{ ids: [] }, { ids: [43] }])(
    'ждёт нужное письмо при составе списка $ids',
    async ({ ids }) => {
      const recorded = show(HELD, true, ids);
      expect(await screen.findByText(/Прогноз для остатка очереди/)).toBeVisible();
      expect(screen.getByText(/исход письма №42 неизвестен/)).toBeVisible();
      const hint = screen.getByText(/Дождитесь сообщения платформы или появления этого письма/);
      expect(hint).toBeVisible();
      expect(hint).toHaveTextContent('не отправляйте письмо повторно');
      expect(screen.queryByText(/выберите «Ушло»/)).not.toBeInTheDocument();
      expect(screen.queryByText(/«Вернуть в очередь»/)).not.toBeInTheDocument();
      expect(recorded.calls.some((call) => call.method === 'POST')).toBe(false);
    },
  );

  it('сразу после обрыва связи ожидает событие платформы без повторной отправки', async () => {
    const state =
      'ушло 0. связь с почтой оборвалась на письме №42: ушло ли оно, неизвестно, ' +
      'и дальше пачка не шла. Через 5 минут письмо встанет в блок «Исход неизвестен»';
    const recorded = show({ ...HELD, state }, true);
    expect(screen.getByText(/связь с почтой оборвалась на письме №42/)).toBeVisible();
    expect(screen.getByText(/Дождитесь сообщения платформы/)).toBeVisible();
    expect(screen.getByText(/не отправляйте письмо повторно/)).toBeVisible();
    expect(screen.queryByText(/выберите «Ушло»/)).not.toBeInTheDocument();
    expect(await screen.findByText(/Прогноз для остатка очереди/)).toBeVisible();
    expect(recorded.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('сохраняет право остановить включённый режим', async () => {
    show(HELD, true);
    expect(screen.getByRole('button', { name: 'Остановить' })).toBeEnabled();
    expect(await screen.findByText(/Прогноз для остатка очереди/)).toBeVisible();
  });

  it('предупреждает перед отдельной пачкой, отмена ничего не отправляет', async () => {
    const recorded = serve({});
    const user = userEvent.setup();
    renderWith(
      <SendQueue
        stage="donors"
        count={2}
        blocked={false}
        autosend={HELD}
        onFinished={() => undefined}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Отправить очередь · 2' }));
    const dialog = within(await screen.findByRole('dialog'));
    const warning = dialog.getByText(/исход письма №42 неизвестен/);
    expect(warning).toHaveTextContent(UNKNOWN);
    expect(warning).toHaveTextContent('Проверьте журнал платформы');
    expect(warning).toHaveTextContent('Дождитесь сообщения платформы или появления письма');
    expect(warning).toHaveTextContent('Не отправляйте письмо повторно вслепую');
    expect(warning).toHaveTextContent('Это нажатие запустит отдельную пачку');
    expect(dialog.queryByText(/остальное уйдёт само/)).not.toBeInTheDocument();
    expect(dialog.queryByRole('checkbox')).not.toBeInTheDocument();
    await user.click(dialog.getByRole('button', { name: 'Отмена' }));
    expect(recorded.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('не принимает обычную паузу ящика за неизвестный исход', async () => {
    show({ ...HELD, state: 'ушло 1. ящики на паузе между письмами' });
    expect(screen.getByText(/^Очередь уходит сама с/)).toBeVisible();
    expect(screen.getByText(/ящики на паузе между письмами/)).toBeVisible();
    expect(await screen.findByText('Остаток уйдёт ≈ за 3 дня, к 01.11')).toBeVisible();
    expect(screen.queryByText(/Проверьте журнал платформы/)).not.toBeInTheDocument();
  });

  it('при выключенном сервисе отдаёт приоритет текущей причине остановки', () => {
    const off = 'проходы стоят: автоотправка очереди выключена настройкой сервиса';
    const disabled = { ...HELD, available: false, off };
    expect(unknownOutcomeHeld(disabled)).toBe(false);
    expect(passLine(disabled)).toBe(off);
  });

  it('после ручной остановки не показывает устаревшее требование решить исход', () => {
    const recorded = show({
      ...HELD,
      running: false,
      stopped_at: '2026-10-29T07:15:00Z',
      stop_reason: 'остановлено кнопкой «Остановить»',
    });
    expect(screen.getByText(/остановлено кнопкой «Остановить»/)).toBeVisible();
    expect(screen.queryByText(/исход письма №42 неизвестен/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Проверьте журнал платформы/)).not.toBeInTheDocument();
    expect(recorded.calls).toHaveLength(0);
  });

  it('пустая очередь показывает совпадающие причину и итог ровно один раз', () => {
    const empty = 'очередь кончилась — новые письма уйдут, когда очередь снова отправят';
    show({
      ...HELD,
      running: false,
      stopped_at: HELD.passed_at,
      state: empty,
      stop_reason: empty,
    });
    expect(screen.getAllByText(/очередь кончилась/)).toHaveLength(1);
    expect(screen.queryByText(/Автоотправка включена/)).not.toBeInTheDocument();
  });
});
