/**
 * «Отправить очередь · N» — вся очередь этапа пачкой (слово Anthony 06.10.2026).
 *
 * Проверяется то, ради чего кнопка: число на ней — длина очереди; пачка
 * уходит только после подтверждения, где сказано, что ограничит отправку;
 * на сервер уходит этап; итог задачи — словами, а не «готово»; без почты
 * кнопка закрыта, без права на отправку её нет.
 */

import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import { AppRoutes } from '../App';
import { formatDateTime, formatNumber, formatTime } from '../format';
import { ADMIN, NO_STUCK_LETTERS, OPERATOR, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import { serve } from '../test/server';
import { SendQueue, batchLine } from './SendQueue';

function letter(id: number, host: string) {
  return {
    id,
    host,
    email: `info@${host}`,
    campaign: 'Запуск',
    status: 'queued',
    subject: `Guest article on ${host}`,
    body: 'Hello,\n\nCould you share your rates?\n\nBest regards,\nAlex',
    uniqueness: 0.19,
    verdict: null,
    followups: [],
  };
}

const VIEW = {
  letters: [letter(1, 'one.example.test'), letter(2, 'two.example.test')],
  followup_default: [7, 14],
  letter_default: { subject: 'Guest article on {{host}}', zones: [] },
  blocked_by: [],
  transport: { name: 'sendgrid', real: true, problem: null },
  corridor: { min: 0.15, max: 0.25 },
  funnel: { подходящих: 2, 'с адресом': 2, 'ещё не писали': 0 },
  queued_total: 2,
  batch_max: 200,
};

const DONE = {
  job_id: 'job-q',
  kind: 'отправка очереди',
  state: 'done',
  title: 'готово',
  error: null,
  report: { sent: 1, refused: { 'стоп-лист': 1 }, stopped: null, left: 1 },
  retries_left: null,
  next_try_at: null,
  ended_at: null,
};

function open(
  view: Record<string, unknown> = {},
  routes: Record<string, unknown> = {},
  who: unknown = ADMIN,
) {
  localStorage.setItem(TOKEN_KEY, 'пропуск');
  const recorded = serve({
    'GET /api/auth/me': { body: who },
    'GET /api/letters': { body: { ...VIEW, ...view } },
    'GET /api/runs/with-accepted': { body: [] },
    ...NO_STUCK_LETTERS,
    ...(routes as Record<string, never>),
  });
  renderWith(<AppRoutes />, '/letters');
  return recorded;
}

describe('отправка очереди пачкой', () => {
  it('уходит после подтверждения, и итог сказан словами', async () => {
    const recorded = open(
      {},
      {
        'POST /api/letters/send-queue': { body: { job_id: 'job-q', queued: 2 } },
        'GET /api/jobs/job-q': { body: DONE },
      },
    );
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 2' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/В очереди 2 письма: каждое уйдёт/)).toBeInTheDocument();
    expect(within(dialog).getByText(/дневной лимит ящиков/)).toBeInTheDocument();
    // Остаток сам не уйдёт: «до завтра» читалось как «завтра уйдут сами» (23.10.2026).
    expect(
      within(dialog).getByText(
        /останется в очереди и само не уйдёт — завтра отправьте очередь ещё раз/,
      ),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Отправить 2' }));

    await waitFor(() =>
      expect(recorded.calls.find((call) => call.path === '/api/letters/send-queue')?.body).toEqual({
        stage: 'donors',
      }),
    );
    expect(
      await screen.findByText('Ушло 1, стоп-лист — 1, осталось в очереди 1.'),
    ).toBeInTheDocument();
  });

  it('очередь длиннее пачки — окно называет потолок, который назвал сервер', async () => {
    open({ batch_max: 1 });
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 2' }));
    const dialog = await screen.findByRole('dialog');

    expect(
      within(dialog).getByText(/^В очереди 2 письма; одна пачка берёт до 1, остальное — следующей/),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Отправить 1' })).toBeInTheDocument();
  });

  it('кнопка называет всю очередь этапа, а не список экрана: в списке 200, всего 1 000', async () => {
    const shown = Array.from({ length: 200 }, (_, at) => letter(at + 1, `d${at + 1}.example.test`));
    open({ letters: shown, queued_total: 1000, batch_max: 200 });
    const user = userEvent.setup();

    // Шапка очереди — тот же счёт всей очереди, что на кнопке, а не длина списка (200).
    const head = (await screen.findByRole('heading', { name: 'Очередь' }))
      .parentElement as HTMLElement;
    expect(within(head).getByText(/^1\s000$/)).toBeInTheDocument();

    await user.click(
      await screen.findByRole('button', { name: `Отправить очередь · ${formatNumber(1000)}` }),
    );
    const dialog = await screen.findByRole('dialog');

    expect(
      within(dialog).getByText(
        /^В очереди 1\s000 писем; одна пачка берёт до 200, остальное — следующей/,
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Отправить 200' })).toBeInTheDocument();
  });

  it('отмена ничего не отправляет', async () => {
    const recorded = open();
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 2' }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Отмена' }),
    );

    expect(recorded.calls.some((call) => call.path === '/api/letters/send-queue')).toBe(false);
  });

  it('без почты кнопка закрыта', async () => {
    open({ blocked_by: ['OUTREACH_SENDER_NAME'] });

    expect(await screen.findByRole('button', { name: 'Отправить очередь · 2' })).toBeDisabled();
  });

  it('закрытая почтой — причина у самой кнопки: что не задано, словами', async () => {
    // Проверка QA 10.10.2026: причина была только в плашке наверху экрана, а у кнопки и
    // по наведению — ничего. Строкой под кнопкой — она же описание кнопки для диктора.
    open({ blocked_by: ['OUTREACH_SENDER_NAME'] });

    const button = await screen.findByRole('button', { name: 'Отправить очередь · 2' });

    expect(button).toHaveAccessibleDescription('Не нажимается, пока не задано имя отправителя');
    expect(screen.getByText('Не нажимается, пока не задано имя отправителя')).toBeVisible();
    expect(screen.queryByText(/OUTREACH_/)).not.toBeInTheDocument();
  });

  it('открытая почта — строки причины нет', async () => {
    open();

    const button = await screen.findByRole('button', { name: 'Отправить очередь · 2' });

    expect(button).toBeEnabled();
    expect(button).not.toHaveAccessibleDescription();
    expect(screen.queryByText(/^Не нажимается/)).not.toBeInTheDocument();
  });

  it('без права на отправку кнопки нет', async () => {
    open({}, {}, OPERATOR);

    await screen.findByRole('heading', { name: 'Очередь' });
    expect(screen.queryByRole('button', { name: /Отправить очередь/ })).not.toBeInTheDocument();
  });
});

describe('пачка вкладки: у бизнесов ниши и рекламодателей — своя', () => {
  /** Что ушло на сервер нажатиями «Отправить N» — по порядку. */
  const sent = (recorded: { calls: { path: string; body: unknown }[] }) =>
    recorded.calls.filter((call) => call.path === '/api/letters/send-queue').map((c) => c.body);

  it('«Бизнесам ниши» шлёт только письма ниши, «Рекламодателям» — только по ссылке', async () => {
    const niche = {
      ...VIEW,
      stage: 'advertisers',
      audience: 'niche',
      letters: [letter(31, 'bookie.example.test')],
      queued_total: 1,
    };
    const links = { ...VIEW, stage: 'advertisers', letters: [letter(21, 'brand.example.test')] };
    const recorded = open(
      {},
      {
        'GET /api/letters?stage=advertisers&audience=niche': { body: niche },
        'GET /api/letters?stage=advertisers': { body: { ...links, queued_total: 3 } },
        'POST /api/letters/send-queue': { body: { job_id: 'job-q', queued: 1 } },
        'GET /api/jobs/job-q': { body: DONE },
      },
    );
    const user = userEvent.setup();
    await screen.findByRole('button', { name: 'Отправить очередь · 2' });

    // Окно вкладки ниши называет её очередь, и на сервер уходит её аудитория.
    await user.click(screen.getByRole('radio', { name: 'Бизнесам ниши' }));
    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 1' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/^В очереди 1 письмо: каждое/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Отправить 1' }));
    await waitFor(() =>
      expect(sent(recorded)).toEqual([{ stage: 'advertisers', audience: 'niche' }]),
    );
    expect(localStorage.getItem('letters:last-send-queue:advertisers:niche')).toBe('job-q');

    // «Рекламодателям» — прежний запрос без аудитории, и своя последняя пачка.
    await user.click(screen.getByRole('radio', { name: 'Рекламодателям' }));
    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 3' }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Отправить 3' }),
    );
    await waitFor(() => expect(sent(recorded)).toHaveLength(2));
    expect(sent(recorded)[1]).toEqual({ stage: 'advertisers' });
    expect(
      recorded.calls.some(
        (call) => call.path === '/api/letters/unknown?stage=advertisers&audience=niche',
      ),
    ).toBe(true);
  });
});

describe('пачка вкладки одна за раз (проверка QA 10.10.2026)', () => {
  const NUMBER = 'letters-send-donors-links';

  it('новая пачка под прежним номером — строка показывает её, а не итог прежней', async () => {
    // Номер пачки вкладки постоянный: вторая, пока идёт первая, — отказ сервера. Строка,
    // уже знающая итог прежней пачки, после нажатия спрашивает задачу заново.
    localStorage.setItem('letters:last-send-queue:donors', NUMBER);
    let sent = false;
    open(
      {},
      {
        'POST /api/letters/send-queue': () => {
          sent = true;
          return { body: { job_id: NUMBER, queued: 2 } };
        },
        [`GET /api/jobs/${NUMBER}`]: () => ({
          body: sent
            ? { ...DONE, job_id: NUMBER, state: 'queued', title: 'в очереди', report: null }
            : { ...DONE, job_id: NUMBER },
        }),
      },
    );
    const user = userEvent.setup();
    expect(await screen.findByText('Ушло 1, стоп-лист — 1, осталось в очереди 1.')).toBeVisible();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 2' }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Отправить 2' }),
    );

    expect(await screen.findByText('Отправка очереди: в очереди')).toBeInTheDocument();
    expect(screen.queryByText(/^Ушло 1/)).not.toBeInTheDocument();
  });
});

describe('итог пачки словами', () => {
  it('называет, почему пачка остановилась', () => {
    expect(batchLine({ sent: 20, refused: {}, stopped: 'Сегодня писать некому', left: 5 })).toBe(
      'Ушло 20, осталось в очереди 5. Остановлено: Сегодня писать некому',
    );
  });
});

describe('пачка любого этапа (4.5a)', () => {
  it('закрытая у продаж — причина общими словами: что не так, сказано выше', () => {
    renderWith(<SendQueue stage="sales" count={2} blocked onFinished={() => undefined} />);

    expect(
      screen.getByRole('button', { name: 'Отправить очередь · 2' }),
    ).toHaveAccessibleDescription(
      'Не нажимается, пока почта не подключена — что не так, сказано выше',
    );
  });

  it('продажи уходят своим этапом, отказ сервера — словами', async () => {
    const refusal = 'Очередь писем не отправлена: продажи к почте ещё не подключены';
    const recorded = serve({
      'POST /api/letters/send-queue': { status: 409, body: { detail: refusal } },
    });
    renderWith(<SendQueue stage="sales" count={2} blocked={false} onFinished={() => undefined} />);
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Отправить очередь · 2' }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Отправить 2' }),
    );

    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(recorded.calls.find((call) => call.path === '/api/letters/send-queue')?.body).toEqual({
      stage: 'sales',
    });
  });
});

/** Очередь, которая уходит сама (29.10.2026): отметка «дальше — сама»
 *  в окне пачки, строка под кнопкой и «Остановить». */
const AUTOSEND = {
  available: true,
  running: false,
  since: null,
  started_by: null,
  sent: 0,
  state: null,
  passed_at: null,
  off: null,
  stopped_at: null,
  stopped_by: null,
  stop_reason: null,
};

const RUNNING = {
  ...AUTOSEND,
  running: true,
  since: '2026-10-29T07:05:00Z',
  started_by: 'отправитель@site-sample.com',
  sent: 3,
  state: 'ушло 1. ящики на паузе между письмами — ближайший освободится в 07:20 UTC',
  passed_at: '2026-10-29T07:10:00Z',
};

/** Срок очереди — прогнозом рассылки этапа: строка под режимом «уходит сама». */
const ETA = 'GET /api/letters/forecast?stage=donors&days=31&back=0';

describe('очередь уходит сама', () => {
  it('с отметкой — пачки нет: нажатие только включает режим, и сервер это слышит', async () => {
    const recorded = open(
      { autosend: AUTOSEND },
      {
        'POST /api/letters/send-queue': { body: { job_id: null, queued: 0, autosend: true } },
      },
    );
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 2' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByRole('checkbox', { name: /Дальше — сама/ })).toBeChecked();
    expect(
      within(dialog).getByText(/Пачкой сразу ничего не уйдёт: очередь будет уходить сама/),
    ).toBeInTheDocument();
    // Кнопка называет то, что сделает нажатие: писем сейчас не уйдёт.
    expect(within(dialog).queryByRole('button', { name: 'Отправить 2' })).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Включить отправку' }));

    await waitFor(() =>
      expect(recorded.calls.find((call) => call.path === '/api/letters/send-queue')?.body).toEqual({
        stage: 'donors',
        keep_sending: true,
      }),
    );
    // Пачки нет — нет и строки задачи; экран перечитан: строку режима отдаст сервер.
    expect(
      await screen.findByText(/Очередь уходит сама: по письму с ящика с паузой/),
    ).toBeInTheDocument();
    expect(recorded.calls.some((call) => call.path.startsWith('/api/jobs/'))).toBe(false);
    await waitFor(() =>
      expect(
        recorded.calls.filter((call) => call.method === 'GET' && call.path === '/api/letters')
          .length,
      ).toBeGreaterThan(1),
    );
  });

  it('с отметкой очередь длиннее пачки — потолок пачки окно не называет', async () => {
    open({ autosend: AUTOSEND, queued_total: 350 });
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 350' }));
    const dialog = await screen.findByRole('dialog');

    expect(
      within(dialog).getByText(/В очереди 350 писем: каждое уйдёт тем же путём/),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/одна пачка берёт до/)).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole('checkbox', { name: /Дальше — сама/ }));
    expect(within(dialog).getByText(/одна пачка берёт до 200/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Отправить 200' })).toBeInTheDocument();
  });

  it('без отметки — прежнее «само не уйдёт»', async () => {
    const recorded = open(
      { autosend: AUTOSEND },
      {
        'POST /api/letters/send-queue': { body: { job_id: 'job-q', queued: 2 } },
        'GET /api/jobs/job-q': { body: DONE },
      },
    );
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Отправить очередь · 2' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('checkbox', { name: /Дальше — сама/ }));
    expect(within(dialog).getByText(/само не уйдёт — завтра отправьте/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Отправить 2' }));

    await waitFor(() =>
      expect(recorded.calls.find((call) => call.path === '/api/letters/send-queue')?.body).toEqual({
        stage: 'donors',
        keep_sending: false,
      }),
    );
  });

  it('идёт — строка, срок, итог прохода и «Остановить»; в окне отметки нет', async () => {
    const recorded = open(
      { autosend: RUNNING },
      {
        'POST /api/letters/send-queue/stop': { body: { ...RUNNING, running: false } },
        [ETA]: {
          body: { queue_eta: { day: '2026-11-01', sending_days: 3, hours: 50, words: '' } },
        },
      },
    );
    const user = userEvent.setup();

    expect(
      await screen.findByText(
        /^Очередь уходит сама с .* · включил отправитель@site-sample.com · ушло 3$/,
      ),
    ).toBeInTheDocument();
    // Время в словах прохода — по часам смотрящего, как момент прохода перед ними, и без «UTC»:
    // строка в двух поясах читалась так, будто ящик освободился раньше прохода (12.11.2026).
    const passed = screen.getByText(/ящики на паузе между письмами/);
    expect(passed.textContent).toBe(
      `${formatDateTime(RUNNING.passed_at)}: ушло 1. ящики на паузе между письмами — ` +
        `ближайший освободится в ${formatTime('2026-10-29T07:20:00Z')}`,
    );
    expect(await screen.findByText('Остаток уйдёт ≈ за 3 дня, к 01.11')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Отправить очередь · 2' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByRole('checkbox')).not.toBeInTheDocument();
    expect(within(dialog).getByText(/Очередь уже уходит сама/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Отмена' }));
    await user.click(screen.getByRole('button', { name: 'Остановить' }));

    await waitFor(() =>
      expect(
        recorded.calls.find((call) => call.path === '/api/letters/send-queue/stop')?.body,
      ).toEqual({ stage: 'donors' }),
    );
  });

  it('кончилась — одной строкой: когда и почему', async () => {
    open({
      autosend: {
        ...AUTOSEND,
        stopped_at: '2026-10-29T15:00:00Z',
        stop_reason: 'очередь кончилась — новые письма уйдут, когда очередь снова отправят',
      },
    });

    expect(
      await screen.findByText(/^Сама больше не уходит с .*: очередь кончилась/),
    ).toBeInTheDocument();
  });

  it('без права отправлять — строка есть, «Остановить» нет', async () => {
    open(
      { autosend: RUNNING },
      {
        [ETA]: {
          body: {
            queue_eta: {
              day: null,
              sending_days: null,
              hours: null,
              words: 'очередь пуста — отправлять нечего',
            },
          },
        },
      },
      OPERATOR,
    );

    expect(await screen.findByText(/^Очередь уходит сама с/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Остановить' })).not.toBeInTheDocument();
    expect(await screen.findByText('очередь пуста — отправлять нечего')).toBeInTheDocument();
  });
});
