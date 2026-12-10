/**
 * Экран «Расход» в тестах: ответ сервера и вход на экран — одни у тестов экрана
 * (`settings/UsagePage.test.tsx`) и капа Ahrefs (`settings/AhrefsCap.test.tsx`).
 */

import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { AppRoutes } from '../App';
import type { Me } from '../api/types';
import { ADMIN, TOKEN_KEY } from './fixtures';
import { renderWith } from './render';
import { serve } from './server';
import type { Recorded } from './server';

/** Ключ Ahrefs по снимку: свой лимит, цикл от обнуления 21-го, кап — весь лимит ключа.
 *  Числа выдуманные: лимиты настоящего ключа в публичный репозиторий не идут. */
export const AHREFS_KEY = {
  size: 50000,
  own_limit: true,
  key_used: 15000,
  workspace_limit: 500000,
  workspace_used: 120000,
  asked_at: '2026-10-16T11:05:00+00:00',
  cycle_start: '2026-10-21T00:00:00+00:00',
  next_reset: '2026-11-21T00:00:00+00:00',
  by_key: true,
  spent_by_us: 7000,
  cap: 50000,
  chosen: null as number | null,
  above_key: false,
  left: 35000,
  binding: 'key' as string | null,
  used_percent: 30,
  unknown: null as string | null,
  limits: { min: 1, max: 50000 } as { min: number; max: number } | null,
  changes: [] as unknown[],
};

/** Потолки модели до первого сохранения: в форме настроек сервера — общего нет, у продаж свой. */
export const LLM_CAPS = {
  scheme: 'env' as 'env' | 'parts',
  general: null as number | null,
  free_share: null as number | null,
  free: null as number | null,
  parts: [
    {
      part: 'sales',
      title: 'Продажи',
      share: null,
      limit: 10000000,
      spent: 300,
      left: 9999700,
      used_percent: 0,
    },
    {
      part: 'agent',
      title: 'Агент переписки',
      share: null,
      limit: null,
      spent: 200,
      left: null,
      used_percent: null,
    },
    {
      part: 'outreach',
      title: 'Аутрич',
      share: null,
      limit: null,
      spent: 100,
      left: null,
      used_percent: null,
    },
  ] as unknown[],
  spent: 600,
  saved: null as unknown,
  suggested: { general_tokens: 50000000, sales_share: 20, agent_share: 20, outreach_share: 30 },
  general_presets: [10000000, 20000000, 30000000, 50000000, 100000000, 200000000],
  share_step: 5,
  day_start: '2026-10-29T00:00:00+00:00',
  resets_at: '2026-10-30T00:00:00+00:00',
  reset_in: 'через 5 ч 12 мин (в 03:00 по Москве)',
  changes: [] as unknown[],
};

/** Учётка Hunter по снимку с общим счётом и наш потолок из настроек сервера. Числа выдуманные. */
export const HUNTER = {
  account: {
    plan: 'Team plan',
    reset_on: '2026-11-19',
    asked_at: '2026-10-16T11:05:00+00:00',
    credits: { used: 250.5, available: 1000, remaining: 749.5 } as {
      used: number;
      available: number;
      remaining: number;
    } | null,
    searches: { used: 250, available: 1000, remaining: 749 },
    verifications: { used: 501, available: 2000, remaining: 1499 },
    used_percent: 25,
  } as unknown,
  unknown: null as string | null,
  month: {
    cap: 1500 as number | null,
    problem: null as string | null,
    source: 'env' as 'env' | 'setting',
    spent: 300,
    left: 1200 as number | null,
    used_percent: 20 as number | null,
    since: '2026-10-01T00:00:00+00:00',
    most: 2000,
    changes: [] as unknown[],
  } as unknown,
};

/** Расход за месяц: юниты Ahrefs и выдача доноров, кап — весь лимит ключа. Числа выдуманные. */
export const SPENDING = {
  since: '2026-09-01T00:00:00+00:00',
  articles: [
    {
      provider: 'ahrefs',
      operation: 'batch_metrics',
      units: 7000,
      amount_usd: '0',
      calls: 10,
      stage: 'donors',
    },
    {
      provider: 'serp',
      operation: 'serp_search',
      units: 0,
      amount_usd: '0.4000',
      calls: 5,
      stage: 'donors',
    },
  ],
  stages: [
    {
      stage: 'donors',
      units_by_provider: { ahrefs: 7000 },
      amount_usd: '0.4000',
      calls: 15,
    },
  ],
  crawl: { cap_usd: null, spent_usd: '0' },
  units_by_provider: { ahrefs: 7000, llm: 1000 },
  amount_by_provider: { serp: '0.4000' },
  total_units: 8000,
  total_amount: '0.4000',
  ahrefs_left: 35000,
  ahrefs_key: AHREFS_KEY,
  llm_caps: LLM_CAPS,
  hunter: HUNTER,
  ahrefs_left_error: null,
  serp_left_usd: '50.00',
  serp_spent_by_us: '0.4000',
  serp_left_error: null,
};

interface Opening {
  /** Кто вошёл; по умолчанию — админ со всеми правами. */
  me?: Me;
  /** Свои ответы сервера поверх ответа экрана: смена капа, второе чтение расхода. */
  routes?: Parameters<typeof serve>[0];
  /** Адрес экрана, если не обычный. */
  path?: string;
}

function opened(spending: unknown, { me = ADMIN, routes = {} }: Opening, path: string): Recorded {
  localStorage.setItem(TOKEN_KEY, 'пропуск');
  const recorded = serve({
    'GET /api/auth/me': { body: me },
    'GET /api/usage': { body: spending },
    ...routes,
  });
  renderWith(<AppRoutes />, path);
  return recorded;
}

/** Открыть «Расход» и дождаться строки нашего капа — она есть всегда, и по ней видно, что
 *  ответ пришёл. */
export async function openUsage(
  spending: unknown = SPENDING,
  opening: Opening = {},
): Promise<Recorded> {
  const recorded = opened(spending, opening, opening.path ?? '/usage');
  await screen.findByText(/^Наш кап:/);
  return recorded;
}

/** Открыть «Расход» адресом и дождаться таблицы панели лимитов. */
export async function openLimitPanel(opening: Opening): Promise<Recorded> {
  const recorded = opened(SPENDING, opening, '/usage?view=panel');
  await screen.findByRole('table', { name: 'Панель лимитов' });
  return recorded;
}

/** Открыть вкладку «Статьи расхода» адресом и дождаться строки периода над плитками. */
export async function openArticles(
  spending: unknown = SPENDING,
  opening: Opening = {},
): Promise<Recorded> {
  const recorded = opened(spending, opening, '/usage?view=articles');
  await screen.findByText(/календарный месяц: плитки, этапы и статьи/);
  return recorded;
}

/** Раскрыть подробности карточки лимита («Подробнее»): свёрнутые не отрисованы. Карточка — по
 *  имени: «Ahrefs», «Hunter», «Модель». */
export async function openDetails(card: string): Promise<HTMLElement> {
  const group = screen.getByRole('group', { name: card });
  await userEvent.click(within(group).getByRole('button', { name: 'Подробнее' }));
  return group;
}
