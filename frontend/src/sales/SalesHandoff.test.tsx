/**
 * «Передать в CRM» под лентой переписки продаж — через весь экран переписки
 * (`AppRoutes`): кнопку подключает сборка экранов, «Диалоги» экранов продаж не знают.
 *
 * Сервер — записанные ответы. Ответы лидов — выдуманные, с номерами разных стран и форм записи.
 * Часы закреплены: строка состояния печатает дату передачи, а перечитывание переписки идёт, пока
 * передаче меньше двух минут.
 */

import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AppRoutes } from '../App';
import { formatDateTime } from '../format';
import { ADMIN, OPERATOR, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import type { Call } from '../test/server';
import { serve } from '../test/server';
import type { HandedOver, SalesHandoff } from './handoffApi';
import { pressedOn, SETTLE_FOR_MS, settling } from './SalesHandoff';
import type { HandMutation } from './SalesHandoff';

const NOW = new Date('2026-10-26T09:41:30+00:00');
const PATH = '/api/sales/threads/5/handoff';
const BUTTON = 'Передать в CRM';
const REASON = 'модель: назвал другого человека, уверенность 61% ниже порога 80% — решает человек';

const REPLY = {
  id: 21,
  kind: 'human',
  raw_body: 'Merhaba, beni arayın: +90 212 000 00 00 — Deniz',
  fresh_body: 'Merhaba, beni arayın: +90 212 000 00 00 — Deniz',
  received_at: '2026-10-26T08:12:00+00:00',
  from_email: 'deniz@liman.example.test',
  subject: 'Re: A question about your team',
  attachments: [],
  price_white: null,
  price_grey: null,
  currency: null,
  payment_methods: null,
  confidence: null,
  placement: null,
  needs_review: true,
  review_reason: REASON,
  reviewed_by: null,
  reviewed_at: null,
  lead: false,
};

const WAITING = {
  card: {
    id: 5,
    host: 'liman.example.test',
    contact_email: 'deniz@liman.example.test',
    campaign: 'Продажи',
    stage: 'sales',
    state: 'sales_pending',
    messages_sent: 1,
    last_event_at: REPLY.received_at,
    last_reply_at: REPLY.received_at,
    price_white: null,
    price_grey: null,
    currency: null,
  },
  letters: [
    {
      id: 11,
      step: 0,
      status: 'delivered',
      subject: 'A question about your team',
      body: 'Hi,',
      sent_at: '2026-10-25T10:00:00+00:00',
      uniqueness: 0.2,
      answers_reply_id: null,
    },
  ],
  incoming: [REPLY],
  corridor: { min: 0.15, max: 0.25 },
  handoff: null,
};

const PENDING: SalesHandoff = {
  id: 3,
  at: '2026-10-26T09:41:00+00:00',
  kommo: 'pending',
  kommo_words: 'запись ждёт задачи',
  telegram: 'pending',
  telegram_words: 'ещё не отправлено',
};

const SETTLED: SalesHandoff = {
  ...PENDING,
  kommo: 'off',
  kommo_words: 'только ссылка на диалог: Kommo не подключён',
  telegram: 'sent',
  telegram_words: 'отправлено',
};

const CONFIRMED: SalesHandoff = {
  ...SETTLED,
  kommo: 'done',
  kommo_words: 'сделка №417',
};

const ACCEPTED = 'Telegram — личное сообщение принято сервисом';
const DEAL = 'Kommo — сделка №417 подтверждена';
const RECORDED =
  'Передача записана. Задача поставлена в очередь продаж. Ответ больше не ждёт человека.';

const DONE: HandedOver = {
  handoff: PENDING,
  queued: true,
  released: [21],
  said:
    'Лид передан телемаркетологу: сделка в Kommo и сообщение в Telegram уходят задачей ' +
    'очереди продаж; ответ больше не ждёт человека.',
};

/** Переписка после передачи: ответ больше не ждёт, у переписки — передача. */
function handed(handoff: SalesHandoff) {
  return {
    ...WAITING,
    card: { ...WAITING.card, state: 'replied' },
    incoming: [
      {
        ...REPLY,
        needs_review: false,
        review_reason: 'передан телемаркетологу вручную: админ@site-sample.com',
        reviewed_by: 'админ@site-sample.com',
        reviewed_at: PENDING.at,
      },
    ],
    handoff,
  };
}

function expectStatus(
  container: HTMLElement,
  handoff: SalesHandoff,
  kommo: string,
  telegram: string,
) {
  const status = within(container);
  expect(status.getByText(`Передача записана ${formatDateTime(handoff.at)}`)).toBeInTheDocument();
  expect(status.getByText(kommo)).toBeInTheDocument();
  expect(status.getByText(telegram)).toBeInTheDocument();
  expect(container).not.toHaveTextContent(/Передан в CRM|прочитан|прочтён|прочтено/i);
  expect(status.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
}

async function expectSettled() {
  const card = await screen.findByRole('region', { name: 'Передача в CRM' });
  await within(card).findByText(ACCEPTED);
  expectStatus(card, SETTLED, `Kommo — ${SETTLED.kommo_words}`, ACCEPTED);
}

async function opened() {
  renderWith(<AppRoutes />, '/threads/5');
  await screen.findByRole('heading', { name: 'liman.example.test' });
}

function posts(calls: Call[]): Call[] {
  return calls.filter((call) => call.method === 'POST' && call.path === PATH);
}

describe('«Передать в CRM» у ответа продаж', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
    localStorage.setItem(TOKEN_KEY, 'пропуск');
  });
  afterEach(() => vi.useRealTimers());

  it('у ответа, который ждёт человека, — кнопка; после подтверждения — исход и строка состояния', async () => {
    let pressed = false;
    const recorded = serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': () => ({ body: pressed ? handed(SETTLED) : WAITING }),
      [`POST ${PATH}`]: () => {
        pressed = true;
        return { body: DONE };
      },
    });
    const user = userEvent.setup();
    await opened();

    // Карточка — по ответу: рядом с передачей — «Закрыть без ответа» (`SalesClose`).
    const card = screen.getByRole('region', { name: 'Ответ ждёт человека' });
    expect(
      within(card).getByText(
        `Ждёт человека · ответ deniz@liman.example.test, ${formatDateTime(REPLY.received_at)}`,
      ),
    ).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: 'Закрыть без ответа' })).toBeEnabled();
    await user.click(within(card).getByRole('button', { name: BUTTON }));
    // Подтверждение у кнопки называет последствие: лид уходит наружу.
    const ask = await screen.findByRole('dialog');
    expect(ask).toHaveTextContent('Сервис запишет передачу и попробует создать сделку в Kommo');
    expect(ask).toHaveTextContent('отправить сообщение телемаркетологу в Telegram');
    expect(ask).toHaveTextContent('Писем продаж лиду больше не будет');
    expect(posts(recorded.calls)).toHaveLength(0);
    await user.click(within(ask).getByRole('button', { name: 'Передать' }));

    // POST подтверждает запись, результаты каналов приходят при перечитывании.
    await waitFor(() => expect(screen.getAllByText(RECORDED)).toHaveLength(2));
    expect(screen.queryByText(DONE.said)).not.toBeInTheDocument();
    await expectSettled();
    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
    expect(posts(recorded.calls)).toHaveLength(1);
  });

  it('отказ сервера — словами рядом с кнопкой и уведомлением; кнопка остаётся', async () => {
    const said = 'у диалога №5 нет лида продаж: ни ссылкой на адрес, ни почтой на его домене';
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': { body: WAITING },
      [`POST ${PATH}`]: { status: 409, body: { detail: said } },
    });
    const user = userEvent.setup();
    await opened();

    await user.click(screen.getByRole('button', { name: BUTTON }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Передать' }),
    );

    await waitFor(() => expect(screen.getAllByText(said)).toHaveLength(2));
    expect(screen.getByText('Запрос передачи отклонён')).toBeInTheDocument();
    expect(screen.queryByText(/Исход запроса передачи неизвестен/)).not.toBeInTheDocument();
    const card = screen.getByRole('region', { name: 'Ответ ждёт человека' });
    expect(within(card).getByText(said)).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: BUTTON })).toBeEnabled();
  });

  it('повтор с устаревшей переписки не ломает: «уже передан» — и на месте кнопки строка состояния', async () => {
    const said =
      'лид уже передан телемаркетологу: Kommo — запись ждёт задачи, ' +
      'Telegram — ещё не отправлено; повтор ничего не меняет';
    let refused = false;
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': () => ({ body: refused ? handed(PENDING) : WAITING }),
      [`POST ${PATH}`]: () => {
        refused = true;
        return { status: 409, body: { detail: said } };
      },
    });
    const user = userEvent.setup();
    await opened();

    await user.click(screen.getByRole('button', { name: BUTTON }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Передать' }),
    );

    const card = await screen.findByRole('region', { name: 'Передача в CRM' });
    expectStatus(card, PENDING, 'Kommo — запись ждёт задачи', 'Telegram — ещё не отправлено');
    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
    const repeated =
      'Передача уже записана. На момент повтора — Kommo — запись ждёт задачи, ' +
      'Telegram — ещё не отправлено; повтор ничего не меняет';
    expect(await within(card).findByText(repeated)).toBeInTheDocument();
    expect(screen.getAllByText(repeated)).toHaveLength(2);
  });

  it.each([true, false])('ответ POST потерян, запись при перечитывании — %s', async (saved) => {
    let sent = 0;
    let checked = false;
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': () => {
        if (sent > 0) checked = true;
        return { body: checked && saved ? handed(CONFIRMED) : WAITING };
      },
    });
    const served = vi.mocked(globalThis.fetch).getMockImplementation();
    vi.mocked(globalThis.fetch).mockImplementation((input, init) => {
      if (init?.method !== 'POST') return served!(input, init);
      sent += 1;
      return Promise.reject(new TypeError('Failed to fetch'));
    });
    const user = userEvent.setup();
    await opened();
    await user.click(screen.getByRole('button', { name: BUTTON }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Передать' }),
    );

    await waitFor(() => expect(checked).toBe(true));
    const unknown = /Исход запроса передачи неизвестен/;
    if (saved) {
      const card = await screen.findByRole('region', { name: 'Передача в CRM' });
      expectStatus(card, CONFIRMED, DEAL, ACCEPTED);
      await waitFor(() => expect(screen.queryAllByText(unknown)).toHaveLength(0));
      expect(card).not.toHaveTextContent('Failed to fetch');
      expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
    } else {
      const card = screen.getByRole('region', { name: 'Ответ ждёт человека' });
      expect(await within(card).findByText(unknown)).toBeInTheDocument();
      expect(screen.getAllByText(unknown)).toHaveLength(2);
      expect(card).not.toHaveTextContent('Передача записана');
    }
    expect(screen.queryByText('Запрос передачи отклонён')).not.toBeInTheDocument();
    expect(sent).toBe(1);
  });

  it('после обработки по расписанию карточка больше не сообщает об ожидании', async () => {
    let saved = false;
    const recorded = serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': () => ({ body: saved ? handed(CONFIRMED) : WAITING }),
      [`POST ${PATH}`]: () => {
        saved = true;
        return { body: { ...DONE, queued: false } };
      },
    });
    const user = userEvent.setup();
    await opened();
    await user.click(screen.getByRole('button', { name: BUTTON }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Передать' }),
    );

    const card = await screen.findByRole('region', { name: 'Передача в CRM' });
    expectStatus(card, CONFIRMED, DEAL, ACCEPTED);
    expect(
      await within(card).findByText('Передача записана. Ответ больше не ждёт человека.'),
    ).toBeInTheDocument();
    expect(screen.queryAllByText(/Передача ждёт обработки/)).toHaveLength(0);
    expect(screen.getByText(/При регистрации задача не попала в очередь/)).toBeInTheDocument();
    expect(posts(recorded.calls)).toHaveLength(1);
  });

  it('пока запрос идёт, кнопка занята — второе нажатие не уходит', async () => {
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': { body: WAITING },
    });
    const served = vi.mocked(globalThis.fetch).getMockImplementation();
    let answer: (response: Response) => void = () => undefined;
    let sent = 0;
    vi.mocked(globalThis.fetch).mockImplementation((input, init) => {
      if (init?.method !== 'POST') return served!(input, init);
      sent += 1;
      return new Promise<Response>((resolve) => (answer = resolve));
    });
    const user = userEvent.setup();
    await opened();

    await user.click(screen.getByRole('button', { name: BUTTON }));
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Передать' }),
    );

    const busy = await screen.findByRole('button', { name: BUTTON });
    await waitFor(() => expect(busy).toBeDisabled());
    await user.click(busy);
    expect(sent).toBe(1);
    // Ответ сервера — внутри `act`: уведомление и перерисовка — его следствия.
    await act(async () => {
      answer(
        new Response(JSON.stringify(DONE), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
      );
      await Promise.resolve();
    });
    // Под кнопкой и в уведомлении подтверждается только регистрация.
    await waitFor(() => expect(screen.getAllByText(RECORDED)).toHaveLength(2));
    const card = screen.getByRole('region', { name: 'Ответ ждёт человека' });
    expectStatus(card, PENDING, 'Kommo — запись ждёт задачи', 'Telegram — ещё не отправлено');
    expect(card).not.toHaveTextContent('сделка №');
    expect(card).not.toHaveTextContent(ACCEPTED);
    expect(sent).toBe(1);
  });

  it('передача уже есть — строка состояния вместо кнопки; сбой — янтарной плашкой', async () => {
    const failed: SalesHandoff = {
      ...PENDING,
      kommo: 'failed',
      kommo_words: 'отказ: ключ Kommo отклонён (HTTP 401) — выпустить новый',
      telegram: 'undelivered',
      telegram_words: 'не доставлено, повторов больше нет: бот заблокирован (HTTP 403)',
    };
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': { body: handed(failed) },
    });
    await opened();

    const card = screen.getByRole('region', { name: 'Передача в CRM' });
    expectStatus(
      within(card).getByRole('alert'),
      failed,
      `Kommo — ${failed.kommo_words}`,
      `Telegram — ${failed.telegram_words}`,
    );
    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
    // Ничего не ждёт человека — и закрывать нечего (`SalesClose.test.tsx`: у переданного лида,
    // чей ответ ждёт, «Закрыть без ответа» есть).
    expect(screen.queryByRole('button', { name: 'Закрыть без ответа' })).not.toBeInTheDocument();
  });

  it.each([
    {
      name: 'всё дошло',
      handoff: CONFIRMED,
      kommo: DEAL,
      telegram: ACCEPTED,
      trouble: false,
    },
    {
      name: 'отказ Kommo при успешной доставке в Telegram',
      handoff: { ...CONFIRMED, kommo: 'failed', kommo_words: 'отказ: нет прав' },
      kommo: 'Kommo — отказ: нет прав',
      telegram: ACCEPTED,
      trouble: true,
    },
    {
      name: 'сделка подтверждена, сообщение не доставлено',
      handoff: {
        ...CONFIRMED,
        telegram: 'undelivered',
        telegram_words: 'не доставлено, повторим по расписанию',
      },
      kommo: DEAL,
      telegram: 'Telegram — не доставлено, повторим по расписанию',
      trouble: true,
    },
    {
      name: 'исход Kommo неизвестен, Telegram принял сообщение',
      handoff: {
        ...CONFIRMED,
        kommo: 'unconfirmed',
        kommo_words: 'запись не подтверждена — проверить в Kommo руками',
      },
      kommo: 'Kommo — исход неизвестен — запись не подтверждена — проверить в Kommo руками',
      telegram: ACCEPTED,
      trouble: true,
    },
    {
      name: 'ручное закрытие без сделки',
      handoff: { ...CONFIRMED, kommo_words: 'передача закрыта руками, сделки нет' },
      kommo: 'Kommo — передача закрыта руками, сделки нет',
      telegram: ACCEPTED,
      trouble: false,
    },
    {
      name: 'Kommo ждёт повтора по расписанию',
      handoff: {
        ...CONFIRMED,
        kommo: 'retry',
        kommo_words: 'не ответил — повторяем по расписанию',
      },
      kommo: 'Kommo — не ответил — повторяем по расписанию',
      telegram: ACCEPTED,
      trouble: true,
    },
  ] satisfies Array<{
    name: string;
    handoff: SalesHandoff;
    kommo: string;
    telegram: string;
    trouble: boolean;
  }>)('$name', async ({ handoff, kommo, telegram, trouble }) => {
    const recorded = serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': { body: handed(handoff) },
    });
    await opened();
    const card = screen.getByRole('region', { name: 'Передача в CRM' });
    expectStatus(card, handoff, kommo, telegram);
    if (trouble) {
      expectStatus(within(card).getByRole('alert'), handoff, kommo, telegram);
    } else {
      expect(within(card).queryByRole('alert')).not.toBeInTheDocument();
    }
    expect(posts(recorded.calls)).toHaveLength(0);
  });

  it('лид ответил, ответ уже разобран, передачи нет — «Передать в CRM» без «Закрыть»; после подтверждения — передача', async () => {
    // Слово владельца 30.11.2026: ответ закрыли без ответа, а лида передают.
    const answered = {
      ...WAITING,
      card: { ...WAITING.card, state: 'replied' },
      incoming: [
        {
          ...REPLY,
          needs_review: false,
          review_reason: 'закрыт без ответа: админ@site-sample.com',
          reviewed_by: 'админ@site-sample.com',
          reviewed_at: '2026-10-26T09:00:00+00:00',
        },
      ],
    };
    let pressed = false;
    const recorded = serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': () => ({ body: pressed ? handed(SETTLED) : answered }),
      [`POST ${PATH}`]: () => {
        pressed = true;
        return { body: { ...DONE, released: [] } };
      },
    });
    const user = userEvent.setup();
    await opened();

    const card = screen.getByRole('region', { name: 'Передача в CRM' });
    expect(screen.queryByRole('region', { name: 'Ответ ждёт человека' })).not.toBeInTheDocument();
    expect(
      within(card).queryByRole('button', { name: 'Закрыть без ответа' }),
    ).not.toBeInTheDocument();
    await user.click(within(card).getByRole('button', { name: BUTTON }));
    const ask = await screen.findByRole('dialog');
    await user.click(within(ask).getByRole('button', { name: 'Передать' }));

    await expectSettled();
    const receipt = 'Передача записана. Задача поставлена в очередь продаж.';
    await waitFor(() => expect(screen.getAllByText(receipt)).toHaveLength(2));
    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
    expect(posts(recorded.calls)).toHaveLength(1);
  });

  it('лид отписался, ответ ждёт человека — закрытие доступно без передачи и POST', async () => {
    const unsubscribed = {
      ...WAITING,
      card: { ...WAITING.card, state: 'unsubscribed' },
    };
    const recorded = serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/5': { body: unsubscribed },
    });
    await opened();

    const card = screen.getByRole('region', { name: 'Ответ ждёт человека' });
    expect(within(card).getByText('Лид отписался. Передать его в CRM нельзя.')).toBeVisible();
    expect(within(card).getByRole('button', { name: 'Закрыть без ответа' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
    expect(posts(recorded.calls)).toHaveLength(0);
  });

  it.each([
    ['отписался — звонить нельзя', 'unsubscribed', 'unsubscribe'],
    ['ответа человека нет — только автоответ', 'waiting', 'auto_reply'],
  ])('%s: без ждущего ответа и без передачи карточки нет', async (_, state, kind) => {
    const quiet = {
      ...WAITING,
      card: { ...WAITING.card, state },
      incoming: [{ ...REPLY, kind, needs_review: false, review_reason: null }],
    };
    serve({ 'GET /api/auth/me': { body: ADMIN }, 'GET /api/threads/5': { body: quiet } });
    await opened();

    expect(screen.queryByRole('region', { name: 'Передача в CRM' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Ответ ждёт человека' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
  });

  it('у переписки доноров карточки нет', async () => {
    const donor = {
      ...WAITING,
      card: { ...WAITING.card, stage: 'donors', state: 'needs_review' },
      incoming: [{ ...REPLY, review_reason: null }],
    };
    serve({ 'GET /api/auth/me': { body: ADMIN }, 'GET /api/threads/5': { body: donor } });
    await opened();

    expect(screen.queryByRole('button', { name: BUTTON })).not.toBeInTheDocument();
  });

  it('без права отправки писем кнопка закрыта, и рядом сказано почему', async () => {
    serve({ 'GET /api/auth/me': { body: OPERATOR }, 'GET /api/threads/5': { body: WAITING } });
    await opened();

    expect(screen.getByRole('button', { name: BUTTON })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Закрыть без ответа' })).toBeDisabled();
    expect(
      screen.getByText(
        'Передаёт лида в CRM или закрывает переписку без ответа тот, у кого есть право ' +
          'отправки писем. Смотреть можно всем.',
      ),
    ).toBeInTheDocument();
  });
});

describe('итог задачи передачи — перечитыванием переписки', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });
  afterEach(() => vi.useRealTimers());

  it('пока Kommo или Telegram ждут задачи — перечитывать, но не дольше двух минут', () => {
    expect(settling(PENDING)).toBe(true);
    expect(settling({ ...PENDING, kommo: 'off' })).toBe(true);
    expect(settling(SETTLED)).toBe(false);
    expect(settling(null)).toBe(false);
    vi.setSystemTime(new Date(Date.parse(PENDING.at) + SETTLE_FOR_MS));
    expect(settling(PENDING)).toBe(false);
  });
});

describe('итог нажатия — только своей переписки', () => {
  it('при сбое очереди ожидание показывается до получения результата задачи', () => {
    const data = { ...DONE, queued: false, released: [21, 22] };
    const hand = { variables: 5, data, isPending: false, error: null } as unknown as HandMutation;
    expect(pressedOn(hand, 5)).toEqual({
      busy: false,
      said:
        'Передача записана. Задача не попала в очередь. Передача ждёт обработки по расписанию. ' +
        'С ожидания человека снято ответов — 2.',
      refusal: null,
      handoff: PENDING,
    });
    expect(pressedOn(hand, 5, CONFIRMED).said).toBe(
      'Передача записана. С ожидания человека снято ответов — 2.',
    );
  });

  it('нажатие в соседней переписке здесь не показывается: ни итог, ни отказ, ни занятая кнопка', () => {
    const pressed = { variables: 5, isPending: true, data: DONE, error: new Error('отказ') };
    const hand = pressed as unknown as HandMutation;

    expect(pressedOn(hand, 6)).toEqual({ busy: false, said: null, refusal: null, handoff: null });
    expect(pressedOn(hand, 5)).toEqual({
      busy: true,
      said: RECORDED,
      refusal: pressed.error,
      handoff: DONE.handoff,
    });
  });
});
