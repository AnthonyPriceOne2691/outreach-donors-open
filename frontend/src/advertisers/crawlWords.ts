/**
 * Почему обход кончился и сколько это от потолка — словами строки обхода (23.10.2026): «частично:
 * N страниц» не говорило, почему не 1 000. Потолки — числами сервера (`config/crawl.py`), а не
 * копией в экране: числа нет (сервер старше экрана) — нет и слов с ним.
 */

import type { CrawlRow, CrawlSource, CrawlStopReason, CrawlRules } from '../api/crawls';
import { formatNumber, formatSeconds, plural } from '../format';

/** «1 000 страниц» — родительный: после «из» и «не больше». */
export function pagesOf(count: number): string {
  return `${formatNumber(count)} ${plural(count, 'страницы', 'страниц', 'страниц')}`;
}

/** «2 000 запросов» — родительный: после «из», «за последние» и «не больше». */
export function requestsOf(count: number): string {
  return `${formatNumber(count)} ${plural(count, 'запроса', 'запросов', 'запросов')}`;
}

/** Страницы против потолка: «380 из 1 000 страниц»; потолка нет — как было: «380 страниц».
 *  `short` — без слова «страниц»: рядом со значком в строке вкладки стоят ещё две кнопки. */
export function pagesOutOf({ pages, max_pages: ceiling }: CrawlRow, short?: boolean): string {
  if (short && ceiling > 0) return `${formatNumber(pages)} из ${formatNumber(ceiling)}`;
  if (ceiling > 0) return `${formatNumber(pages)} из ${pagesOf(ceiling)}`;
  return `${formatNumber(pages)} ${plural(pages, 'страница', 'страницы', 'страниц')}`;
}

const HOUR = 'час';

/** Срок словами: «час», «2 ч», «1 ч 30 мин», «45 мин», «30 с». */
export function spanWords(seconds: number): string {
  if (seconds < 60) return formatSeconds(Math.round(seconds));
  const minutes = Math.round(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (hours === 0) return `${formatNumber(rest)} мин`;
  const head = hours === 1 && rest === 0 ? HOUR : `${formatNumber(hours)} ч`;
  return rest === 0 ? head : `${head} ${formatNumber(rest)} мин`;
}

/** Адреса кончились — где именно: «больше нет» про карту и про ссылки — разные новости. */
const RUN_OUT: Record<CrawlSource, string> = {
  sitemap: 'в карте сайта больше адресов нет',
  links: 'по ссылкам больше страниц не нашли',
  'sitemap+links': 'в карте сайта и по ссылкам больше адресов нет',
};

function runOutWords(crawl: CrawlRow): string {
  const source = crawl.source ?? null;
  // Записан до отчёта: откуда брались адреса, не знаем, что кончились — знаем.
  if (source === null) return 'адреса для обхода кончились';
  // По неполной карте «больше нет» — не вся правда: в недочитанных файлах могли быть страницы.
  const partial = source !== 'links' && crawl.sitemap_complete === false;
  return partial ? `${RUN_OUT[source]}, но карта прочитана не вся` : RUN_OUT[source];
}

/** Пауза сайта — когда она хотя бы вдвое дольше нашей (при нашей 1 с — от 2 с): короче темп
 *  почти наш. Дольше нашего потолка паузы — и сколько ждём на деле. */
function pauseWords(crawl: CrawlRow): string | null {
  const asked = crawl.crawl_delay ?? null;
  const ours = crawl.delay_sec ?? null;
  if (asked === null || ours === null || asked <= ours || asked < 2 * ours) return null;
  const said = `сайт просит паузу ${formatSeconds(asked)} между страницами`;
  const most = crawl.max_delay_sec ?? null;
  return most !== null && asked > most ? `${said} — ждём ${formatSeconds(most)}` : said;
}

/** Время кончилось: свой срок обхода, если он его записал, иначе общий потолок. */
function timeoutWords(crawl: CrawlRow): string {
  const budget = crawl.time_budget_sec ?? crawl.max_seconds ?? null;
  const span = budget === null ? null : spanWords(budget);
  let spent = 'кончилось время на донора';
  if (span === HOUR) spent = 'кончился час на донора';
  else if (span !== null) spent = `кончилось время на донора — ${span}`;
  const pause = pauseWords(crawl);
  return pause === null ? spent : `${spent}; ${pause}`;
}

/** Сайт не пустил с самого начала — robots.txt не дался или запрещает, главная закрылась или не
 *  ответила. До 29.10.2026 значок «не открылся» стоял без причины и читался сбоем сервиса.
 *  Повтор такого сайта обычно кончается так же, но кнопка
 *  «Переобойти» остаётся: правила и защита сайта меняются. */
function refusedWords(crawl: CrawlRow): string | null {
  if (crawl.stop_reason === 'robots') {
    return crawl.outcome === 'forbidden'
      ? 'правила сайта для роботов запрещают обход; повтор поможет, только если сайт их сменит'
      : 'сайт не отдал правила для роботов — отказ, обрыв или сбой; без них не обходим, повтор обычно кончается так же';
  }
  return crawl.outcome === 'blocked'
    ? 'главная закрыта с первого запроса — защита от ботов; повтор обычно кончается так же'
    : 'главная не ответила ни в одном виде — сайт недоступен; можно повторить позже';
}

/** Упёрся в потолок страниц: потолка в ответе нет (сервер старше экрана) — слов нет. */
function pagesCapWords(crawl: CrawlRow): string | null {
  return crawl.max_pages > 0 ? `потолок ${pagesOf(crawl.max_pages)} на донора` : null;
}

/** Кончились попытки — с потолком, если сервер его прислал. */
function attemptsWords(crawl: CrawlRow): string {
  return crawl.max_attempts === undefined
    ? 'кончились попытки'
    : `кончились попытки — ${requestsOf(crawl.max_attempts)}`;
}

/** Часть 24/7 встала на границе страницы — ночь или «Пауза» (17.11.2026): не беда сайта и не
 *  потолок, а очередь на продолжение. */
export const PAUSED_WORDS =
  'часть 24/7 остановлена ночным окном или паузой — следующая продолжит с того же места';

/** Причина конца → слова. Причины нет в таблице — слов нет. */
const STOP_WORDS: Partial<Record<CrawlStopReason, (crawl: CrawlRow) => string | null>> = {
  exhausted: runOutWords,
  max_pages: pagesCapWords,
  max_attempts: attemptsWords,
  timeout: timeoutWords,
  unhealthy: () => 'сайт стал отказывать — остановились',
  robots: refusedWords,
  no_start: refusedWords,
  paused: () => PAUSED_WORDS,
};

/** Почему законченный обход кончился — коротко. `null` — у идущего и остановленного разбором
 *  (причина за «!»). */
export function stopWords(crawl: CrawlRow): string | null {
  if (crawl.status !== 'done' || crawl.stop_reason === null) return null;
  return STOP_WORDS[crawl.stop_reason]?.(crawl) ?? null;
}

/** Сколько ждущих перед обходом — хвостом строки: места нет — пусто. */
function aheadWords(ahead: number | null): string {
  if (ahead === null) return '';
  if (ahead === 0) return '; он следующий';
  return `; перед ним ${formatNumber(ahead)} ${plural(ahead, 'обход', 'обхода', 'обходов')}`;
}

/** Где ждёт обход в очереди — строкой под значком «в очереди» (29.10.2026: было неясно, когда
 *  начнётся обход из очереди). У обходчика один донор, остальные ждут и начинаются
 *  сами. Идущих больше, чем обходчиков (обходчик упал, а строка ещё «идёт»), — заняты все. */
export function queueWords(crawl: CrawlRow): string | null {
  if (crawl.status !== 'queued') return null;
  const place = crawl.place ?? null;
  if (place === null || place.workers === null) return 'ждёт свободного обходчика — начнётся сам';
  if (place.workers === 0) return 'обходчиков нет — обход никто не возьмёт';
  const busy = Math.min(place.busy, place.workers);
  if (busy < place.workers) {
    // Свободный обходчик есть, но его держит сторож нагрузки: обход ждёт не обходчика, а машину.
    if ((place.held ?? 0) > 0) return heldQueueWords(place.held_reason ?? null);
    return 'есть свободный обходчик — вот-вот начнётся';
  }
  const head = `ждёт свободного обходчика — заняты ${formatNumber(busy)} из ${formatNumber(place.workers)}`;
  return head + aheadWords(place.ahead);
}

/** «2 обходчика ждут, пока спадёт нагрузка: …» — идущие обходы идут, новые ждут. */
export function heldWords(held: number, reason: string | null): string {
  const who = `${formatNumber(held)} ${plural(held, 'обходчик ждёт', 'обходчика ждут', 'обходчиков ждут')}`;
  return (
    `${who}, пока спадёт нагрузка${reason ? `: ${reason}` : ''}. Идущие обходы идут как ` +
    'шли, а поставленные начнутся сами, когда машина освободится.'
  );
}

/** «машина занята — обходчики ждут, пока спадёт нагрузка: …» — причина словами сервера. */
function heldQueueWords(reason: string | null): string {
  const said = 'машина занята — обходчики ждут, пока спадёт нагрузка';
  return reason ? `${said}: ${reason}` : said;
}

/** Очередь и отказы сайтов — для «i» панели: сколько обходов идёт сразу, что с остальными и
 *  почему сайт не обходится. Обходчиков не спросили — без числа. */
export function queueRule(data: CrawlRules | undefined): string {
  const workers = data?.workers ?? null;
  const many =
    workers !== null && workers > 0
      ? ` — сейчас ${formatNumber(workers)} ${plural(workers, 'обходчик', 'обходчика', 'обходчиков')}`
      : '';
  return (
    ` Сразу идёт столько обходов, сколько обходчиков${many}; остальные ждут в очереди и ` +
    'начинаются сами, как только обходчик освобождается: у ждущего видно, сколько обходчиков ' +
    'занято и сколько обходов перед ним. Новый обход начинается, только если на машине есть ' +
    'свободные ядра под него: машина занята — ждущий так и скажет. Сайт, не отдавший правила ' +
    'для роботов (robots.txt) ' +
    'или запретивший в них обход, не обходим, как и закрывшийся от нас с первой страницы: ' +
    'причина — под значком, и повтор такого сайта обычно кончается так же.'
  );
}

/** Потолки на донора и пауза одной фразой: «не больше 1 000 страниц, 2 000 запросов и часа;
 *  пауза … не меньше 1 с и не больше 10 с». Чисел нет — фразы нет. */
function limitsWords(data: CrawlRules): string | null {
  const { max_attempts: attempts, max_seconds: seconds, delay_sec: pause } = data;
  const most = data.max_delay_sec;
  if (attempts === undefined || seconds === undefined) return null;
  if (pause === undefined || most === undefined) return null;
  const span = spanWords(seconds);
  return (
    ` На донора — не больше ${pagesOf(data.max_pages)}, ${requestsOf(attempts)} и ` +
    `${span === HOUR ? 'часа' : span}${slowWords(data, seconds)}; пауза между страницами — ` +
    `та, что просит сайт в robots.txt, но не меньше ${formatSeconds(pause)} и не больше ` +
    `${formatSeconds(most)}. Что кончилось первым — под значком обхода.`
  );
}

/** Срок сайту с долгой паузой — если сервер его даёт: « (… — до 3 ч, чтобы успеть страницы)». */
function slowWords(data: CrawlRules, seconds: number): string {
  const slow = data.max_seconds_slow ?? null;
  if (slow === null || slow <= seconds) return '';
  return ` (сайту с долгой паузой — до ${spanWords(slow)}, чтобы успеть страницы)`;
}

/** Как идёт обход и где он кончается — для «i» панели, числами сервера. Ответа ещё нет —
 *  только путь обхода: чисел, которых не прислал сервер, экран не выдумывает. */
export function crawlRule(data: CrawlRules | undefined): string {
  const limits = data === undefined ? null : limitsWords(data);
  return (
    ' Обход — с главной по карте сайта, свежие адреса первыми; карта кончилась или её нет — дальше по ссылкам сайта.' +
    (limits ?? '')
  );
}
