/**
 * Письма лиду рекламодателя без человека (02.12.2026): уточнение предложения — ответ «их прайс»
 * или «не поняли, что мы предлагаем», — напоминание по таймеру «свяжемся позже» и переспрос
 * пустого ответа (10.12.2026). Все уходят неизменяемым текстом в ту же переписку, с её ящика,
 * своим проходом (`replies/lead_park.py` сервера). Типы — своим файлом, как у переадресации
 * (`redirectTypes.ts`): `types.ts` у своего потолка длины.
 */

/** Шаги писем в переписке — как у сервера (`letters/chain.py`, `CLARIFY_STEP`, `REMINDER_STEP`,
 *  `EMPTY_ASK_STEP`): лента называет письмо по шагу. Сверку с сервером держит
 *  `tests/test_lead_letter_steps.py`. */
export const CLARIFY_STEP = 400;
export const REMINDER_STEP = 500;
export const EMPTY_ASK_STEP = 600;

/** Какое письмо ведёт лид: `clarify` — уточнение предложения, `timer` — таймер с напоминанием,
 *  `empty` — переспрос пустого ответа. */
export type LeadLetterKind = 'clarify' | 'timer' | 'empty';

/** Где строка письма: `pending` — ждёт срока; `letter` — письмо ждёт отправки; `sent` — ушло;
 *  `expired` — на напоминание не ответили; `cancelled` — снято; `stopped` — письмо не ушло или не
 *  дошло (почему — в словах сервера). Сверку с сервером держит `tests/test_lead_letter_shown.py`. */
export type LeadLetterState = 'pending' | 'letter' | 'sent' | 'expired' | 'cancelled' | 'stopped';

/** Письмо лиду без человека в диалоге рекламодателя (`LeadLetterCard` сервера,
 *  `api/threads/auto_letters.py`): что за письмо и что с ним — словами сервера, экран показывает их
 *  как есть и своих правил не держит. */
export interface LeadLetterCard {
  kind: LeadLetterKind;
  state: LeadLetterState;
  /** Слова сервера одной строкой — показываются как есть. */
  words: string;
  /** Ответ, по которому лид припаркован: строка в ленте — под ним. */
  reply_id: number;
  /** Письмо строки — оно же в ленте переписки. Пусто — письма нет. */
  letter_id: number | null;
  /** Срок таймера. У уточнения пусто. */
  due_at: string | null;
}
