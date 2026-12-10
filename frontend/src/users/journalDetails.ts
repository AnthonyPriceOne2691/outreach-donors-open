/**
 * Подробности записи журнала — итог одной строкой, остальное по запросу.
 *
 * Проверка прода 10.11.2026: у «Письмо отправлено» подробностей шесть-семь строк — кому, этап,
 * донор, от кого, транспорт, «ушло на самом деле: да», — и большая часть строк на странице
 * журнала стояла высотой 142–177 px, страница — 7 016 px. Теперь на виду — до двух пар одной
 * строкой (у письма — кому и от кого), остальное — раскрытием строки. Одну строку не прячут: кнопка
 * «+1 ещё» заняла бы столько же места, сколько она сама.
 *
 * **Норма не показывается, отклонение — на виду.** Письмо ушло по-настоящему — транспорт у
 * настоящей отправки один, и «ушло на самом деле: да» не говорит ничего. Не ушло (нулевой
 * транспорт) — строка «ушло на самом деле: нет» стоит над итогом, транспорт — в раскрытии.
 *
 * **Длинное значение — только в раскрытии**: перечень прав или доменов чистки в итоге растил бы
 * строку так же, как прежняя простыня.
 *
 * **Правка — «было → стало» одной парой, первой** (стенд продаж 20.11.2026): у правки потолка
 * гипотезы плана подробности — план, гипотеза, было, стало; итог показывал план и гипотезу, а что
 * изменилось, пряталось под «+2 ещё». План и гипотеза видны и в цели записи, изменение — нигде.
 */

import { detailLines } from '../api/auditLabels';
import type { DetailLine } from '../api/auditLabels';

/** Ушло ли письмо на самом деле — ключ записи «Письмо отправлено» (`letters/settle.py`). */
const REAL = 'ушло на самом деле';

/** В норме не показываются: у настоящей отправки транспорт один. */
const QUIET_WHEN_REAL = [REAL, 'транспорт'];

/** Пара правки: «было» и «стало» на верхнем уровне записи — одной строкой. */
const WAS = 'было';
const NOW = 'стало';
export const CHANGE = 'было → стало';

/** Читаются первыми: изменение правки, у письма — кому и от кого. Остальные — в порядке записи. */
const LEAD = [CHANGE, 'кому', 'от кого'];

/** Пар в итоге. */
export const FACE_PAIRS = 2;

/** Значение длиннее — только в раскрытии: почта и домен короче, перечни — длиннее. */
export const FACE_CHARS = 80;

export interface DetailView {
  /** Отклонение от нормы — над итогом и всегда на виду. */
  alerts: DetailLine[];
  /** Итог: до двух пар одной строкой. */
  face: DetailLine[];
  /** Строка под итогом без раскрытия — одна короткая: прятать её незачем. */
  more: DetailLine[];
  /** По запросу — «+N ещё». */
  folded: DetailLine[];
}

const short = (line: DetailLine) => line.value.length <= FACE_CHARS;

/** Место ключа: пары письма — первыми, прочие — за ними в порядке записи (сортировка устойчива). */
function rank(line: DetailLine): number {
  const lead = LEAD.indexOf(line.label);
  return lead < 0 ? LEAD.length : lead;
}

/** «было» и «стало» обе есть — одна строка «было → стало» вместо двух; одной из них — как есть. */
function joinChange(lines: DetailLine[]): DetailLine[] {
  const was = lines.find((line) => line.label === WAS);
  const now = lines.find((line) => line.label === NOW);
  if (was === undefined || now === undefined) return lines;
  const change = { label: CHANGE, value: `${was.value} → ${now.value}` };
  return [change, ...lines.filter((line) => line !== was && line !== now)];
}

/** Подробности записи: что на виду, а что — по запросу. `skip` — показанное в другом месте. */
export function detailView(
  details: Record<string, unknown> | null,
  skip: ReadonlySet<string> = new Set(),
): DetailView {
  const quiet = details?.[REAL] === true ? QUIET_WHEN_REAL : [];
  const lines = joinChange(detailLines(details, new Set([...skip, ...quiet])));
  const rest = lines.filter((line) => line.label !== REAL).sort((a, b) => rank(a) - rank(b));
  const face = rest.filter(short).slice(0, FACE_PAIRS);
  const left = rest.filter((line) => !face.includes(line));
  const single = left.length === 1 && left.every(short);
  return {
    alerts: lines.filter((line) => line.label === REAL),
    face,
    more: single ? left : [],
    folded: single ? [] : left,
  };
}
