/**
 * Раскладка таблицы сайтов прогона: во что она умещается и что обрезается.
 *
 * Замеры стенда (1440 и 390 px): на 1440 при раскрытом меню таблице доставалось около 1 044 px —
 * шире, и «Итог» или «Решение» уезжали в прокрутку; теперь таблица — в окне «Сайты прогона»
 * (на 1440 ему 1 280 px, таблице в нём — 1 240, замер стенда 20.10). Предел — ширина таблицы в окне:
 * бейдж «судья отказал бы» шире прежнего запаса в 1 044 px на «Все» и на вкладке решения. На телефоне строка — карточкой, и длинное
 * в ней — целиком: наведения там нет, подсказка по наведению не открылась бы. На «На проверку»
 * причина целиком и в таблице: по ней решают; решённая строка — словами на месте кнопок.
 */

import { MantineProvider } from '@mantine/core';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';

import { serve } from '../test/server';
import { theme } from '../theme';
import type { SegmentSite, SegmentSitesPage, SiteTab } from './SegmentSitesApi';
import type { Held } from './SegmentSitesDecide';
import { columnsOf, minWidthOf, SegmentSitesTable } from './SegmentSitesTable';
import { Sites, sitesPoll } from './SegmentSites';
import { useSitesWindow } from './SegmentSitesView';
import { TAB_TITLES } from './SegmentSitesWords';
import type { SegmentRunRow } from './segmentApi';

/** Ширина таблицы в окне «Сайты прогона» на 1440 — замер стенда 20.10. */
const WINDOW_1440 = 1240;
const TABS: SiteTab[] = ['all', 'accept', 'review', 'would_reject', 'reject', 'pending', 'changed'];
/** Порог карточек — тот же, что у `phoneCards` в `styles/glass.css`. */
const PHONE = '(max-width: 47.99em)';

const REASON =
  'Отказ: справочник — списки чужих мастерских по городам, кнопка «добавить компанию» и отзывы, ' +
  'своей мебели не делает';
const QUOTE = 'Alle Möbeltischler in Ihrer Stadt finden und vergleichen';
const OUTCOME = 'адрес ещё не искали — найдёт продолжение прогона';

const site: SegmentSite = {
  id: 5,
  host: 'branchenbuch-moebel.example.test',
  page_url: 'https://branchenbuch-moebel.example.test/',
  page_title: 'Branchenbuch',
  keyword: 'möbel nach maß',
  lane: 'accept',
  verdict: 'reject',
  decided_by: 'model',
  decided_by_user: null,
  decided_at: '2026-10-12T08:05:00+00:00',
  reason: REASON,
  quote: QUOTE,
  unanswered: false,
  model: 'gpt-5-mini',
  undoable: false,
  judge_reason: null,
  outcome: {
    kind: 'not_searched',
    words: OUTCOME,
    lead_id: null,
    lead_status: null,
    lead_reason: null,
  },
  change: null,
};

const page: SegmentSitesPage = {
  run_id: 21,
  lane: 'all',
  decider: null,
  page: 1,
  limit: 50,
  total: 1,
  lanes: { all: 1, accept: 1, review: 0, would_reject: 0, reject: 0, pending: 0, changed: 0 },
  deciders: { rule: 0, model: 1, language: 0, human: 0, none: 0 },
  rows: [site],
};

/** Строки «на проверку»: решают по причине — она целиком и в таблице. */
const reviewed: SegmentSite = { ...site, id: 6, lane: 'review', outcome: null };
const second: SegmentSite = {
  ...site,
  id: 7,
  host: 'escuela-idiomas-sample.example.test',
  lane: 'review',
  reason: 'по тексту не понять: школа это или блог преподавателя',
  quote: 'Aprende inglés con nuestros grupos reducidos',
  outcome: null,
};

function screenOf(
  phone: boolean,
  {
    tab = 'all',
    held = {},
    rows,
  }: { tab?: SiteTab; held?: Record<number, Held>; rows?: SegmentSite[] } = {},
) {
  // Заглушку снимает `restoreAllMocks` после теста (`test/setup.ts`).
  vi.spyOn(window, 'matchMedia').mockImplementation((query: string) => ({
    matches: phone && query === PHONE,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  render(
    <MantineProvider theme={theme}>
      <MemoryRouter>
        <SegmentSitesTable
          tab={tab}
          page={
            tab === 'review'
              ? { ...page, lane: 'review', rows: rows ?? [reviewed, second] }
              : { ...page, rows: rows ?? page.rows }
          }
          decider={null}
          onDecider={() => {}}
          held={held}
          stale={false}
          onAct={() => {}}
        />
      </MemoryRouter>
    </MantineProvider>,
  );
}

describe('таблица сайтов прогона', () => {
  it.each(TABS)('вкладка «%s» умещается в окно на 1440 без прокрутки', (tab) => {
    expect(minWidthOf(columnsOf(tab))).toBeLessThanOrEqual(WINDOW_1440);
  });

  it('полоса — по самому длинному бейджу вкладки: «ещё не судили», «судья отказал бы»', () => {
    const lane = (tab: SiteTab) => columnsOf(tab)[1]?.width;

    expect(lane('pending')).toBe('9.5rem');
    expect([lane('all'), lane('would_reject'), lane('changed')]).toEqual([
      '10.5rem',
      '10.5rem',
      '10.5rem',
    ]);
    expect([lane('review'), lane('accept'), lane('reject')]).toEqual([
      '8.5rem',
      '8.5rem',
      '8.5rem',
    ]);
  });

  it('решение — у полос, где оно за человеком: «На проверку» и «Судья отказал бы»', () => {
    const titles = (tab: SiteTab) => columnsOf(tab).map((column) => column.title);

    expect(titles('review')).toContain('Решение');
    expect(titles('would_reject')).toContain('Решение');
    expect(titles('all')).not.toContain('Решение');
  });

  it('в таблице длинное — двумя строками, целиком — в подсказке', () => {
    screenOf(false);

    expect(screen.getByText(REASON)).toHaveAttribute('data-line-clamp', 'true');
    expect(screen.getByText(REASON)).toHaveAttribute('title', REASON);
    expect(screen.getByText(OUTCOME)).toHaveAttribute('data-line-clamp', 'true');
  });

  it('на «На проверку» причина — целиком: по ней решают; цитата — двумя строками', () => {
    screenOf(false, { tab: 'review' });

    const [reason] = screen.getAllByText(REASON);
    expect(reason).not.toHaveAttribute('data-line-clamp');
    expect(screen.getAllByText(`«${QUOTE}»`)[0]).toHaveAttribute('data-line-clamp', 'true');
  });

  it('решённая строка — словами на месте кнопок: «записываем…», потом «решено»', () => {
    // Строка, записанная сервером, — его ответ на месте прежней (`SegmentSites.rowsOf`).
    const written: SegmentSite = {
      ...second,
      lane: 'reject',
      decided_by: 'human',
      decided_by_user: 'seller@ours.example.test',
      reason: 'отказал человек',
      undoable: true,
      judge_reason: second.reason,
    };
    screenOf(false, {
      tab: 'review',
      rows: [reviewed, written],
      held: { 6: { site: reviewed, doing: 'accept' }, 7: { site: written, doing: null } },
    });

    // Строки тела таблицы: над ними — подписи колонок и строка фильтров.
    const [first, next] = screen.getAllByRole('row').filter((row) => row.closest('tbody'));
    expect(within(first!).getByText('принят — записываем…')).toBeInTheDocument();
    expect(within(first!).queryByRole('button')).toBeNull();
    expect(within(next!).getByText('решено: отсечён')).toBeInTheDocument();
    expect(within(next!).getByRole('button', { name: 'Отменить решение' })).toBeEnabled();
    // Записано сервером — полоса уже новая; пока пишется — прежняя.
    expect(within(next!).getByText('отсечён', { selector: '.mantine-Badge-label' }));
    expect(within(first!).getByText('на проверке', { selector: '.mantine-Badge-label' }));
  });

  it('на телефоне карточка показывает причину, цитату и итог целиком', () => {
    screenOf(true);

    for (const text of [REASON, `«${QUOTE}»`, OUTCOME]) {
      expect(screen.getByText(text)).not.toHaveAttribute('data-line-clamp', 'true');
    }
    expect(screen.getByText('по ключу «möbel nach maß»')).not.toHaveAttribute('data-truncate');
  });
});

describe('опрос списка сайтов', () => {
  const row: SegmentRunRow = {
    id: 21,
    created_at: '2026-10-12T08:00:00+00:00',
    finished_at: null,
    created_by: 'seller@ours.example.test',
    country: 'de',
    language: 'en',
    depth_pages: 2,
    keywords: 5,
    mode: 'enforce',
    stage: 'done',
    error: null,
    job_id: null,
  };

  function List() {
    const { view, go } = useSitesWindow(row.id);
    return <Sites run={row} view={view} go={go} />;
  }

  it.each([200, 409])('поздний ответ %i остаётся в исходном виде', async (status) => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const path = `/api/sales/segment/runs/${row.id}/sites`;
    const decision = `/api/sales/segment/candidates/${reviewed.id}/decision`;
    const other: SegmentSite = {
      ...second,
      page_url: `https://${second.host}/`,
      lane: 'pending',
      verdict: null,
      decided_by: null,
      decided_at: null,
      reason: null,
      quote: null,
      model: null,
    };
    const pending = `${TAB_TITLES.pending} · 1`;
    const written: SegmentSite = {
      ...reviewed,
      lane: 'accept',
      decided_by: 'human',
      undoable: true,
    };
    const refusal = 'Сайт уже рассмотрен другим сотрудником';
    let settled = false;
    const counts = () => ({
      ...page.lanes,
      all: 2,
      accept: settled && status === 200 ? 1 : 0,
      review: settled ? 0 : 1,
      reject: settled && status === 409 ? 1 : 0,
      pending: 1,
    });
    const recorded = serve({
      [`GET ${path}?lane=review&page=1`]: () => ({
        body: {
          ...page,
          lane: 'review',
          lanes: counts(),
          deciders: { ...page.deciders, model: settled ? 0 : 1 },
          total: settled ? 0 : 1,
          rows: settled ? [] : [reviewed],
        },
      }),
      [`GET ${path}?lane=pending&page=1`]: () => ({
        body: {
          ...page,
          lane: 'pending',
          lanes: counts(),
          deciders: { ...page.deciders, model: 0, none: 1 },
          total: 1,
          rows: [other],
        },
      }),
    });
    render(
      <QueryClientProvider client={client}>
        <MantineProvider theme={theme}>
          <MemoryRouter initialEntries={['/?sites_run=21&sites=review']}>
            <List />
          </MemoryRouter>
        </MantineProvider>
      </QueryClientProvider>,
    );

    const accept = await screen.findByRole('button', { name: 'Принять' });
    let release!: (response: Response) => void;
    const delayed = new Promise<Response>((resolve) => {
      release = resolve;
    });
    const fetchMock = vi.mocked(globalThis.fetch);
    fetchMock.mockImplementationOnce(() => delayed);
    await user.click(accept);
    expect(await screen.findByText('принят — записываем…')).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      decision,
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ accept: true }) }),
    );
    expect(client.isMutating()).toBe(1);
    await user.click(screen.getByRole('radio', { name: pending }));
    expect(await screen.findByTitle(other.host)).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: pending })).toBeChecked();
    expect(screen.queryByTitle(reviewed.host)).toBeNull();

    await act(async () => {
      settled = true;
      const body = status === 200 ? written : { detail: refusal };
      release(new Response(JSON.stringify(body), { status }));
      await delayed;
    });
    await waitFor(() => {
      expect(client.isMutating()).toBe(0);
      expect(client.isFetching()).toBe(0);
    });
    expect(await screen.findByRole('radio', { name: 'На проверку · 0' })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: pending })).toBeChecked();
    const accepted = `${TAB_TITLES.accept} · ${status === 200 ? 1 : 0}`;
    const rejected = `${TAB_TITLES.reject} · ${status === 409 ? 1 : 0}`;
    expect(screen.getByRole('radio', { name: accepted })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: rejected })).toBeInTheDocument();
    expect(screen.getByText('Показаны 1–1 из 1.')).toBeInTheDocument();
    const rows = screen.getAllByRole('row').filter((item) => item.closest('tbody'));
    expect(rows).toHaveLength(1);
    expect(within(rows[0]!).getByTitle(other.host)).toBeInTheDocument();
    expect(screen.queryByTitle(reviewed.host)).toBeNull();
    expect(screen.queryByText(refusal)).toBeNull();
    expect(screen.queryByText('Решение не записано')).toBeNull();

    await user.click(screen.getByRole('radio', { name: 'На проверку · 0' }));
    expect(
      await screen.findByText('Решать человеку нечего: сайтов на проверке нет.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'На проверку · 0' })).toBeChecked();
    expect(screen.queryByTitle(reviewed.host)).toBeNull();
    expect(screen.queryByTitle(other.host)).toBeNull();
    expect(screen.queryByText(refusal)).toBeNull();
    expect(screen.queryByText('Решение не записано')).toBeNull();
    const reads = recorded.calls.filter((call) => call.path === `${path}?lane=review&page=1`);
    expect(reads.length).toBeGreaterThanOrEqual(2);
  });

  it('идёт ли прогон — по очереди задач, как у хода прогона, а не по стадии строки', () => {
    // Готовый прогон продолжили («Найти адреса ещё …»): стадия — «готово», а проход идёт.
    expect(sitesPoll({ ...row, stage: 'done', active: true })).toBe(5000);
    // Задача умерла посреди судьи: стадия — «судья», а прогон стоит — опрашивать нечего.
    expect(sitesPoll({ ...row, stage: 'judge', active: false })).toBe(false);
    // Сервер старше хода прогона: поля `active` нет — по стадии.
    expect(sitesPoll({ ...row, stage: 'leads' })).toBe(5000);
    expect(sitesPoll({ ...row, stage: 'done' })).toBe(false);
  });
});
