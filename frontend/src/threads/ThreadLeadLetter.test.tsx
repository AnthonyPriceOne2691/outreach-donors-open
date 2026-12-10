/**
 * Письмо лиду без человека в «Диалогах» (02.12.2026): ответ рекламодателя — их прайс или «вернёмся
 * позже», и система сама уточняет предложение или держит лид на таймере. Сервер говорит, что за
 * письмо и что с ним, словами (`LeadLetterCard`), экран показывает их как есть: в ленте — строкой
 * под ответом лида, в списке — меткой «лид не ответил на таймер», пока лид снова ждёт человека.
 * Письмо системы — не наш ответ: поле ответа под ответом лида открыто. Данные — выдуманные.
 */

import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import { AppRoutes } from '../App';
import { CLARIFY_STEP, REMINDER_STEP } from '../api/leadLetterTypes';
import type { LeadLetterCard, LeadLetterState } from '../api/leadLetterTypes';
import type { ThreadCard, ThreadState } from '../api/types';
import { ADMIN, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import { serve } from '../test/server';
import { letter, reply, threadWith } from '../test/threadFixtures';
import { LeadLetterLine, leadLetterLabel } from './LeadLetterLine';
import { answersReply } from './RedirectLine';

/** Поле ответа закрыто: письмо в ленте отвечает на тот ответ (`Composer`). */
const SHUT = 'Ответили — наше письмо в ленте выше.';

const CLARIFIED: LeadLetterCard = {
  kind: 'clarify',
  state: 'sent',
  words: 'Уточнили предложение — письмо ушло 02.12',
  reply_id: 61,
  letter_id: 77,
  due_at: null,
};

const TIMED_OUT: LeadLetterCard = {
  kind: 'timer',
  state: 'expired',
  words: 'Лид не ответил на таймер — снова ждёт человека: напомнили 09.12, ответа нет',
  reply_id: 61,
  letter_id: 78,
  due_at: '2026-12-16T12:00:00Z',
};

/** Рекламодатель прислал свой прайс, и система уточнила предложение. */
const THEIR_PRICE = reply({
  id: 61,
  attachments: [],
  from_email: 'editor@ads-site.example.test',
  raw_body: 'A sponsored article on our blog is $350.',
  price_white: null,
  currency: null,
  placement: null,
  subject: 'Re: Advertising',
  received_at: '2026-12-02T08:00:00+00:00',
});
const CLARIFICATION = letter({
  id: 77,
  step: CLARIFY_STEP,
  answers_reply_id: 61,
  subject: 'Re: Advertising',
  body: 'Hi, thank you for your reply. To clarify, we would like to place an advert.',
  sent_at: '2026-12-02T09:00:00+00:00',
  status: 'sent',
});

function card(state: ThreadState, leadLetter: LeadLetterCard | null): ThreadCard {
  return {
    ...threadWith().card,
    id: 9,
    host: 'ads-site.example.test',
    contact_email: 'editor@ads-site.example.test',
    stage: 'advertisers',
    state,
    lead_letter: leadLetter,
  };
}

async function openThread(leadLetter: LeadLetterCard | null) {
  localStorage.setItem(TOKEN_KEY, 'пропуск');
  serve({
    'GET /api/auth/me': { body: ADMIN },
    'GET /api/threads/9': {
      body: threadWith({
        card: card('lead_clarified', leadLetter),
        letters: [letter({ sent_at: '2026-11-30T09:00:00+00:00' }), CLARIFICATION],
        incoming: [THEIR_PRICE],
      }),
    },
  });
  renderWith(<AppRoutes />, '/threads/9');
  await screen.findByRole('heading', { name: 'ads-site.example.test' });
}

describe('письмо лиду — метка и слова сервера', () => {
  it('у каждого вида и состояния своя метка; незнакомое слово — им самим, серой меткой', () => {
    const states: LeadLetterState[] = ['pending', 'letter', 'sent', 'cancelled', 'stopped'];
    expect(
      states.map((state) => Object.values(leadLetterLabel('clarify', state)).join(' · ')),
    ).toEqual([
      'уточним · gray',
      'уточним · gray',
      'уточнили · green',
      'уточнение снято · gray',
      'не ушло · yellow',
    ]);
    expect(
      [...states, 'expired'].map((state) =>
        Object.values(leadLetterLabel('timer', state)).join(' · '),
      ),
    ).toEqual([
      'на таймере · gray',
      'напомним · gray',
      'напомнили · green',
      'таймер снят · gray',
      'не ушло · yellow',
      'не ответил · yellow',
    ]);
    expect(leadLetterLabel('timer', 'later')).toEqual({ title: 'later', color: 'gray' });
    expect(leadLetterLabel('other', 'sent')).toEqual({ title: 'sent', color: 'gray' });
  });

  it('письма лиду — не наш ответ: ни уточнение, ни напоминание поле ответа не закрывают', () => {
    expect(answersReply(CLARIFICATION, 61, null)).toBe(false);
    expect(answersReply(letter({ step: REMINDER_STEP, answers_reply_id: 61 }), 61, null)).toBe(
      false,
    );
    // Наш ответ на тот же ответ — по-прежнему ответ.
    expect(answersReply(letter({ step: 100, answers_reply_id: 61 }), 61, null)).toBe(true);
  });

  it.each([
    ['clarify', 'pending', 'Уточним предложение — письмо уйдёт ближайшим проходом', true],
    ['clarify', 'letter', 'Уточним предложение: ждёт рабочего времени получателей', true],
    ['clarify', 'sent', 'Уточнили предложение — письмо ушло 02.12', false],
    ['clarify', 'cancelled', 'Уточнение предложения снято: лид уже взят в работу', false],
    ['clarify', 'stopped', 'Уточнение предложения остановлено: письмо не дошло', false],
    ['timer', 'pending', 'Лид на таймере до 09.12 — напоминание ждёт срока', true],
    ['timer', 'letter', 'Напомним по таймеру — письмо уйдёт ближайшим проходом', true],
    ['timer', 'sent', 'Напомнили по таймеру 09.12 — ждём ответа лида до 16.12', false],
    ['timer', 'expired', 'Лид не ответил на таймер — снова ждёт человека', false],
    ['timer', 'cancelled', 'Таймер снят: с того же сайта ответили 03.12.2026', false],
    ['timer', 'stopped', 'Напоминание по таймеру остановлено: письмо не ушло', false],
  ] as const)('%s · %s — строка со словами сервера под ответом лида', (kind, state, words, dim) => {
    renderWith(<LeadLetterLine card={{ ...CLARIFIED, kind, state, words }} replyId={61} />);

    const line = screen.getByRole('note', { name: 'Письмо лиду без человека' });
    expect(line).toHaveAttribute('data-lead-letter', `${kind}-${state}`);
    expect(within(line).getByText(leadLetterLabel(kind, state).title)).toHaveClass(
      'mantine-Badge-label',
    );
    const said = within(line).getByText(words);
    expect((said.getAttribute('style') ?? '').includes('dimmed')).toBe(dim);
  });

  it('под другим ответом и без письма лиду строки нет', () => {
    renderWith(
      <>
        <LeadLetterLine card={CLARIFIED} replyId={62} />
        <LeadLetterLine card={null} replyId={61} />
      </>,
    );

    expect(screen.queryByRole('note', { name: 'Письмо лиду без человека' })).toBeNull();
  });
});

describe('письмо лиду в переписке', () => {
  it('строка — сразу под ответом лида, письмо — за ней; поле ответа открыто', async () => {
    await openThread(CLARIFIED);

    const line = screen.getByRole('note', { name: 'Письмо лиду без человека' });
    expect(within(line).getByText(CLARIFIED.words)).toBeInTheDocument();
    const bubble = screen.getByRole('article', { name: 'Наше письмо: уточнение предложения' });
    // Лента — по времени: ответ лида, под ним строка письма лиду, за ней само письмо.
    const feed = screen.getByLabelText('Переписка');
    const order = [...feed.querySelectorAll('article, [role="note"]')];
    expect(order.indexOf(line)).toBe(order.indexOf(bubble) - 1);
    expect(screen.queryByRole('article', { name: 'Наше письмо: наш ответ' })).toBeNull();
    // Уточнение ушло ответом на ответ лида, но это письмо системы: человек может ответить сам.
    expect(screen.queryByText(SHUT)).toBeNull();
    expect(screen.getByRole('textbox', { name: 'Текст ответа' })).toBeInTheDocument();
  });

  it('без письма лиду лента прежняя', async () => {
    await openThread(null);

    expect(screen.queryByRole('note', { name: 'Письмо лиду без человека' })).toBeNull();
  });
});

describe('письмо лиду в списке', () => {
  function openList(threads: ThreadCard[]) {
    localStorage.setItem(TOKEN_KEY, 'пропуск');
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/threads': { body: threads },
      'GET /api/replies/calibration': { body: { versions: [] } },
      'GET /api/replies/unbound?page=1': { body: { rows: [], total: 0, page: 1, limit: 20 } },
    });
    renderWith(<AppRoutes />, '/threads');
  }

  it('лид не ответил на таймер и снова ждёт человека — метка после состояния, слова в подсказке', async () => {
    // Последний ответ — тот, по которому лид встал на таймер: до срока ответа на напоминание.
    openList([{ ...card('lead', TIMED_OUT), last_reply_at: '2026-12-02T08:00:00Z' }]);

    const row = (await screen.findByText('ads-site.example.test')).closest('a')!;
    const badge = within(row).getByLabelText('Лид не ответил на таймер');
    expect(badge).toHaveTextContent('лид не ответил на таймер');
    expect(row.querySelector('.threadRowState')!.nextElementSibling).toBe(badge);
    await userEvent.hover(badge);
    expect(await screen.findByText(TIMED_OUT.words)).toBeInTheDocument();
  });

  it('лид уже решил человек, ответил после срока, таймер ещё идёт или письма лиду нет — метки нет', async () => {
    const late = { ...card('lead', TIMED_OUT), last_reply_at: '2026-12-17T10:00:00Z' };
    openList([
      card('lead_taken', TIMED_OUT),
      { ...late, id: 13, host: 'e.example.test' },
      { ...card('lead_timer', { ...TIMED_OUT, state: 'pending' }), id: 10, host: 'b.example.test' },
      { ...card('lead', { ...CLARIFIED, state: 'stopped' }), id: 11, host: 'c.example.test' },
      { ...card('lead', null), id: 12, host: 'd.example.test' },
    ]);

    await screen.findByText('ads-site.example.test');
    expect(document.querySelector('.threadRowLeadLetter')).toBeNull();
  });
});
