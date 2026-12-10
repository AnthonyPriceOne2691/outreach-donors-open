/**
 * «В отказ» — рядом с «Взять в работу», у лида рекламодателя, который ждёт человека.
 *
 * Слово владельца 25.11.2026: ответ с отказом («thanks, not interested») висел в
 * «Диалогах с рекламодателями» как «лид — ждёт человека», а снять его можно было только «Взять в
 * работу» — и лид уходил в CRM. Кнопка зовёт `POST /replies/{id}/lead/refuse`: лид перестаёт ждать
 * человека, в CRM и в выгрузку лидов не уходит, переписка — «лид в отказе». Кто и когда решил —
 * строкой «В отказе: …» под лентой и в пузыре ответа (`leadDecided`), как «В работе: …» у взятого.
 *
 * Нажатие — с подтверждением у кнопки, как «Закрыть без ответа» у продаж (`sales/SalesClose.tsx`):
 * вернуть лид из отказа экран не умеет. Итог — уведомлением, отказ — словами сервера, красным. Дальше
 * переписка, список и числа меню перечитываются по номеру переписки из нажатия: итог может прийти,
 * когда открыта уже соседняя. Перечитывание — своё, а не `useRereadThread` продаж: «Диалоги» не
 * знают экранов продаж (`.dependency-cruiser.cjs`, правило mail-does-not-know-sales).
 *
 * **Решения модели снимает человек.** Отказ по виду ответа (01.12.2026) и парковку лида (02.12.2026:
 * лиду пишет система — уточнение предложения, напоминание по таймеру или, с 10.12.2026, переспрос
 * пустого ответа) ставит модель теми же полями решения. У припаркованного лида — «Взять в работу»
 * и «В отказ», как у ждущего, у отказа модели — «Взять в работу»: сервер снимает её решение тем же
 * нажатием.
 */

import { Button } from '@mantine/core';
import { useMutation, useQueryClient } from '@tanstack/react-query';

import { refusalOf } from '../api/client';
import { refuseLead } from '../api/outreach';
import type { IncomingCard, ThreadState } from '../api/types';
import { ConfirmPopover } from '../components/ConfirmPopover';
import { formatDateTime } from '../format';
import { notify, refuse, settle } from '../notices';

const ASK = 'В отказ? Лид перестанет ждать человека и в CRM не уйдёт.';

/** Кто решил вместо человека — модель: отказ по виду ответа и парковку лида
 *  (`lead_decision.MODEL_BY` сервера). */
export const MODEL_BY = 'модель';

/** Отказ поставила модель (01.12.2026): его снимает человек — «Взять в работу» рядом со строкой. */
export function modelRefused(reply: IncomingCard): boolean {
  return reply.decision === 'refused' && reply.reviewed_by === MODEL_BY;
}

/** Слова парковки: уточнение, таймер, переспрос пустого ответа (`lead_decision.PARKED` сервера). */
const PARKED: ReadonlySet<string> = new Set(['clarified', 'timer', 'empty_asked']);

/** Лид припаркован моделью (02.12.2026): ему пишет система, и человека он не ждёт, — но и не решён
 *  им: «Взять в работу» и «В отказ» у него те же, что у ждущего. */
export function modelParked(reply: IncomingCard): boolean {
  return PARKED.has(reply.decision ?? '') && reply.reviewed_by === MODEL_BY;
}

/** Слово решения — состоянием переписки и началом строки «кто решил»; нет слова — взят в работу.
 *  Слово, которого экран ещё не знает (сервер новее), — тоже «в работе», а не падение. */
const DECISIONS: Partial<Record<string, { state: ThreadState; how: string }>> = {
  refused: { state: 'lead_refused', how: 'В отказе' },
  clarified: { state: 'lead_clarified', how: 'Уточнили предложение' },
  timer: { state: 'lead_timer', how: 'На таймере' },
  empty_asked: { state: 'lead_empty_asked', how: 'Пустой ответ, переспросили' },
};
const TAKEN = { state: 'lead_taken', how: 'В работе' } as const;

/** Решённый лид — состоянием переписки: значок ответа говорит теми же словами, что список. */
export function leadState(reply: IncomingCard): ThreadState {
  return (DECISIONS[reply.decision ?? ''] ?? TAKEN).state;
}

/** Кто и как решил лид — строкой. Одна на разбор под лентой (`ReplyDecision`) и пузырь ответа
 *  (`ThreadFeed`): «В работе» у лида в отказе или у письма системы было бы неправдой. */
export function leadDecided(reply: IncomingCard): string {
  const { how } = DECISIONS[reply.decision ?? ''] ?? TAKEN;
  const who =
    reply.reviewed_by === MODEL_BY ? 'решила модель по ответу' : (reply.reviewed_by ?? '');
  return `${how}: ${who}, ${formatDateTime(reply.reviewed_at)}`;
}

/** Кнопка в пузыре ответа лида, открывающая разбор под лентой. «Взять лид» — у ждущего и у решённого
 *  моделью: её отказ и парковку снимает человек. У взятого — передача в CRM ещё раз. У отказа
 *  человека решать нечего: в CRM его не передают, а кто и когда решил, пузырь и так говорит. */
export function leadPick(reply: IncomingCard): string | null {
  if (reply.reviewed_at === null || reply.reviewed_by === MODEL_BY) return 'Взять лид';
  return reply.decision === 'refused' ? null : 'Передача лида';
}

interface Pressed {
  threadId: number;
  replyId: number;
}

/** Ключ отказа в уведомлениях — свой у каждой переписки (`notices.ts`). */
const noticeOf = (threadId: number) => `thread-lead-refuse-${threadId}`;

/** Лид перестал ждать человека: меняются переписка, строка списка и числа меню. */
const changedBy = (threadId: number) => [['thread', String(threadId)], ['threads'], ['overview']];

export function useRefuseLead() {
  const queryClient = useQueryClient();
  const reread = (threadId: number) =>
    Promise.all(changedBy(threadId).map((queryKey) => queryClient.invalidateQueries({ queryKey })));
  return useMutation({
    mutationFn: ({ replyId }: Pressed) => refuseLead(replyId),
    onSuccess: async (_refused, { threadId }) => {
      settle(noticeOf(threadId));
      notify({ message: 'Лид в отказе: человека не ждёт, в CRM не ушёл', color: 'green' });
      await reread(threadId);
    },
    onError: async (failure, { threadId }) => {
      refuse(noticeOf(threadId), { title: 'Не отправили в отказ', message: refusalOf(failure) });
      // «Уже в работе» — переписка перечитывается: под лентой встанет, кто и когда его взял.
      await reread(threadId);
    },
  });
}

interface ButtonProps {
  /** По этому ответу идёт нажатие — своё или «Взять в работу». */
  busy: boolean;
  onConfirm: () => void;
}

export function RefuseButton({ busy, onConfirm }: ButtonProps) {
  return (
    <ConfirmPopover message={ASK} confirm="Отправить в отказ" onConfirm={onConfirm}>
      {(ask) => (
        <Button variant="default" className="press" loading={busy} onClick={ask}>
          В отказ
        </Button>
      )}
    </ConfirmPopover>
  );
}
