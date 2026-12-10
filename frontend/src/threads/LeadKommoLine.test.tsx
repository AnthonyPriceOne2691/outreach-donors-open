/**
 * Лид рекламодателя в Kommo на экране: строка состояния под перепиской и слова уведомлений кнопок.
 * Проверяется: сделка — ссылкой и номером, отказ и неподтверждённая запись — плашкой внимания, без
 * записи — ничего; «взять» и «ещё раз» говорят, что с Kommo, а не только с вебхуком.
 */

import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import type { LeadKommo } from '../api/thread';
import { renderWith } from '../test/render';
import { LeadKommoLine } from './LeadKommoLine';
import { sentSaid, takenSaid } from './leadSaid';

const AT = '2026-12-07T09:30:00+00:00';

function row(changes: Partial<LeadKommo> = {}): LeadKommo {
  return {
    id: 1,
    at: AT,
    reply_id: 61,
    state: 'done',
    words: 'сделка №9341',
    kommo_lead_id: 9341,
    deal_url: 'https://acme-test.kommo.com/leads/detail/9341',
    by: 'anna@site.example.test',
    ...changes,
  };
}

describe('строка «В Kommo»', () => {
  it('сделка — ссылкой, без плашки', () => {
    renderWith(<LeadKommoLine threadId={5} row={row()} />);
    const link = screen.getByRole('link', { name: 'сделка №9341' });
    expect(link).toHaveAttribute('href', 'https://acme-test.kommo.com/leads/detail/9341');
    expect(screen.getByText(/передал anna@site\.example\.test/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('отказ — плашкой внимания словами сервера', () => {
    renderWith(
      <LeadKommoLine
        threadId={5}
        row={row({ state: 'failed', words: 'отказ: ключ шлюза отклонён', deal_url: null })}
      />,
    );
    expect(screen.getByRole('alert')).toHaveTextContent('отказ: ключ шлюза отклонён');
  });

  it('записи нет — строки нет', () => {
    renderWith(<LeadKommoLine threadId={5} row={null} />);
    expect(screen.queryByText(/В Kommo/)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('слова кнопок лида', () => {
  it('«взять» при включённом Kommo говорит про сделку', () => {
    expect(
      takenSaid({ id: 1, reviewed_by: 'a', reviewed_at: AT, handoff: 'off', kommo: 'queued' }),
    ).toBe('Лид взят в работу: сделка в Kommo уходит задачей');
    expect(
      takenSaid({ id: 1, reviewed_by: 'a', reviewed_at: AT, handoff: 'off', kommo: 'done' }),
    ).toMatch(/уже есть — вторую не заводим/);
  });

  it('без Kommo — прежние слова про вебхук и CSV', () => {
    expect(takenSaid({ id: 1, reviewed_by: 'a', reviewed_at: AT, handoff: 'off' })).toBe(
      'Лид взят в работу. Передача в CRM не настроена — лид в выгрузке CSV',
    );
  });

  it('«ещё раз» — что с вебхуком и что с Kommo', () => {
    expect(sentSaid({ id: 1, job_id: 'lead-1-2026', kommo: 'queued' })).toBe(
      'Вебхук CRM поставлен; сделка в Kommo снова уходит задачей',
    );
    expect(
      sentSaid({
        id: 1,
        job_id: 'lead-1-2026',
        kommo: 'done',
        kommo_words: 'в Kommo не отправлено: сделка №9',
      }),
    ).toBe('Вебхук CRM поставлен; в Kommo не отправлено: сделка №9');
    expect(sentSaid({ id: 1, job_id: 'lead-1-2026' })).toBe('Передача в CRM поставлена');
    expect(sentSaid({ id: 1, job_id: '', kommo: 'later' })).toBe(
      'Сделка в Kommo снова уходит задачей',
    );
  });
});
