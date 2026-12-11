/** Ответы сервера для тестов — выдуманные, в форме настоящих. Право `sales` — с 1.5:
 *  у админа всё, у оператора — в роли (решение владельца 01.10); `advertisers` — так же. */

import type { AlwaysView } from '../api/crawlAlways';
import type { Me, OverviewLetters, OverviewView, SignedIn, UserCard } from '../api/types';
import type { Answer } from './server';

export const ADMIN: Me = {
  id: 1,
  email: 'админ@site-sample.com',
  role: 'admin',
  permissions: [
    'advertisers',
    'donors',
    'prices',
    'run',
    'sales',
    'send',
    'senders',
    'settings',
    'spend',
    'usage',
    'users',
    'view',
  ],
  must_change_password: false,
  last_login_at: '2026-09-19T10:24:00+00:00',
  totp_enabled: false,
  totp_required: false,
};

export const OPERATOR: Me = {
  id: 2,
  email: 'оператор@site-sample.com',
  role: 'operator',
  permissions: ['advertisers', 'donors', 'prices', 'run', 'sales', 'settings', 'usage', 'view'],
  must_change_password: false,
  last_login_at: null,
  totp_enabled: false,
  totp_required: false,
};

/** Роль «Аутрич»: Этап 1, без рекламодателей, продаж и расхода. */
export const DONORS_ONLY: Me = {
  ...OPERATOR,
  id: 4,
  email: 'доноры@site-sample.com',
  role: 'donors',
  permissions: ['donors', 'prices', 'run', 'settings', 'view'],
};

/** Роль «Рекламодатели»: Этап 2, без доноров, продаж и расхода. */
export const ADVERTISERS_ONLY: Me = {
  ...OPERATOR,
  id: 5,
  email: 'рекламодатели@site-sample.com',
  role: 'advertisers',
  permissions: ['advertisers', 'prices', 'run', 'settings', 'view'],
};

export const NEWCOMER: Me = {
  ...OPERATOR,
  id: 3,
  email: 'новичок@site-sample.com',
  must_change_password: true,
};

export function card(user: Me, extra: Partial<UserCard> = {}): UserCard {
  return { ...user, overrides: {}, is_active: true, ...extra };
}

export function signedIn(user: Me): SignedIn {
  return { token: 'пропуск.' + String(user.id), token_type: 'bearer', expires_in_hours: 24, user };
}

export const TOKEN_KEY = 'outreach_donors_token';

/** Сводка главной. Числа выдуманные. */
export const OVERVIEW: OverviewView & { letters: { donors: OverviewLetters } } = {
  donors: {
    total: 1200,
    unchecked: 0,
    suitable: 900,
    accepted: 0,
    rejected: 0,
    with_email: 600,
    form_only: 100,
    written: 20,
    replied: 3,
    priced: 1,
    priced_fresh: 1,
  },
  waiting: {
    review: 400,
    review_runs: [18],
    prices: 1,
    leads: 0,
    forms: 100,
    advertisers: 0,
    niche: 0,
  },
  letters: {
    donors: { queued: 80, sent: 30, delivered: 10, bounced: 1 },
    advertisers: { queued: 0, sent: 0, delivered: 0, bounced: 0 },
  },
  last_run: {
    id: 18,
    status: 'done',
    country: 'us',
    keywords: 100,
    estimated_units: 15000,
    actual_units: 17000,
    estimate_error: 0.133,
    stats: null,
    started_at: '2026-09-23T16:21:00Z',
    alive_at: '2026-09-23T16:40:00Z',
    hosts: 500,
    reviewed: 0,
    disagreements: 0,
    queue: { pending: 400 },
    reason: null,
    started_by: null,
  },
  ahrefs_units: 40000,
  ahrefs_cap: 100000,
  ahrefs_since: '2026-10-21T00:00:00+00:00',
  ahrefs_by_key: true,
  serp_usd: '0.5000',
  transport: { name: 'null', real: false, problem: null },
  unbound_replies: 0,
};

/** Главная сама ходит за сторожем тишины и сводкой. Тест, который попадает
 *  на неё (после входа, смены пароля, в раме), записывает оба ответа: промах
 *  мимо записанных роняет тест, даже если экран проглотил его молча. Полоса
 *  тревог раздела «Продажи» спрашивает сторожа своим этапом — путь с параметром. */
export const HOME_ROUTES: Record<string, Answer> = {
  'GET /api/watchdog': { body: { alarms: [] } },
  'GET /api/watchdog?stage=sales': { body: { alarms: [] } },
  'GET /api/overview': { body: OVERVIEW },
};

/** Панель «К письму» под рекламодателями: переводить некого, адресов не ждут. */
/** Автокруг рекламодателей (`AutoRound`): рубильник включён, выключатель — нет, кругов не было. */
export const AUTO_ROUND_OFF = {
  available: true,
  switch: { enabled: false, letters: 100, set_by: null, set_at: null },
  last: null,
  ran_today: false,
  first: 'Сегодняшнего круга ещё не было: он начнётся в ближайшие минуты.',
  letters_min: 1,
  letters_max: 500,
};

export const PROMOTE_ROUTES: Record<string, Answer> = {
  'GET /api/crawls/units-stop': { body: null },
  'GET /api/advertisers/judge-pass': {
    body: {
      estimate: { cases: 0, lines: [], refusal: null },
      state: 'idle',
      done: 0,
      total: 0,
      by: null,
      ended_at: null,
      lines: [],
      why: null,
    },
  },
  // Числа советов судьи над очередью спорных (`JudgeApply`): очередь пуста — строки нет.
  'GET /api/advertisers/judge-apply': {
    body: { waiting: 0, skip: 0, write: 0, waiting_dr: 0, unclear: 0, stale: 0, without: 0 },
  },
  // «Судья сам, каждую ночь» (`JudgeNight`): полосы выключены, шага ещё не было.
  'GET /api/advertisers/judge-night': {
    body: {
      bands: [
        { band: 'skip', enabled: false, set_by: null, set_at: null },
        { band: 'write', enabled: false, set_by: null, set_at: null },
      ],
      last: null,
      ran_today: false,
      awaiting_promotion: 0,
      cap: 300,
    },
  },
  'GET /api/advertisers/promotion': {
    body: { ready: 0, fresh: 0, advertisers: 0, with_address: 0 },
  },
  'GET /api/advertisers/contacts': {
    body: { pending: 0, running: false, job_id: null, last: null, workers: 1 },
  },
  // Автокруг в «К письму» (`AutoRound`): выключен, кругов ещё не было.
  'GET /api/advertisers/auto-round': { body: AUTO_ROUND_OFF },
};

/** Сводка обхода в «Проверке» (`CrawlSummary`): доноров нет, ничего не идёт. */
export const EMPTY_CRAWL_SUMMARY = {
  counts: {
    status: { never: 0, queued: 0, running: 0, done: 0, partial: 0, refused: 0, stopped: 0 },
    price: { fresh: 0, stale: 0, none: 0 },
  },
  startable: 0,
  active: 0,
  workers: 4,
};

/** Страница вкладки «Обход доноров»: доноров нет, ничего не идёт. */
export const EMPTY_CRAWL_PAGE = {
  rows: [],
  total: 0,
  page: 1,
  limit: 50,
  counts: EMPTY_CRAWL_SUMMARY.counts,
  startable: 0,
  bulk_max: 10_000,
  workers: 4,
  typical_crawl_sec: 1500,
  max_pages: 1000,
};

/** Обход 24/7 на вкладке «Обход доноров» (`CrawlAlways`): рубильник включён, сам 24/7 — нет,
 *  ничего не пройдено. */
export const ALWAYS_OFF: AlwaysView = {
  available: true,
  enabled: false,
  set_at: null,
  set_by: null,
  threshold_pct: 0.1,
  recrawl_weak: false,
  waiting_for: null,
  counts: { new: 0, first: 0, deeper: 0, weak: 0, exhausted: 0, running: 0, total: 0 },
  pages: 0,
  words: 'на паузе',
  details: [],
  yields: [],
  done_at: null,
  part_pages: 10_000,
};

/** Очередь загрузки обхода на вкладке «Обход доноров» (`CrawlBacklog`): пусто — строки нет.
 *  Вкладка спрашивает её сама, как и обходы, ночной обход и 24/7. */
export const BACKLOG_ROUTES: Record<string, Answer> = {
  'GET /api/donors/import/backlog': { body: { waiting: 0, eta_sec: null, workers: 4 } },
  'GET /api/crawls/night': { body: { enabled: false, window_sec: 25_200, last: null } },
  'GET /api/crawls/always': { body: ALWAYS_OFF },
};

/** Панели над очередью рекламодателей и под ней: доноров для обхода нет, обходов не было,
 *  переводить некого. Экран спрашивает их сам, и тест другой карточки записывает их пустыми. */
export const CRAWL_ROUTES: Record<string, Answer> = {
  ...PROMOTE_ROUTES,
  ...BACKLOG_ROUTES,
  'GET /api/crawls/targets': {
    body: {
      donors: [],
      no_price: 0,
      stale_price: 0,
      supplier: 0,
      notes: ['Подходящих доноров в базе нет: сначала прогон Этапа 1.'],
      max_pages: 1000,
      workers: 4,
    },
  },
  'GET /api/crawls': { body: { rows: [], active: 0, workers: 4 } },
  'GET /api/crawls/summary': { body: EMPTY_CRAWL_SUMMARY },
  'GET /api/crawls/donors': { body: EMPTY_CRAWL_PAGE },
};

/** Карточка «Бизнесы ниши из выдачи» на «Рекламодателях»: решать некого. */
export const NO_NICHE: Record<string, Answer> = {
  'GET /api/advertisers/niche?page=1': {
    body: { rows: [], waiting: 0, total: 0, page: 1, limit: 20 },
  },
};

/** Ответ очереди проверки рекламодателей (`GET /api/advertisers`): без вариантов фильтров,
 *  `total` — по строкам. Что тесту важно — называет сам. */
export function reviewQueue(overrides: Record<string, unknown> = {}) {
  const rows = (overrides['rows'] ?? []) as readonly unknown[];
  return {
    rows,
    total: rows.length,
    page: 1,
    limit: 10,
    facets: {
      listed: rows.length,
      points: { total: rows.length, choices: [] },
      features: { total: rows.length, choices: [] },
    },
    waiting: 0,
    counts: {},
    ...overrides,
  };
}

/** Блоки «Исход неизвестен», «Доставка откладывается» и «Ждём ответа» на экране писем:
 *  зависших и откладываемых писем и переписок без ответа нет ни на одной вкладке. Экран
 *  спрашивает их на каждой вкладке сам, и тест, которому блоки не нужны, записывает пустые
 *  списки — промах мимо записанных роняет тест. */
export const NO_STUCK_LETTERS: Record<string, Answer> = {
  // Вкладки рекламодателей спрашивают и поиск адресов — строка «ждут адреса» своей вкладки
  // (`AddressLine`).
  'GET /api/advertisers/contacts?audience=links': {
    body: { pending: 0, running: false, job_id: null, last: null, workers: 1 },
  },
  'GET /api/advertisers/contacts?audience=niche': {
    body: { pending: 0, running: false, job_id: null, last: null, workers: 1 },
  },
  // «Ждём ответа» под очередью — переписки этапа без ответа (`AwaitingReplies`).
  'GET /api/threads?stage=donors&answered=false': { body: [] },
  'GET /api/threads?stage=advertisers&answered=false': { body: [] },
  'GET /api/letters/unknown': { body: { stage: 'donors', letters: [], after_minutes: 5 } },
  'GET /api/letters/unknown?stage=advertisers': {
    body: { stage: 'advertisers', letters: [], after_minutes: 5 },
  },
  'GET /api/letters/unknown?stage=advertisers&audience=niche': {
    body: { stage: 'advertisers', letters: [], after_minutes: 5 },
  },
  'GET /api/letters/deferred': { body: { stage: 'donors', letters: [], total: 0 } },
  'GET /api/letters/deferred?stage=advertisers': {
    body: { stage: 'advertisers', letters: [], total: 0 },
  },
  'GET /api/letters/deferred?stage=advertisers&audience=niche': {
    body: { stage: 'advertisers', letters: [], total: 0 },
  },
};
