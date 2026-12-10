/**
 * Приёмка Этапа 2 по донору (сверка ТЗ 11.10.2026): порог по донору — рекламодатели
 * с контактами и доля тех, кому ушли письма.
 *
 * Типы — здесь, рядом с запросом: их читает только вид «Приёмка по донорам».
 */

import { request } from './client';
import type { CrawlRow } from './crawls';

/** Числа приёмки: найдено, переведено, с адресом, письмо ушло — и пройден ли порог ТЗ. */
export interface Tally {
  found: number;
  /** Из найденных — переведены в рекламодатели, которым пишем. */
  promoted: number;
  /** Из переведённых — с адресом в базе. */
  with_address: number;
  /** Из тех, что с адресом, — кому ушло письмо. */
  sent: number;
  /** Доля ушедших от тех, что с адресом; адресов нет — `null`. */
  sent_share: number | null;
  accepted: boolean;
}

/** Что нашёл обход донора (`crawl/findings.py`): домены его кандидатов по вердиктам и страницы
 *  со ссылками. Рекламодателей донора — «куплено» и ещё те, кому человек сказал «пишем». */
export interface Findings {
  /** «Куплено» скоринга без тех, кому человек сказал «не пишем». */
  bought: number;
  /** «Спорно» — все, и решённые, и ждущие человека. */
  pending: number;
  /** Из спорных — решённые человеком: «пишем» или «не пишем». */
  decided: number;
  skipped: number;
  /** «Кому не пишем»: домен из списка. */
  blocked: number;
  /** Разных страниц обхода со ссылкой на рекламодателя, которому пишем. */
  pages: number;
}

export interface DonorAcceptance {
  host: string;
  /** Последний обход донора — тем же видом, что на панели «Обход доноров». */
  crawl: CrawlRow | null;
  tally: Tally;
  findings: Findings;
  /** Донор-поставщик: его рекламодателей не трогаем, порог ему не задача. */
  supplier: boolean;
}

export interface AcceptanceView {
  /** Доноры этой страницы. */
  donors: DonorAcceptance[];
  /** Сколько обойдённых доноров всего; `limit` — на странице: по ним считаются страницы. */
  total: number;
  page: number;
  limit: number;
  /** Все доноры вместе, без поставщиков, — по разным доменам. Справочно: критерий ТЗ —
   *  по донору. */
  overall: Tally;
  /** Что нашли обходы всех доноров, кроме поставщиков, — суммой по донорам. */
  overall_findings: Findings;
  /** Пороги ТЗ — от сервера, а не копией чисел в экране. */
  target_with_address: number;
  target_sent_share: number;
}

export function fetchAcceptance(page = 1): Promise<AcceptanceView> {
  const tail = page > 1 ? `?page=${page}` : '';
  return request<AcceptanceView>(`/advertisers/acceptance${tail}`);
}
