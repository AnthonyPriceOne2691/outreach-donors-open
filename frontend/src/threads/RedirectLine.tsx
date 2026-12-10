/**
 * Переадресация в «Диалогах» (16.11.2026): ответ рекламодателя назвал другой адрес, и то же письмо
 * ушло или уйдёт туда в той же переписке. Слова — сервера (`RedirectCard.words`), экран их не
 * пересказывает: в шапке переписки — строкой под адресом, в списке — меткой с подсказкой.
 *
 * Состояние — меткой той же палитры, что состояние диалога (`api/labels.ts`): серая — ещё в пути,
 * зелёная — переслали, жёлтая — не вышло. Цветной мелкий текст на стекле не держит контраст, метка
 * держит, поэтому слова — обычным цветом, а пока письмо не ушло — приглушённым.
 */

import { Badge, Group, Tooltip } from '@mantine/core';

import { CLARIFY_STEP, EMPTY_ASK_STEP, REMINDER_STEP } from '../api/leadLetterTypes';
import { REDIRECT_STEP } from '../api/redirectTypes';
import type { RedirectCard, RedirectState } from '../api/redirectTypes';
import type { LetterCard } from '../api/types';
import { InfoHint } from '../components/InfoHint';
import { AutoLetterWords } from './AutoLetterWords';

const LABELS: Record<RedirectState, { title: string; color: string }> = {
  checking: { title: 'проверяем', color: 'gray' },
  waiting: { title: 'перешлём', color: 'gray' },
  sent: { title: 'переслали', color: 'green' },
  bounced: { title: 'не дошло', color: 'yellow' },
  stopped: { title: 'не переслали', color: 'yellow' },
  refused: { title: 'не переслали', color: 'yellow' },
};

/** Ещё в пути: решение не окончательное, слова — приглушённые. */
const PENDING: ReadonlySet<string> = new Set<RedirectState>(['checking', 'waiting']);

/** Переадресация жива: письмо на новый адрес — наш ответ на ответ, который этот адрес назвал. */
const ALIVE: ReadonlySet<string> = new Set<RedirectState>(['checking', 'waiting', 'sent']);

/** Письма лиду без человека — уточнение предложения, напоминание по таймеру (02.12.2026) и
 *  переспрос пустого ответа (10.12.2026). Идут ответом на ответ лида, но это письмо системы, а не
 *  наш ответ: человек может ответить и сам. */
const LEAD_LETTER_STEPS: ReadonlySet<number> = new Set([
  CLARIFY_STEP,
  REMINDER_STEP,
  EMPTY_ASK_STEP,
]);

/** Отвечает ли письмо на ответ `replyId` (поле ответа под ним тогда закрыто). Письмо переадресации
 *  диалога — только пока она жива: не дошло или снято — переадресация не состоялась, и отвечать
 *  дальше человеку. `answers_reply_id` у снятого письма сервер оставляет, поэтому судит состояние.
 *  Письмо лиду без человека ответом не считается никогда: поле ответа под ответом лида открыто. */
export function answersReply(
  letter: LetterCard,
  replyId: number,
  redirect: RedirectCard | null | undefined,
): boolean {
  if (letter.answers_reply_id !== replyId || LEAD_LETTER_STEPS.has(letter.step)) return false;
  if (!redirect || letter.step !== REDIRECT_STEP || letter.id !== redirect.letter_id) return true;
  return ALIVE.has(redirect.state);
}

/** Метка состояния; незнакомое слово сервера — им самим, серой меткой. */
export function redirectLabel(state: string): { title: string; color: string } {
  const known: Partial<Record<string, { title: string; color: string }>> = LABELS;
  return known[state] ?? { title: state, color: 'gray' };
}

interface Props {
  redirect: RedirectCard | null | undefined;
}

/** Шапка переписки: метка и слова сервера, пометка об адресе — в «i». */
export function RedirectLine({ redirect }: Props) {
  if (!redirect) return null;
  const label = redirectLabel(redirect.state);
  return (
    <Group gap={6} wrap="nowrap" align="flex-start" data-redirect={redirect.state}>
      <AutoLetterWords label={label} words={redirect.words} dimmed={PENDING.has(redirect.state)} />
      {redirect.note !== null ? (
        <InfoHint name="Пометка к переадресации" width={280}>
          {redirect.note}
        </InfoHint>
      ) : null}
    </Group>
  );
}

/** Строка списка: метка рядом с состоянием диалога, слова сервера — в подсказке. */
export function RedirectBadge({ redirect }: Props) {
  if (!redirect) return null;
  const label = redirectLabel(redirect.state);
  return (
    <Tooltip label={redirect.words} multiline w={280} withArrow>
      <Badge
        variant="light"
        color={label.color}
        className="threadRowRedirect"
        style={{ flexShrink: 0 }}
        aria-label={`Переадресация: ${label.title}`}
      >
        {label.title}
      </Badge>
    </Tooltip>
  );
}
