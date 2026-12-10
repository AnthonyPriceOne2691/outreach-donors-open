/**
 * «В отказ» у лида рекламодателя — через весь экран переписки (`AppRoutes`), и разбор лида в отказе.
 *
 * Слово владельца 25.11.2026: ответ с отказом («thanks, not interested») висел в «Диалогах
 * с рекламодателями» как «лид — ждёт человека», а снять его можно было только «Взять в работу» — и
 * лид уходил в CRM. Проверяется: кнопка стоит рядом с «Взять в работу» и сначала спрашивает; в CRM
 * ничего не уходит; кто и когда решил — видно; отказ сервера — его словами. Решения модели — отказ
 * и парковку лида, которому пишет система (02.12.2026), — человек открывает из пузыря и снимает.
 * Сервер — записанные ответы; письма выдуманные, домены — `*.example.test`.
 */

import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AppRoutes } from '../App';
import type { ThreadView } from '../api/thread';
import type { IncomingCard, ThreadState } from '../api/types';
import { ADMIN, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import type { Answer, Recorded } from '../test/server';
import { serve } from '../test/server';
import { reply, threadWith } from '../test/threadFixtures';
import { leadState, modelParked } from './LeadRefuse';
import { ReplyDecision } from './ReplyDecision';

const PATH = '/api/replies/61/lead/refuse';
const WHO = 'anna@pricewatch.example';
const AT = '2026-11-25T09:30:00+00:00';

/** Ответ рекламодателя на оффер — лид, ждёт человека. */
const LEAD = reply({
  id: 61,
  from_email: 'partners@brand.example.test',
  raw_body: 'Thanks for the offer, but we are not interested right now.',
  subject: 'Re: Partnership',
  attachments: [],
  confidence: null,
  currency: null,
  placement: null,
  price_white: null,
  lead: true,
});

/** Тот же лид, отправленный человеком в отказ: решён, но не взят. */
const REFUSED = reply({ ...LEAD, reviewed_by: WHO, reviewed_at: AT, decision: 'refused' });

const CARD = threadWith().card;

const WAITING = threadWith({
  card: {
    ...CARD,
    host: 'brand.example.test',
    contact_email: LEAD.from_email,
    stage: 'advertisers',
    state: 'lead',
  },
  incoming: [LEAD],
});

const IN_REFUSAL: ThreadView = {
  ...WAITING,
  card: { ...WAITING.card, state: 'lead_refused' },
  incoming: [REFUSED],
};

/** Лид, решённый моделью: «кто» — модель, слово решения — `decision`. */
function byModel(decision: IncomingCard['decision'], state: ThreadState): ThreadView {
  const decided = { ...LEAD, reviewed_by: 'модель', reviewed_at: AT, decision };
  return { ...WAITING, card: { ...WAITING.card, state }, incoming: [decided] };
}

/** Переписка лида: до нажатия — `before` (ждёт человека), после — `after`; нажатие сервер
 *  встречает `answer`. */
function served(after: ThreadView, answer: Answer, before: ThreadView = WAITING): Recorded {
  let pressed = false;
  return serve({
    'GET /api/auth/me': { body: ADMIN },
    'GET /api/threads/8': () => ({ body: pressed ? after : before }),
    [`POST ${PATH}`]: () => {
      pressed = true;
      return answer;
    },
  });
}

async function opened() {
  renderWith(<AppRoutes />, '/threads/8');
  await screen.findByRole('heading', { name: 'brand.example.test' });
}

/** Что ушло на сервер записью — пути по порядку. */
function posted(recorded: Recorded): string[] {
  return recorded.calls.filter((call) => call.method === 'POST').map((call) => call.path);
}

/** «В отказ»: первое нажатие только спрашивает — последствие словами, на кнопке глагол; запрос
 *  уходит подтверждением. */
async function pressRefuse(recorded: Recorded) {
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: 'В отказ' }));
  const ask = await screen.findByRole('dialog');
  expect(ask).toHaveTextContent('В отказ? Лид перестанет ждать человека и в CRM не уйдёт.');
  expect(posted(recorded)).toEqual([]);
  await user.click(within(ask).getByRole('button', { name: 'Отправить в отказ' }));
}

describe('«В отказ» у лида рекламодателя', () => {
  beforeEach(() => localStorage.setItem(TOKEN_KEY, 'пропуск'));

  it('рядом с «Взять в работу»; после подтверждения — запрос, в CRM ничего, кто решил — видно', async () => {
    const recorded = served(IN_REFUSAL, { body: { id: 61, reviewed_by: WHO, reviewed_at: AT } });
    await opened();
    const card = screen.getByLabelText('Лид');
    expect(within(card).getByRole('button', { name: 'Взять в работу' })).toBeInTheDocument();

    await pressRefuse(recorded);

    expect(await screen.findByText('Лид в отказе: человека не ждёт, в CRM не ушёл')).toBeVisible();
    // Ни «взять», ни передачи в CRM — только отказ.
    expect(posted(recorded)).toEqual([PATH]);
    // Переписка перечитана: лид больше не ждёт, разбора под лентой нет, кто решил — в пузыре.
    expect(await screen.findByText(/^В отказе: anna@pricewatch\.example, /)).toBeInTheDocument();
    expect(screen.queryByLabelText('Лид')).not.toBeInTheDocument();
  });

  it('лид в отказе говорит, кто и когда, — без «взять» и «передать в CRM»', async () => {
    serve({ 'GET /api/auth/me': { body: ADMIN }, 'GET /api/threads/8': { body: IN_REFUSAL } });
    await opened();

    // Состояние переписки и значок ответа — одними словами; «в работе» нигде нет.
    expect(screen.getAllByText('лид в отказе')).toHaveLength(2);
    expect(screen.queryByText(/в работе/i)).not.toBeInTheDocument();
    expect(screen.getByText(/^В отказе: anna@pricewatch\.example, /)).toBeInTheDocument();
    // Решать больше нечего: ни разбора под лентой, ни кнопки в пузыре, которая его открывает.
    expect(screen.queryByLabelText('Лид')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Передача лида' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Взять лид' })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Передать в CRM ещё раз' }),
    ).not.toBeInTheDocument();
  });

  it('отказ сервера — его словами; переписка перечитана: видно, кто успел взять лид', async () => {
    const said = `Лид по ответу №61 уже в работе: взял ${WHO} 25.11.2026 09:30 UTC`;
    const taken: ThreadView = {
      ...WAITING,
      card: { ...WAITING.card, state: 'lead_taken' },
      incoming: [{ ...LEAD, reviewed_by: WHO, reviewed_at: AT }],
    };
    const recorded = served(taken, { status: 409, body: { detail: said } });
    await opened();

    await pressRefuse(recorded);

    expect(await screen.findByText(said)).toBeInTheDocument();
    expect(screen.getByText('Не отправили в отказ')).toBeInTheDocument();
    expect(posted(recorded)).toEqual([PATH]);
    expect(await screen.findByText(/^В работе: anna@pricewatch\.example, /)).toBeInTheDocument();
  });
});

describe('решения модели снимает человек', () => {
  beforeEach(() => localStorage.setItem(TOKEN_KEY, 'пропуск'));

  it('лиду пишет система: значок и строка «решила модель», в пузыре — «Взять лид», под лентой — оба решения', async () => {
    const parked = byModel('clarified', 'lead_clarified');
    const recorded = served(
      IN_REFUSAL,
      { body: { id: 61, reviewed_by: WHO, reviewed_at: AT } },
      parked,
    );
    await opened();

    // Состояние переписки и значок ответа — одними словами; человека лид не ждёт — разбора нет.
    expect(screen.getAllByText('лид — уточнили предложение')).toHaveLength(2);
    expect(
      screen.getByText(/^Уточнили предложение: решила модель по ответу, /),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText('Лид')).not.toBeInTheDocument();

    await userEvent.setup().click(screen.getByRole('button', { name: 'Взять лид' }));
    const card = screen.getByLabelText('Лид');
    expect(within(card).getByRole('button', { name: 'Взять в работу' })).toBeInTheDocument();
    await pressRefuse(recorded);

    expect(await screen.findByText('Лид в отказе: человека не ждёт, в CRM не ушёл')).toBeVisible();
    expect(posted(recorded)).toEqual([PATH]);
  });

  it('отказ модели: в пузыре — «Взять лид», под лентой — «Взять в работу», без второго отказа', async () => {
    const take = '/api/replies/61/lead';
    const recorded = serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads/8': { body: byModel('refused', 'lead_refused') },
      [`POST ${take}`]: { body: { id: 61, reviewed_by: WHO, reviewed_at: AT, handoff: 'off' } },
    });
    await opened();
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Взять лид' }));
    const card = screen.getByLabelText('Лид');
    expect(within(card).getByText(/^В отказе: решила модель по ответу, /)).toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: 'В отказ' })).not.toBeInTheDocument();
    await user.click(within(card).getByRole('button', { name: 'Взять в работу' }));

    await waitFor(() => expect(posted(recorded)).toEqual([take]));
  });

  it('на таймере — «решила модель», и решают его, как ждущего: «Взять в работу» и «В отказ»', async () => {
    const onTakeLead = vi.fn();
    renderWith(
      <ReplyDecision
        reply={reply({ ...LEAD, reviewed_by: 'модель', reviewed_at: AT, decision: 'timer' })}
        canReview
        busy={false}
        onConfirm={vi.fn()}
        onDecline={vi.fn()}
        refusal={null}
        onTakeLead={onTakeLead}
        onRefuseLead={vi.fn()}
        onSendLead={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText(/^На таймере: решила модель по ответу, /)).toBeInTheDocument();
    // Ведёт его письмо системы, а не человек: «его ведёт человек» было бы неправдой.
    expect(screen.queryByText(/его ведёт человек/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'В отказ' })).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Передать в CRM ещё раз' }),
    ).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Взять в работу' }));
    expect(onTakeLead).toHaveBeenCalledTimes(1);
  });
});

describe('пустой ответ, переспросили (10.12.2026)', () => {
  it('«решила модель», и решают его, как ждущего: «Взять в работу» и «В отказ»', async () => {
    const onTakeLead = vi.fn();
    const asked = reply({
      ...LEAD,
      reviewed_by: 'модель',
      reviewed_at: AT,
      decision: 'empty_asked',
    });
    expect(modelParked(asked)).toBe(true);
    expect(leadState(asked)).toBe('lead_empty_asked');
    renderWith(
      <ReplyDecision
        reply={asked}
        canReview
        busy={false}
        onConfirm={vi.fn()}
        onDecline={vi.fn()}
        refusal={null}
        onTakeLead={onTakeLead}
        onRefuseLead={vi.fn()}
        onSendLead={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(
      screen.getByText(/^Пустой ответ, переспросили: решила модель по ответу, /),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'В отказ' })).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Взять в работу' }));
    expect(onTakeLead).toHaveBeenCalledTimes(1);
  });
});

describe('разбор лида в отказе', () => {
  it('открытый — «В отказе», и в CRM его не передать, хоть право разбирать и есть', () => {
    renderWith(
      <ReplyDecision
        reply={REFUSED}
        canReview
        busy={false}
        onConfirm={vi.fn()}
        onDecline={vi.fn()}
        refusal={null}
        onTakeLead={vi.fn()}
        onRefuseLead={vi.fn()}
        onSendLead={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText(/^В отказе: anna@pricewatch\.example, /)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Передать в CRM ещё раз' }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Взять в работу' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'В отказ' })).not.toBeInTheDocument();
  });

  it('отказ модели — «решила модель», и «Взять в работу» его снимает', async () => {
    const onTakeLead = vi.fn();
    renderWith(
      <ReplyDecision
        reply={reply({ ...LEAD, reviewed_by: 'модель', reviewed_at: AT, decision: 'refused' })}
        canReview
        busy={false}
        onConfirm={vi.fn()}
        onDecline={vi.fn()}
        refusal={null}
        onTakeLead={onTakeLead}
        onRefuseLead={vi.fn()}
        onSendLead={vi.fn()}
        onClose={null}
      />,
    );

    expect(screen.getByText(/^В отказе: решила модель по ответу, /)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Передать в CRM ещё раз' }),
    ).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Взять в работу' }));
    expect(onTakeLead).toHaveBeenCalledTimes(1);
  });

  it('взятый — по-прежнему «В работе» и «Передать в CRM ещё раз»', () => {
    renderWith(
      <ReplyDecision
        reply={reply({ ...LEAD, reviewed_by: WHO, reviewed_at: AT })}
        canReview
        busy={false}
        onConfirm={vi.fn()}
        onDecline={vi.fn()}
        refusal={null}
        onTakeLead={vi.fn()}
        onRefuseLead={vi.fn()}
        onSendLead={vi.fn()}
        onClose={null}
      />,
    );

    expect(screen.getByText(/^В работе: anna@pricewatch\.example, /)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Передать в CRM ещё раз' })).toBeInTheDocument();
  });
});
