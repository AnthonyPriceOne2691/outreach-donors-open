/**
 * Список диалогов с фильтрами из адреса — один на оба вида: таблицу (`ThreadsPage`)
 * и колонку списка рядом с открытым диалогом (`ThreadsSplit`). Два вида одного
 * списка не должны расходиться в том, что считают найденным и как называют пустоту.
 */

import { useQuery } from '@tanstack/react-query';
import { useCallback, useMemo } from 'react';
import { useSearchParams } from 'react-router-dom';

import { listThreads } from '../api/outreach';
import type { ThreadCard, ThreadState } from '../api/types';
import { useSession } from '../auth/AuthProvider';
import { useTyped } from '../donors/useTyped';
import { formatNumber } from '../format';
import { inDialogs, unansweredByStage } from './threadAnswered';
import {
  inPart,
  NO_THREAD_FILTERS,
  readThreadFilters,
  roleOf,
  stateTitle,
  threadEmptiness,
  threadMatches,
  THREAD_STATE_KEYS,
  writeThreadFilters,
} from './threadFilters';
import type { ThreadFilters } from './threadFilters';

export const THREADS_QUERY_KEY = ['threads'] as const;

const sameSearch = (draft: string, committed: string) => draft.trim() === committed;

/** Состояния, в которых диалог ждёт человека: разобрать ответ, взять лида. */
const WAITS_FOR_PERSON: ReadonlySet<ThreadState> = new Set<ThreadState>([
  'needs_review',
  'lead',
  'sales_pending',
]);

/** Ждёт ли диалог человека — разобрать ответ, взять лида. */
export function waitsForPerson(state: ThreadState): boolean {
  return WAITS_FOR_PERSON.has(state);
}

const when = (moment: string | null) => (moment === null ? 0 : Date.parse(moment) || 0);

/**
 * Порядок списка: сначала ждущие человека, потом по последнему событию, новые выше.
 * До 09.10.2026 список шёл по номеру диалога, и ответ, ждущий разбора, стоял
 * ближе к концу списка (аудит экранов): ради ждущих экран и открывают.
 */
export function byAttention(a: ThreadCard, b: ThreadCard): number {
  const waits = Number(WAITS_FOR_PERSON.has(b.state)) - Number(WAITS_FOR_PERSON.has(a.state));
  if (waits !== 0) return waits;
  return when(b.last_event_at) - when(a.last_event_at) || b.id - a.id;
}

/** «Ждёт разбора · 1»: точка, как у фильтров доноров. */
export function counted(title: string, count: number): string {
  return `${title} · ${formatNumber(count)}`;
}

/**
 * Все диалоги в порядке экрана — для тех, кому фильтры не нужны (`ThreadsIntro`).
 * `refetchOnMount: false` — у читателя, который стоит рядом со списком и монтируется
 * заново на каждом переходе (`NextWaiting`): список рядом и так держит данные, а
 * свежими их держат действия — ответ и решение обновляют список сами.
 */
export function useSortedThreads(refetchOnMount = true) {
  const query = useQuery({ queryKey: THREADS_QUERY_KEY, queryFn: listThreads, refetchOnMount });
  const threads = useMemo(() => [...(query.data ?? [])].sort(byAttention), [query.data]);
  return { query, threads };
}

export type ThreadListState = ReturnType<typeof useThreadList>;

export function useThreadList() {
  const [params, setParams] = useSearchParams();
  // Без права этапа его состояние из адреса не сужает (П2, `readThreadFilters`).
  const { can } = useSession();
  const filters = useMemo(() => readThreadFilters(params, can), [params, can]);

  // Смена фильтра — замена записи в истории, а не новая: «назад» ведёт туда,
  // откуда пришли, а не по буквам поиска.
  const apply = useCallback(
    (patch: Partial<ThreadFilters>) =>
      setParams((current) => writeThreadFilters({ ...readThreadFilters(current, can), ...patch }), {
        replace: true,
      }),
    [setParams, can],
  );
  // Поиск печатают: в адрес он уходит после паузы в наборе, а список
  // сужается сразу — фильтр здесь по уже пришедшим строкам, сервер не ждут.
  const [search, setSearch] = useTyped(
    filters.search,
    (value) => apply({ search: value.trim() }),
    sameSearch,
  );

  // Новый массив на каждую отрисовку пересчитывал бы счётчики всегда: порядок и
  // список — один раз на ответ сервера (`useSortedThreads`). Список — части из адреса:
  // «Диалоги» без продаж, «Диалоги продаж» — только они (`inPart`).
  const { query, threads: all } = useSortedThreads();
  const side = useMemo(
    () => all.filter((thread) => inPart(thread, filters.part)),
    [all, filters.part],
  );
  // У доноров и рекламодателей — только переписки с ответом (`inDialogs`): без ответа они ждут
  // на «Письмах» своего этапа. Числа, фильтр и «всего» считаются по показанным; сколько не
  // показано и где они — строкой под списком (`UnansweredLine`).
  const threads = useMemo(() => side.filter(inDialogs), [side]);
  const silent = useMemo(() => unansweredByStage(side), [side]);
  const counts = useMemo(() => {
    const totals = new Map<ThreadState, number>();
    for (const thread of threads) {
      totals.set(thread.state, (totals.get(thread.state) ?? 0) + 1);
    }
    return totals;
  }, [threads]);

  const typed = { ...filters, search: search.trim() };
  const shown = threads.filter((thread) => threadMatches(thread, typed));
  // В списке — состояния, которые есть, и выбранное, даже если его нет:
  // иначе фильтр из адреса («лиды», когда лидов ноль) стоял бы пустым.
  const states = THREAD_STATE_KEYS.filter(
    (state) => (counts.get(state) ?? 0) > 0 || state === filters.state,
  );
  const empty =
    shown.length === 0
      ? threadEmptiness(typed, counts, threads.length, side.length - threads.length)
      : null;
  // Пункты фильтра состояния — с числами, «все» первым.
  const stateOptions = [
    { value: 'all', label: counted('все', threads.length) },
    ...states.map((state) => ({
      value: state,
      label: counted(stateTitle(state, filters.part), counts.get(state) ?? 0),
    })),
  ];
  const pickState = (value: string | null) =>
    apply({ state: THREAD_STATE_KEYS.find((state) => state === value) ?? null });
  // «Все» — без сужения: в адрес не пишется.
  const pickRole = (value: string) => apply({ role: roleOf(value) });
  // Сброс — фильтров, а не части: «Диалоги продаж» остаются диалогами продаж.
  const reset = () => {
    setSearch('');
    setParams(writeThreadFilters({ ...NO_THREAD_FILTERS, part: filters.part }), {
      replace: true,
    });
  };

  return {
    query,
    threads,
    /** Сколько диалогов в части — строк списка, переписки без ответа не в счёт; `undefined` —
     *  список ещё не пришёл. */
    total: query.data === undefined ? undefined : threads.length,
    /** Переписки части без ответа по этапам: их нет в списке, они ждут на «Письмах». */
    silent,
    filters,
    typed,
    search,
    setSearch,
    shown,
    empty,
    stateOptions,
    pickState,
    pickRole,
    reset,
  };
}
