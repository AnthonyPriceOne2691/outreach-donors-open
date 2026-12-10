/** Итог кнопок лида рекламодателя словами — уведомлением после «Взять в работу» и «Передать в CRM
 *  ещё раз»: вебхук CRM и сделка в Kommo (`threads/LeadKommoLine.tsx`). Состояние записи в Kommo
 *  потом показывает строка под перепиской. */

import type { LeadSent, LeadTaken } from '../api/outreach';

/** Запись в Kommo снова в работе: задача в очереди или её возьмёт проход по расписанию. */
const MOVING: ReadonlySet<string> = new Set(['queued', 'later']);

export function takenSaid(taken: LeadTaken): string {
  const kommo = taken.kommo ?? null;
  if (kommo === null) {
    return taken.handoff === 'queued'
      ? 'Лид взят в работу и передаётся в CRM'
      : 'Лид взят в работу. Передача в CRM не настроена — лид в выгрузке CSV';
  }
  const hook = taken.handoff === 'queued' ? ', вебхук CRM поставлен' : '';
  if (MOVING.has(kommo)) return `Лид взят в работу: сделка в Kommo уходит задачей${hook}`;
  if (kommo === 'done') {
    return `Лид взят в работу${hook}. Сделка в Kommo по этой переписке уже есть — вторую не заводим`;
  }
  return `Лид взят в работу${hook}. Запись в Kommo по этой переписке — в строке под перепиской`;
}

export function sentSaid(sent: LeadSent): string {
  const kommo = sent.kommo ?? null;
  // Без Kommo — прежние слова: передача одна, вебхук.
  if (kommo === null) return 'Передача в CRM поставлена';
  const hook = sent.job_id !== '' ? 'Вебхук CRM поставлен' : '';
  if (MOVING.has(kommo)) {
    return hook
      ? `${hook}; сделка в Kommo снова уходит задачей`
      : 'Сделка в Kommo снова уходит задачей';
  }
  return hook ? `${hook}; ${sent.kommo_words ?? 'Kommo не тронут'}` : (sent.kommo_words ?? '');
}
