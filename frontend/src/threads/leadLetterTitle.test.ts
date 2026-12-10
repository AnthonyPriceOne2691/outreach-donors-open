/**
 * Письма лиду рекламодателя без человека в ленте переписки (02.12.2026): уточнение предложения и
 * напоминание по таймеру названы тем, что они есть, а не «нашим ответом», хотя тоже идут ответом
 * на ответ лида. Номера шагов у экрана — те же, что у сервера (сверка —
 * `tests/test_lead_letter_steps.py`).
 */

import { describe, expect, it } from 'vitest';

import { CLARIFY_STEP, REMINDER_STEP } from '../api/leadLetterTypes';
import { letter } from '../test/threadFixtures';
import { letterTitle } from './ThreadFeed';

describe('письма лиду в ленте переписки', () => {
  it('названы по шагу, даже если у них есть ответ, на который они идут', () => {
    expect(letterTitle(letter({ step: CLARIFY_STEP, answers_reply_id: 61 }))).toBe(
      'уточнение предложения',
    );
    expect(letterTitle(letter({ step: REMINDER_STEP, answers_reply_id: 61 }))).toBe(
      'напоминание по таймеру',
    );
    expect(letterTitle(letter({ step: 100, answers_reply_id: 61 }))).toBe('наш ответ');
  });
});
