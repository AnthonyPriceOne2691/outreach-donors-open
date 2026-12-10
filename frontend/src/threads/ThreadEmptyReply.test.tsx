/**
 * Пустой ответ рекламодателя в «Диалогах» (10.12.2026): ответ пришёл без текста и вложений — под
 * ним строка «Письмо пришло без текста и вложений», а система, если переспрос включён,
 * переспрашивает лида: метка и слова сервера под ответом, письмо в ленте названо переспросом, поле
 * ответа открыто.
 * Данные — выдуманные, домены — `*.example.test`.
 */

import { screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it } from 'vitest';

import { AppRoutes } from '../App';
import { EMPTY_ASK_STEP } from '../api/leadLetterTypes';
import type { LeadLetterCard, LeadLetterState } from '../api/leadLetterTypes';
import type { IncomingCard, LetterCard, ThreadState } from '../api/types';
import { ADMIN, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import { serve } from '../test/server';
import { letter, reply, threadWith } from '../test/threadFixtures';
import { leadLetterLabel } from './LeadLetterLine';
import { answersReply } from './RedirectLine';
import { EMPTY_REPLY, letterTitle } from './ThreadFeed';

const ASKED: LeadLetterCard = {
  kind: 'empty',
  state: 'sent',
  words: 'Пустой ответ: система переспросила 10.12, ждём ответа',
  reply_id: 71,
  letter_id: 87,
  due_at: null,
};

/** Ответ лида — одна цитата нашего письма; система его переспросила. */
const EMPTY = reply({
  id: 71,
  attachments: [],
  from_email: 'editor@ads-site.example.test',
  raw_body:
    'On Mon, 7 Dec 2026 at 09:00, Max <max@offers.example.test> wrote:\n> Hi, a short note.',
  price_white: null,
  currency: null,
  placement: null,
  confidence: null,
  subject: 'Re: Advertising',
  received_at: '2026-12-10T08:00:00+00:00',
  lead: true,
  reviewed_by: 'модель',
  reviewed_at: '2026-12-10T08:05:00+00:00',
  decision: 'empty_asked',
  empty: true,
});

const ASK_LETTER = letter({
  id: 87,
  step: EMPTY_ASK_STEP,
  answers_reply_id: 71,
  subject: 'Re: Advertising',
  body: 'Hi, thank you for getting back to me. Your reply came through empty on my side.',
  sent_at: '2026-12-10T09:00:00+00:00',
  status: 'sent',
});

function opened(state: ThreadState, incoming: IncomingCard[], letters: LetterCard[]) {
  serve({
    'GET /api/auth/me': { body: ADMIN },
    'GET /api/threads/9': {
      body: threadWith({
        card: {
          ...threadWith().card,
          id: 9,
          host: 'ads-site.example.test',
          contact_email: 'editor@ads-site.example.test',
          stage: 'advertisers',
          state,
          lead_letter: state === 'lead_empty_asked' ? ASKED : null,
        },
        letters: [letter({ sent_at: '2026-12-07T09:00:00+00:00' }), ...letters],
        incoming,
      }),
    },
  });
  renderWith(<AppRoutes />, '/threads/9');
  return screen.findByRole('heading', { name: 'ads-site.example.test' });
}

describe('переспрос пустого ответа — метка и название письма', () => {
  it('у каждого состояния своя метка', () => {
    const states: LeadLetterState[] = ['pending', 'letter', 'sent', 'cancelled', 'stopped'];
    expect(
      states.map((state) => Object.values(leadLetterLabel('empty', state)).join(' · ')),
    ).toEqual([
      'переспросим · gray',
      'переспросим · gray',
      'переспросили · green',
      'переспрос снят · gray',
      'не ушло · yellow',
    ]);
  });

  it('письмо названо переспросом и ответом не считается: поле ответа под ответом лида открыто', () => {
    expect(letterTitle(ASK_LETTER)).toBe('переспрос пустого ответа');
    expect(answersReply(ASK_LETTER, 71, null)).toBe(false);
  });
});

describe('пустой ответ в переписке', () => {
  beforeEach(() => localStorage.setItem(TOKEN_KEY, 'пропуск'));

  it('под ответом — строка о пустом письме, за ней переспрос словами сервера; поле ответа открыто', async () => {
    await opened('lead_empty_asked', [EMPTY], [ASK_LETTER]);

    expect(screen.getByText(EMPTY_REPLY)).toBeInTheDocument();
    // Состояние переписки и значок ответа — одними словами; кто решил — модель.
    expect(screen.getAllByText('пустой ответ — переспросили')).toHaveLength(2);
    expect(
      screen.getByText(/^Пустой ответ, переспросили: решила модель по ответу, /),
    ).toBeInTheDocument();
    const line = screen.getByRole('note', { name: 'Письмо лиду без человека' });
    expect(line).toHaveAttribute('data-lead-letter', 'empty-sent');
    expect(within(line).getByText('переспросили')).toBeInTheDocument();
    expect(within(line).getByText(ASKED.words)).toBeInTheDocument();
    expect(
      screen.getByRole('article', { name: 'Наше письмо: переспрос пустого ответа' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Текст ответа' })).toBeInTheDocument();
  });

  it('ответ со словами — строки о пустом письме нет', async () => {
    const said = reply({ ...EMPTY, raw_body: 'We could do one article a month.', decision: null });
    await opened('lead', [{ ...said, reviewed_by: null, reviewed_at: null, empty: false }], []);

    expect(screen.queryByText(EMPTY_REPLY)).toBeNull();
  });
});
