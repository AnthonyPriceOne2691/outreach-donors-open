/**
 * Письмо лиду без человека в «Диалогах» (02.12.2026): ответ рекламодателя — их прайс или «вернёмся
 * позже», и система сама уточняет предложение или держит лид на таймере с одним напоминанием. Что за
 * письмо и что с ним, говорит сервер словами (`LeadLetterCard.words`), экран их не пересказывает:
 * в ленте переписки — строкой под ответом, по которому лид припаркован, в списке — меткой «лид не
 * ответил на таймер» с подсказкой. Уточнили предложение, лид на таймере и переспрос пустого ответа
 * список называет состоянием диалога (`lead_clarified`, `lead_timer`, `lead_empty_asked`) — второй
 * метки у них нет.
 *
 * Палитра и вид — те же, что у переадресации (`RedirectLine.tsx`, `AutoLetterWords.tsx`): серая —
 * ещё в пути или снято, зелёная — письмо ушло, жёлтая — не вышло.
 */

import { Badge, Group, Tooltip } from '@mantine/core';

import type { LeadLetterCard, LeadLetterKind, LeadLetterState } from '../api/leadLetterTypes';
import type { ThreadCard } from '../api/types';
import { AutoLetterWords } from './AutoLetterWords';

interface Label {
  title: string;
  color: string;
}

const DID_NOT_GO: Label = { title: 'не ушло', color: 'yellow' };

const LABELS: Record<LeadLetterKind, Partial<Record<LeadLetterState, Label>>> = {
  clarify: {
    pending: { title: 'уточним', color: 'gray' },
    letter: { title: 'уточним', color: 'gray' },
    sent: { title: 'уточнили', color: 'green' },
    cancelled: { title: 'уточнение снято', color: 'gray' },
    stopped: DID_NOT_GO,
  },
  timer: {
    pending: { title: 'на таймере', color: 'gray' },
    letter: { title: 'напомним', color: 'gray' },
    sent: { title: 'напомнили', color: 'green' },
    expired: { title: 'не ответил', color: 'yellow' },
    cancelled: { title: 'таймер снят', color: 'gray' },
    stopped: DID_NOT_GO,
  },
  empty: {
    pending: { title: 'переспросим', color: 'gray' },
    letter: { title: 'переспросим', color: 'gray' },
    sent: { title: 'переспросили', color: 'green' },
    cancelled: { title: 'переспрос снят', color: 'gray' },
    stopped: DID_NOT_GO,
  },
};

/** Письмо ещё не ушло: решение не окончательное, слова — приглушённые. */
const PENDING: ReadonlySet<string> = new Set<LeadLetterState>(['pending', 'letter']);

/** Метка вида и состояния; незнакомое слово сервера — им самим, серой меткой. */
export function leadLetterLabel(kind: string, state: string): Label {
  const known: Partial<Record<string, Partial<Record<string, Label>>>> = LABELS;
  return known[kind]?.[state] ?? { title: state, color: 'gray' };
}

interface LineProps {
  card: LeadLetterCard | null | undefined;
  /** Ответ ленты, под которым стоит строка: она — только под ответом, по которому лид припаркован. */
  replyId: number;
}

/** Лента переписки: метка и слова сервера — строкой под ответом лида. */
export function LeadLetterLine({ card, replyId }: LineProps) {
  if (!card || card.reply_id !== replyId) return null;
  const label = leadLetterLabel(card.kind, card.state);
  return (
    <Group
      gap={6}
      wrap="nowrap"
      align="flex-start"
      px="xs"
      role="note"
      aria-label="Письмо лиду без человека"
      data-lead-letter={`${card.kind}-${card.state}`}
    >
      <AutoLetterWords label={label} words={card.words} dimmed={PENDING.has(card.state)} />
    </Group>
  );
}

/** Лид не ответил и на напоминание и снова ждёт человека: так диалог не отличить от свежего
 *  ответа — список говорит почему. Человек решил лид — метка своё отслужила; лид ответил после
 *  срока — ждёт человека уже из-за ответа, а не из-за таймера. */
function timedOut(card: LeadLetterCard, thread: ThreadCard): boolean {
  if (card.kind !== 'timer' || card.state !== 'expired' || thread.state !== 'lead') return false;
  if (card.due_at === null || thread.last_reply_at === null) return true;
  return Date.parse(thread.last_reply_at) <= Date.parse(card.due_at);
}

/** Строка списка: метка рядом с состоянием диалога, слова сервера — в подсказке. */
export function LeadLetterBadge({ thread }: { thread: ThreadCard }) {
  const card = thread.lead_letter;
  if (!card || !timedOut(card, thread)) return null;
  return (
    <Tooltip label={card.words} multiline w={280} withArrow>
      <Badge
        variant="light"
        color="yellow"
        className="threadRowLeadLetter"
        style={{ flexShrink: 0 }}
        aria-label="Лид не ответил на таймер"
      >
        лид не ответил на таймер
      </Badge>
    </Tooltip>
  );
}
