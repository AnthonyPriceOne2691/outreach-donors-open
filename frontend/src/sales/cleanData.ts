/**
 * Очистка лидов гипотезы с экрана: ход нажатия, память задачи и итог задачи словами.
 *
 * **Перед запуском — вопрос серверу** (`GET /sales/clean`): платная ли проверка адресов и
 * сколько лидов ждут — на момент нажатия. Платная — окно расхода с этим числом, выдуманная —
 * сразу в очередь (`POST /sales/clean`).
 *
 * **Номер задачи экран помнит по гипотезе**: идущая очистка переживает перезагрузку, а
 * кончившуюся экран забывает — её итог виден, пока экран открыт, и не висит на вкладке
 * лидов неделю (столько очередь хранит итог задачи).
 */

import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';

import { cleanSalesLeads, readSalesClean } from '../api/sales';
import { leadReasonTitle } from '../api/salesLabels';
import type { SalesCleanReport, SalesCleanView } from '../api/salesCleanTypes';
import type { HypothesisCard } from '../api/salesTypes';
import { formatNumber } from '../format';
import { jobRestarted } from '../jobs/JobLine';
import { notify } from '../notices';
import { forget, remember, remembered } from '../storage';
import { momentWords } from './termWords';
import { dayWords } from './weeklyData';

/** Ключ всего раздела: после очистки устаревают и лиды, и счётчики гипотез. */
const SALES_QUERIES = ['sales'] as const;

/** Сколько лидов гипотезы возьмёт очистка — числом сервера (`waiting`, условие прохода): новый
 *  лид с первым ответом `unknown` ждёт дня перепроверки и в это число не входит. Записанные
 *  ответы тестов числа не несут — тогда «новые» и «готовые» на перепроверку. */
export function waitingOf(card: HypothesisCard): number {
  return card.waiting ?? card.leads.new + (card.recheck ?? 0);
}

/** Где экран помнит номер очистки гипотезы. */
export function cleanJobKey(hypothesis: number): string {
  return `sales:last-clean:${hypothesis}`;
}

/** Ход очистки гипотезы: вопрос серверу, окно расхода, постановка, память задачи. Отказ —
 *  одним местом: в окне, пока оно открыто (`startError`), иначе под кнопкой (`refusal`). */
export function useCleaning(hypothesis: number) {
  const client = useQueryClient();
  const key = cleanJobKey(hypothesis);
  const [jobId, setJobId] = useState<string | null>(() => remembered(key));
  const [paid, setPaid] = useState<SalesCleanView | null>(null);
  const start = useMutation({
    mutationFn: () => cleanSalesLeads({ hypothesis_id: hypothesis }),
    onSuccess: (queued) => {
      setPaid(null);
      setJobId(queued.job_id);
      remember(key, queued.job_id);
      // Номер очистки гипотезы постоянный: строка с ним уже знает исход прежней очистки и
      // сама больше не спрашивает — без этого показала бы прежний итог.
      void jobRestarted(client, queued.job_id);
      notify({ message: 'Очистка ушла в очередь задач', color: 'green' });
    },
  });
  const ask = useMutation({
    mutationFn: () => readSalesClean(hypothesis),
    onSuccess: (view) => {
      // Пока смотрели, лидов очистил кто-то другой: окна «до 0 запросов» нет — экран
      // перечитывает раздел, и строка очистки уходит сама.
      if (view.waiting === 0) void client.invalidateQueries({ queryKey: SALES_QUERIES });
      else if (view.paid) setPaid(view);
      else start.mutate();
    },
  });
  return {
    jobId,
    /** Сервер сказал «платно» и назвал число — открыто окно расхода. */
    paid,
    /** Нажатие ждёт сервера без окна; с окном ждёт кнопка окна (`starting`). */
    busy: ask.isPending || (start.isPending && paid === null),
    starting: start.isPending,
    startError: start.error,
    refusal: ask.error ?? (paid === null ? start.error : null),
    press: () => {
      start.reset();
      ask.mutate();
    },
    confirm: () => start.mutate(),
    /** Пока постановка идёт, окно не закрывается: её отказ иначе не увидели бы нигде. */
    cancel: () => {
      if (start.isPending) return;
      start.reset();
      setPaid(null);
    },
    /** Задача кончилась: лиды и счётчики — заново, номер — забыть. */
    finished: () => {
      forget(key);
      void client.invalidateQueries({ queryKey: SALES_QUERIES });
    },
  };
}

/** Отказы — словами фильтра лидов, частые первыми: «дубль — 2, негодный адрес — 1». */
function reasonsOf(rejected: Record<string, number>): string {
  const named = Object.entries(rejected)
    .filter(([, count]) => count > 0)
    .sort(([, a], [, b]) => b - a)
    .map(([code, count]) => `${leadReasonTitle(code)} — ${formatNumber(count)}`);
  return named.length > 0 ? ` (${named.join(', ')})` : '';
}

/** Hunter «ещё проверяет» — своим числом и сроком: перепроверка идёт сама, а не «следующей
 *  очисткой». */
function checkingWords(found: Partial<SalesCleanReport>): string[] {
  const checking = found.still_checking ?? 0;
  if (checking === 0 || typeof found.again_at !== 'string') return [];
  return [
    `Hunter ещё проверяет адрес — ${formatNumber(checking)}: перепроверка пойдёт сама около ` +
      `${momentWords(found.again_at)}.`,
  ];
}

/** Кто ждёт и почему — после чисел: «ещё проверяет», держателя компании, день перепроверки
 *  неподтверждённых, остановка платной части или повтор непроверенных следующей очисткой. */
function waitingWords(found: Partial<SalesCleanReport>): string[] {
  const said: string[] = checkingWords(found);
  const held = found.awaiting_holder ?? 0;
  if (held > 0) {
    said.push(
      `Ждут: компанию держит непроверенный лид другой гипотезы — ${formatNumber(held)}. ` +
        'Hunter за них не платился, их решит очистка гипотезы держателя — она названа у лида.',
    );
  }
  if ((found.unconfirmed ?? 0) > 0 && typeof found.recheck_on === 'string') {
    said.push(
      'Адрес не подтверждён — к письмам такие лиды не идут: очистка проверит их ' +
        `снова не раньше ${dayWords(found.recheck_on)}, второй такой ответ отклонит лида.`,
    );
  }
  if (typeof found.stopped === 'string') {
    said.push(
      `Платная часть остановлена: ${found.stopped} — непроверенные остались в прежнем ` +
        'статусе, повторите очистку, когда причина снята.',
    );
  } else if ((found.unverified ?? 0) > 0) {
    said.push('Непроверенные остались в прежнем статусе — следующая очистка повторит их.');
  }
  return said;
}

/** Итог очистки одной строкой — из отчёта задачи: сколько проверено и куда ушло, сколько
 *  проверок стоили денег и почему платная часть остановилась, если остановилась. */
export function cleanLine(report: Record<string, unknown>): string {
  const found = report as Partial<SalesCleanReport>;
  const checked = found.checked ?? 0;
  if (checked === 0) return 'Лидов, ждущих очистки, не было — проверять нечего.';
  const rejected = found.rejected ?? {};
  const total = Object.values(rejected).reduce((sum, count) => sum + count, 0);
  const parts = [
    `Проверено ${formatNumber(checked)}: готово ${formatNumber(found.ready ?? 0)}, ` +
      `отклонено ${formatNumber(total)}${reasonsOf(rejected)}, ` +
      `не подтверждено ${formatNumber(found.unconfirmed ?? 0)}, ` +
      `не проверено ${formatNumber(found.unverified ?? 0)}.`,
  ];
  const paid = found.paid_units ?? 0;
  if (paid > 0) parts.push(`Платных проверок адреса: ${formatNumber(paid)}.`);
  return [...parts, ...waitingWords(found)].join(' ');
}
