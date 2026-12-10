/**
 * Кому письма на экране «Письма»: донорам, рекламодателям по найденной
 * ссылке или бизнесам ниши из выдачи. У каждого адресата своя очередь, свой
 * текст по умолчанию, своя воронка и своя пачка «Отправить очередь · N» —
 * сервер различает их этапом и аудиторией (`stage` + `audience`), экран —
 * одним выбором.
 */

import type { LetterAudience } from '../api/letters';
import type { Can } from '../api/stageRights';
import { partOf } from '../api/stages';
import type { LetterStage, Permission } from '../api/types';
import type { StageOption } from '../components/StageSwitch';
import { formatNumber, plural } from '../format';
import { CHECKED_STEP } from './addressCheck';

export type LetterTarget = 'donors' | 'advertisers' | 'niche';

/** Варианты переключателя экрана писем — общий `StageSwitch` со своим набором. */
export const TARGETS: StageOption<LetterTarget>[] = [
  { value: 'donors', label: 'Донорам' },
  { value: 'advertisers', label: 'Рекламодателям' },
  { value: 'niche', label: 'Бизнесам ниши' },
];

/**
 * Часть экрана из адреса (`?stage=`, 23.10.2026): «Письма донорам» — только доноры, без
 * переключателя; «Письма рекламодателям» — две аудитории Этапа 2. Заголовок части — полное
 * имя её пункта меню (`layout/sections.ts`). Без части — прежний экран, все три.
 */
export const LETTERS_TITLES: Record<LetterStage, string> = {
  donors: 'Письма донорам',
  advertisers: 'Письма рекламодателям',
};

/** Аудитории Этапа 2 словами переключателя «Письма рекламодателям». Ими же подписаны две строки
 *  режима очереди на панели рекламодателей (`advertisers/PanelMailing`): без подписи две «Сама
 *  больше не уходит с …» читались дублем (разведка 10.11.2026). */
export const AUDIENCE_NAMES: Record<LetterAudience, string> = {
  links: 'По найденной ссылке',
  niche: 'Бизнесам ниши',
};

/** Аудитории Этапа 2 под заголовком «Письма рекламодателям»: «Рекламодателям» там
 *  читалось бы всеми письмами экрана, поэтому — чем аудитории различаются. */
const STAGE_TWO: StageOption<LetterTarget>[] = [
  { value: 'advertisers', label: AUDIENCE_NAMES.links },
  { value: 'niche', label: AUDIENCE_NAMES.niche },
];

/** Часть из адреса; продаж и незнакомого у экрана писем нет — без части. Виден один этап —
 *  адресат один: без «Рекламодателей» экран всегда «Письма донорам», без «Доноров» — «Письма
 *  рекламодателям». */
export function lettersPart(params: URLSearchParams, can: Can): LetterStage | null {
  if (!can('advertisers')) return 'donors';
  if (!can('donors')) return 'advertisers';
  const part = partOf(params);
  return part === 'donors' || part === 'advertisers' ? part : null;
}

/** Право, которого экрану писем не хватает целиком: у учётки нет ни «Доноров», ни
 *  «Рекламодателей» — писем этих этапов для неё нет вовсе (учётка только продаж по прямой
 *  ссылке, проверка прода 10.11.2026). Называется право части из адреса: `?stage=advertisers` —
 *  «Рекламодатели», иначе — «Доноры». `null` — хоть один этап виден, экран открывается. */
export function lettersClosed(params: URLSearchParams, can: Can): Permission | null {
  if (can('donors') || can('advertisers')) return null;
  return partOf(params) === 'advertisers' ? 'advertisers' : 'donors';
}

/** Варианты части: у доноров один — переключателя нет; без части — все три. */
export function targetsOf(part: LetterStage | null): StageOption<LetterTarget>[] {
  if (part === null) return TARGETS;
  return part === 'donors' ? TARGETS.slice(0, 1) : STAGE_TWO;
}

export function stageOf(target: LetterTarget): LetterStage {
  return target === 'donors' ? 'donors' : 'advertisers';
}

export function audienceOf(target: LetterTarget): LetterAudience {
  return target === 'niche' ? 'niche' : 'links';
}

/** Запомненный выбор — из вариантов части; незнакомое — первый из них (без части — доноры). */
export function targetOf(saved: string | null, options = TARGETS): LetterTarget {
  return options.find((one) => one.value === saved)?.value ?? options[0]?.value ?? 'donors';
}

/** Что экран говорит об адресатах — словами человека. `lead` — как устроены их письма: в «i» у
 *  переключателя, а где его нет («Письма донорам») — в «i» у заголовка (слово владельца
 *  10.11.2026: абзац под заголовком в три строки отодвигал то, по чему решают). */
export const ABOUT: Record<LetterTarget, { lead: string; placeholder: string; who: string }> = {
  donors: {
    lead:
      'Очередь на отправку. Приветствие, вступление и вопрос переписаны моделью под ' +
      'конкретного донора; оффер, условия и подпись неизменны — модель их не видит вовсе.',
    placeholder: 'Май, ниша ремонта',
    who: 'донор',
  },
  advertisers: {
    lead:
      'Оффер рекламодателям под найденную ссылку: площадка, страница и анкор стоят в ' +
      'неизменяемой части письма дословно, цена донора не называется. Приветствие, вступление ' +
      'и вопрос переписаны моделью под рекламодателя.',
    placeholder: 'Сентябрь, рекламодатели ставок',
    who: 'рекламодатель',
  },
  niche: {
    lead:
      'Оффер бизнесам ниши из выдачи — тем, кому на экране «Рекламодатели» сказали «пишем». ' +
      'Их ссылок мы не видели: в неизменяемой части письма — пример нашей площадки той же ' +
      'темы, тема и страна. Приветствие, вступление и вопрос переписаны моделью под бизнес.',
    placeholder: 'Октябрь, бизнесы ниши ставок',
    who: 'бизнес',
  },
};

type Funnel = Record<string, number>;

/** Ступень доноров «без кому не пишем» — словами сервера (`letters/funnel.py`). */
const NOT_WRITING = 'вне «кому не пишем»';

/** Последняя ступень доноров, рекламодателей и бизнесов ниши (у них — с 12.11.2026) — проверка
 *  адреса перед первым письмом (11.11.2026): сервер шлёт её, пока проверка этапа включена. Ноль
 *  на ней — не отсев, а «ещё не проверяли»: проверка идёт при сборке очереди, и слова под
 *  воронкой у неё свои (`stopWords`). */
const CHECKED: [string, string] = [
  CHECKED_STEP,
  'проверка идёт при сборке очереди — нажмите «Собрать очередь»',
];

/**
 * Ступени воронки по порядку и что делать, если на ступени ноль. Воронка
 * накопительная: «с адресом 0» после нуля на цене — не про адреса, и совет
 * «ищите контакты» отправил бы платить за поиск впустую. Поэтому называется
 * одна ступень — первая, где адресаты кончились.
 */
const STEPS: Record<LetterTarget, [string, string][]> = {
  donors: [
    ['подходящих', 'доноров, прошедших пороги, нет — их приносит прогон'],
    ['принятых', 'никого не приняли — решение на «Рассмотрении» прогона'],
    // Сервер шлёт ступень, только когда она кого-то вычеркнула (сверка ТЗ 11.10.2026).
    [
      NOT_WRITING,
      'все принятые — из «кому не пишем»: крупные сайты, гос. и учебные сайты, платформы, соцсети, СМИ, справочники',
    ],
    ['с адресом', 'пора добрать контакты — экран «Формы» и карточка донора'],
    ['вне стоп-листа', 'все оставшиеся в стоп-листе'],
    ['ещё не писали', 'написаны все'],
    CHECKED,
  ],
  advertisers: [
    ['рекламодателей', 'их ещё нет — рекламодателей находит обход доноров с ценой'],
    ['со ссылкой', 'ни у кого нет найденной ссылки целиком, письмо не под что писать'],
    [
      'цена донора свежая',
      'сначала нужны ответы доноров со свежей ценой, оффер «мы дешевле» без неё не пишется',
    ],
    ['с адресом', 'пора искать контакты рекламодателей'],
    ['вне стоп-листа', 'все оставшиеся в стоп-листе'],
    ['ещё не писали', 'написаны все'],
    CHECKED,
  ],
  niche: [
    ['бизнесов ниши', 'их ещё нет — бизнесы ниши собираются в конце каждого прогона'],
    ['решено «пишем»', 'никому не сказали «пишем» — решение на экране «Рекламодатели»'],
    ['из них с адресом', 'адрес ищется сам после «пишем» — дождитесь поиска контактов'],
    [
      'ещё не писали',
      'написаны все — или у их прогонов нет принятого донора со свежей ценой, примера площадки',
    ],
    CHECKED,
  ],
};

export interface FunnelStep {
  /** Ступень — словами сервера: «с адресом», «ещё не писали». */
  step: string;
  count: number;
  /** Что делать, если адресаты кончились на этой ступени. */
  advice: string;
}

/** Ступени воронки по порядку. Ступень, которой сервер не прислал, не рисуется
 *  нулём: ноль назвал бы её местом, где кончились адресаты. */
export function funnelSteps(funnel: Funnel, target: LetterTarget): FunnelStep[] {
  return STEPS[target]
    .filter(([step]) => funnel[step] !== undefined)
    .map(([step, advice]) => ({ step, count: funnel[step] ?? 0, advice }));
}

/** Первая ступень, где адресаты кончились, — совет называет только её. */
export function stopOf(steps: FunnelStep[]): FunnelStep | null {
  return steps.find((one) => one.count === 0) ?? null;
}

/** Строка под воронкой пустой очереди: на какой ступени ноль и что делать. У ступени «адрес
 *  проверен» слова свои (12.11.2026): «Кончились на ступени…» читалось отсевом — будто проверка
 *  сняла всех, — а ноль на ней значит, что адреса ещё не проверяли. */
export function stopWords(stop: FunnelStep | null): string {
  if (stop === null) return 'Адресаты есть — очередь ещё не собрана.';
  const lead =
    stop.step === CHECKED_STEP
      ? 'Адреса ещё не проверялись'
      : `Кончились на ступени «${stop.step}»`;
  return `${lead}: ${stop.advice}.`;
}

/**
 * Кому прежнее письмо не дошло — словами, когда такие есть (28.09.2026).
 * Не дошедшее письмо «писали» не считается: следующее уходит на следующий
 * адрес, и такие адресаты уже внутри «ещё не писали». У кого адреса
 * кончились — отдельно: из «ещё не писали» они выпали, и без этой фразы
 * их было бы не отличить от тех, кому письмо дошло. Сервер шлёт обе строки
 * только ненулевыми.
 */
function earlierLetters(funnel: Funnel, target: LetterTarget): string | null {
  const next = funnel['из них на следующий адрес'] ?? 0;
  const gone = funnel['адреса кончились'] ?? 0;
  const said: string[] = [];
  if (next > 0) said.push(`Из них на следующий адрес — ${next}: прежнее письмо не дошло.`);
  if (gone > 0) {
    const whom =
      target === 'donors'
        ? plural(gone, 'донора', 'доноров', 'доноров')
        : plural(gone, 'рекламодателя', 'рекламодателей', 'рекламодателей');
    // Вписать адрес руками можно только донору — в его карточке.
    const cure = target === 'donors' ? ' — новый адрес вписывают в карточке донора' : '';
    said.push(`У ${gone} ${whom} адреса кончились: прежние письма не дошли${cure}.`);
  }
  return said.length > 0 ? said.join(' ') : null;
}

/**
 * Скольким принятым донорам не пишем по ТЗ — словами, когда такие есть: принятые
 * до 11.10.2026 крупные сайты и СМИ писем не получают, а воронка без этой
 * строки показала бы лишь разницу двух чисел.
 */
function notWriting(funnel: Funnel, target: LetterTarget): string | null {
  const left = funnel[NOT_WRITING];
  if (target !== 'donors' || left === undefined) return null;
  const gone = (funnel['принятых'] ?? 0) - left;
  if (gone <= 0) return null;
  const whom = plural(gone, 'принятому донору', 'принятым донорам', 'принятым донорам');
  return `Не пишем ${gone} ${whom}: крупные сайты, гос. и учебные сайты, платформы, соцсети, СМИ и справочники.`;
}

/** Что стоит рядом с воронкой, а не на ней, — строками, когда есть о чём сказать.
 *  Бизнесы ниши без решения не ступень: «пишем» им ещё могут сказать. */
export function funnelNotes(funnel: Funnel, target: LetterTarget): string[] {
  const waiting = target === 'niche' ? (funnel['ждут решения'] ?? 0) : 0;
  const skipped = notWriting(funnel, target);
  const earlier = earlierLetters(funnel, target);
  return [
    ...(waiting > 0 ? [`Ждут решения ${waiting} — «пишем» ставят на экране «Рекламодатели».`] : []),
    ...(skipped === null ? [] : [skipped]),
    ...(earlier === null ? [] : [earlier]),
  ];
}

/** Первая ступень воронки — из скольких всего. */
const POOL: Record<LetterTarget, string> = {
  donors: 'подходящих',
  advertisers: 'рекламодателей',
  niche: 'бизнесов ниши',
};

/** Подпись под «Ещё не писали»: из скольких всего. */
export function poolHint(funnel: Funnel, target: LetterTarget): string {
  return `${POOL[target]} ${funnel[POOL[target]] ?? 0}`;
}

/** Решённые «пишем» и сколько из них с адресом — у бизнесов ниши (29.10.2026: писем ушло мало —
 *  адрес был у немногих, а экран этого не говорил). Пусто — адрес у всех. */
function addressCounts(funnel: Funnel, target: LetterTarget): [number, number] | null {
  if (target !== 'niche') return null;
  const decided = funnel['решено «пишем»'] ?? 0;
  const found = funnel['из них с адресом'] ?? 0;
  return decided > found ? [found, decided] : null;
}

/** « · адрес есть у 9 из 200 решённых» — продолжение строки «Ещё не писали» у бизнесов ниши. */
export function addressHint(funnel: Funnel, target: LetterTarget): string {
  const counts = addressCounts(funnel, target);
  if (counts === null) return '';
  return ` · адрес есть у ${formatNumber(counts[0])} из ${formatNumber(counts[1])} решённых`;
}

/** Под «Собрать очередь» — строкой: письма соберутся только тем, у кого есть адрес, и у скольких
 *  его не нашлось. У скольких решённых он есть, говорит шапка (`addressHint`), сколько ждут поиска —
 *  строка «ждут адреса» над формой: одно число на экране — один раз (разведка 10.11.2026: под
 *  кнопкой стоял абзац, повторявший оба). Подробности — в «i» рядом (`buildHint`). */
export function buildLine(funnel: Funnel, target: LetterTarget): string | null {
  if (addressCounts(funnel, target) === null) return null;
  const missing = funnel['адреса не нашлось'] ?? 0;
  const tail = missing > 0 ? ` · адреса не нашлось у\u00a0${formatNumber(missing)}` : '';
  return `Соберутся только те, у кого есть адрес${tail}`;
}

/** В «i» у строки под «Собрать очередь»: письма соберутся только тем, у кого есть адрес, —
 *  сколько это и что с остальными: ждут поиска (адрес ищется сам после «пишем») или его не нашлось. */
export function buildHint(funnel: Funnel, target: LetterTarget): string | null {
  const counts = addressCounts(funnel, target);
  if (counts === null) return null;
  const waiting = funnel['ждут поиска адреса'] ?? 0;
  const missing = funnel['адреса не нашлось'] ?? 0;
  const said = [
    `Письма соберутся тем, у кого есть адрес: ${formatNumber(counts[0])} из ${formatNumber(counts[1])} решённых «пишем».`,
  ];
  if (waiting > 0) {
    said.push(
      `Ещё ${formatNumber(waiting)} ждут поиска адреса — когда он кончится, соберите очередь ещё раз.`,
    );
  }
  if (missing > 0) {
    said.push(
      `У ${formatNumber(missing)} адреса не нашлось — у кого на сайте есть форма, тот в очереди «Формы».`,
    );
  }
  return said.join(' ');
}
