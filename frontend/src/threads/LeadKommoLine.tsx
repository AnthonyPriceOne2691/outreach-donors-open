/**
 * Лид рекламодателя в Kommo — строка под лентой переписки рекламодателя, где лид взят в работу при
 * включённой передаче (`ThreadView.lead_kommo`, сервер — `api/replies/lead_kommo_schemas.py`).
 *
 * «В Kommo <дата>: сделка №… · кто передал» — словами сервера; ссылка на сделку, если сервер её знает.
 * Отказ, повтор и неподтверждённая запись — янтарной плашкой: нужно внимание человека, а «Передать в
 * CRM ещё раз» у формы лида снова отправит отказавшую запись (сделку, которая есть, — нет).
 *
 * **Задача асинхронная.** Сразу после «взять в работу» запись ждёт задачи; пока ждёт, переписка
 * перечитывается раз в несколько секунд, но не дольше двух минут: дальше её возьмёт проход по
 * расписанию, и итог покажет следующее открытие переписки (так же, как у передачи продаж).
 */

import { Alert, Anchor, Text } from '@mantine/core';
import { useQuery } from '@tanstack/react-query';

import { fetchThread } from '../api/outreach';
import type { LeadKommo } from '../api/thread';
import { formatDateTime } from '../format';

/** Пока запись ждёт задачи, переписка перечитывается так часто… */
export const SETTLE_EVERY_MS = 4000;
/** …и не дольше этого от передачи: дальше запись берёт проход по расписанию. */
export const SETTLE_FOR_MS = 2 * 60 * 1000;

/** Состояния, на которые нужно внимание человека. */
const TROUBLE: ReadonlySet<string> = new Set(['retry', 'unconfirmed', 'failed']);

/** Запись ещё в пути: задача не отработала, и прошло меньше двух минут. */
export function settling(row: LeadKommo | null | undefined): boolean {
  if (row === null || row === undefined) return false;
  return row.state === 'pending' && Date.now() - Date.parse(row.at) < SETTLE_FOR_MS;
}

export function LeadKommoLine({
  threadId,
  row,
}: {
  threadId: number;
  row: LeadKommo | null | undefined;
}) {
  useQuery({
    queryKey: ['thread', String(threadId)],
    queryFn: () => fetchThread(threadId),
    enabled: settling(row),
    refetchInterval: SETTLE_EVERY_MS,
  });
  if (row === null || row === undefined) return null;
  const head = `В Kommo ${formatDateTime(row.at)}: `;
  const tail = ` · передал ${row.by}`;
  const words =
    row.deal_url !== null ? (
      <Anchor href={row.deal_url} target="_blank" rel="noreferrer" size="sm">
        {row.words}
      </Anchor>
    ) : (
      row.words
    );
  const line = (
    <Text size="sm">
      {head}
      {words}
      {tail}
    </Text>
  );
  return TROUBLE.has(row.state) ? (
    <Alert color="yellow" py={6} px="sm">
      {line}
    </Alert>
  ) : (
    line
  );
}
