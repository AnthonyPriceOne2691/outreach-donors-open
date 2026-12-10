/**
 * «Ждут адреса: N · найти» — общий поиск контактов в шапке таблицы доноров.
 *
 * Раньше это был блок «Контакты» над таблицей: объяснение лестницы, число
 * и кнопка. По замечанию 25.09.2026 адреса живут в карточке донора, а общий
 * поиск сжат до одной строки шапки. Пропасть бесследно он не может: это
 * единственная кнопка, которая ставит поиск всем принятым сразу.
 *
 * **Ждущих нет — строки нет.** Она не отрисовывается, а не прячется
 * атрибутом (`hidden` у компонентов Mantine не прячет, урок 21.09.2026).
 *
 * **Исход задачи — словами.** Поставленную здесь задачу ведёт `JobLine`;
 * упавшую или ждущую повтора прошлую сервер отдаёт сам, и она видна
 * с причиной, а не тишиной.
 *
 * **Та же строка — у рекламодателей Этапа 2** (06.10.2026): поиск у них тот же,
 * отличаются запросы (`ContactsSource`). Две копии строки разъехались бы на
 * первой правке.
 *
 * **«найти» — всем ждущим одним нажатием** (25.11.2026): просит столько, сколько
 * показывает число, до `SEARCH_ALL_MAX` сервера, — сначала сметой кредитов Hunter у кнопки
 * (`SearchBudget`). До этого нажатие брало сотню, и длинная очередь ждущих адреса
 * у рекламодателей требовала многих нажатий.
 */

import { Alert, Group, Text } from '@mantine/core';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';

import { refusalOf } from '../api/client';
import { fetchContactsBudget, fetchContactsState, searchContacts } from '../api/contacts';
import type { ContactsBudget } from '../api/contacts';
import type { ContactsQueued, ContactsState } from '../api/types';
import { useSession } from '../auth/AuthProvider';
import { formatNumber } from '../format';
import { JobLine, JobOutcome } from '../jobs/JobLine';
import { notify } from '../notices';
import { SearchBudget } from './SearchBudget';

export const CONTACTS_QUERY_KEY = ['contacts-state'] as const;

/** Чей поиск адресов: запросы и то, что перечитать, когда он кончился. */
export interface ContactsSource {
  queryKey: readonly unknown[];
  fetchState: () => Promise<ContactsState>;
  search: (body: { limit: number }) => Promise<ContactsQueued>;
  /** Смета по кредитам Hunter до «найти» (`SearchBudget`). */
  budget: (sites: number) => Promise<ContactsBudget>;
  /** У кого-то появились адреса — эти списки перечитываются. */
  refresh: readonly (readonly unknown[])[];
}

export const DONOR_CONTACTS: ContactsSource = {
  queryKey: CONTACTS_QUERY_KEY,
  fetchState: fetchContactsState,
  search: searchContacts,
  budget: fetchContactsBudget,
  refresh: [['donors']],
};

/** Отчёт прошлого прохода по ступеням: отношение «вошло» к «нашли» на каждой
 *  и есть проверка порядка ступеней, ради которого лестница так устроена. */
function passLine(last: Record<string, unknown> | null): string | null {
  if (last === null) return null;
  const counters = (last.counters ?? {}) as Record<string, number>;
  const walked = formatNumber(Number(last.walked ?? 0));
  const saved = formatNumber(Number(last.saved ?? 0));
  const paid = formatNumber(Number(counters.provider_entered ?? 0));
  const forms = formatNumber(Number(counters.form_only ?? 0));
  // Сайт не ответил — повтор по сроку, а не «адреса нет»: число отдельно.
  const silent = Number(counters.no_answer ?? 0);
  const tail = silent > 0 ? `, не ответили ${formatNumber(silent)} (повторим)` : '';
  return `Прошлый проход: доменов ${walked}, адресов ${saved}, платных запросов ${paid}, форм ${forms}${tail}.`;
}

interface PendingContacts {
  /** Строка шапки — `null`, когда ждущих нет. */
  control: ReactNode;
  /** Исход поиска и предупреждения — под шапкой, во всю ширину. */
  outcome: ReactNode;
  /** Вести задачу, поставленную не этой строкой (перевод в рекламодатели). */
  follow: (jobId: string) => void;
}

export function usePendingContacts(source: ContactsSource = DONOR_CONTACTS): PendingContacts {
  const { can } = useSession();
  const queryClient = useQueryClient();
  // Задача, поставленная с этого экрана. Её ведёт `JobLine`; до неё — та,
  // что сервер помнит сам.
  const [jobId, setJobId] = useState<string | null>(null);
  const { data } = useQuery({
    queryKey: source.queryKey,
    queryFn: source.fetchState,
    // Пока поиск идёт, спрашиваем чаще: человек смотрит на экран именно сейчас.
    refetchInterval: (query) => (query.state.data?.running ? 5_000 : false),
  });

  const start = useMutation({
    mutationFn: (sites: number) => source.search({ limit: sites }),
    onSuccess: async (queued) => {
      setJobId(queued.job_id);
      await queryClient.invalidateQueries({ queryKey: source.queryKey });
      notify({
        message: `Поиск поставлен в очередь. Ждут адреса: ${formatNumber(queued.pending)}.`,
        color: 'green',
      });
    },
    onError: (failure) =>
      notify({ title: 'Не поставили', message: refusalOf(failure), color: 'red' }),
  });

  // Кончилась задача — перечитать и число ждущих, и таблицу: у кого-то
  // появились адреса.
  const finished = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: source.queryKey });
    for (const key of source.refresh) void queryClient.invalidateQueries({ queryKey: key });
  }, [queryClient, source]);
  useFinishedElsewhere(data?.running, jobId !== null, finished);

  if (data === undefined) return { control: null, outcome: null, follow: setJobId };

  const running = data.running;
  const control =
    data.pending > 0 ? (
      <Group gap={6} wrap="nowrap" className="pendingContacts">
        <Text size="sm">
          ждут адреса: <b>{formatNumber(data.pending)}</b>
        </Text>
        {running && (
          <Text size="sm" c="dimmed">
            · идёт поиск
          </Text>
        )}
        {!running && can('run') && (
          <>
            <Text size="sm" c="dimmed" aria-hidden>
              ·
            </Text>
            <SearchBudget
              pending={data.pending}
              ask={source.budget}
              busy={start.isPending}
              onStart={(sites) => start.mutate(sites)}
            />
          </>
        )}
      </Group>
    ) : null;

  const lines: ReactNode[] = [];
  if (jobId !== null) {
    lines.push(<JobLine key="job" jobId={jobId} onFinished={finished} />);
  } else if (data.job && !SILENT.has(data.job.state)) {
    lines.push(<JobOutcome key="job" job={data.job} />);
  }
  if (running && data.workers === 0) {
    lines.push(
      <Alert key="workers" color="yellow" title="Задачу некому взять">
        Поиск поставлен, но воркеров на очереди нет — он не начнётся, пока их не поднимут.
      </Alert>,
    );
  }
  const last = running ? null : passLine(data.last);
  if (last !== null) {
    lines.push(
      <Text key="last" size="sm" c="dimmed">
        {last}
      </Text>,
    );
  }
  return { control, outcome: lines.length > 0 ? lines : null, follow: setJobId };
}

/** Поиск, поставленный не этой строкой (автопоиск после «принять», перевода или «пишем»), сервер
 *  показывает идущим. Кончился — перечитать то же, что после своего: иначе экран писем бизнесов
 *  ниши стоял с числами до поиска (29.10.2026). Свой поиск доводит до конца `JobLine`. */
function useFinishedElsewhere(running: boolean | undefined, own: boolean, finished: () => void) {
  const was = useRef(false);
  useEffect(() => {
    if (was.current && running === false && !own) finished();
    was.current = running === true;
  }, [running, own, finished]);
}

/** Исходы прошлой задачи, о которых под шапкой говорить нечего: удачный
 *  рассказан отчётом прохода, идущий — словами «идёт поиск» в самой строке. */
const SILENT: ReadonlySet<string> = new Set(['done', 'running']);
