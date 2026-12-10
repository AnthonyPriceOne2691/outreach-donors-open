/**
 * Разделы меню: адрес, название, группа, значок, право и число ждущей работы.
 *
 * Значок — у каждого пункта и в развёрнутом меню: свёрнутое меню — одни значки
 * (замечание Anthony 10.10.2026), и связь «значок — раздел» человек выучивает, пока
 * меню развёрнуто, а не угадывает потом.
 *
 * **Продажи — своей группой** (просьба Anthony 11.10.2026). В неё же — вход в часть
 * продаж общих экранов: «Диалоги продаж», «Агент продаж» — те же экраны, суженные адресом
 * (`?stage=sales`, `api/stages.ts`). Два пункта одного пути различаются частью: она — в ключе
 * пункта, в его подсветке и в памяти места.
 *
 * **Доноры и рекламодатели — двумя группами, «Письма» и «Диалоги» — в каждой** (23.10.2026:
 * у Этапа 1 и Этапа 2 — раздельно): в группе
 * «Доноры» — `?stage=donors`, в группе «Рекламодатели» — `?stage=advertisers`. Подпись
 * пункта короткая: чьи это письма, говорит группа, а полное имя («Письма донорам») — в
 * имени ссылки и подсказке свёрнутого меню (`name`) и заголовком экрана. Полные имена
 * подписями расширили бы колонку с 288 до 348 px. Пунктов без части у этих экранов нет:
 * прежние адреса `/letters` и `/threads` открывают экран со всеми переключателями, а
 * подсвеченного пункта у них нет. Значки пары различает знак: вопрос — донору
 * (спрашиваем цену), доллар — рекламодателю (оффер).
 *
 * **«Домены рассылки» — в каждой из трёх групп, в «Настройках» их нет** (просьба Anthony
 * 05.11.2026): домены у этапов свои, и смотрят их из раздела этапа. Подпись одна, полное имя —
 * в `name`, значки различает тот же знак, что у «Писем». Прежний адрес `/senders` открывает экран
 * со всеми этапами, пункта у него нет. Смотреть может каждый, кто видит базу (своими этапами),
 * включать и выключать — только с правом `senders` (слово Anthony 05.11.2026).
 *
 * **«Пороги» и «Агент переписки» — у тех, кому в них есть что смотреть** (`anyOf`, сверка учётки продаж
 * 06.11.2026): без «Доноров» и «Рекламодателей» пороги — пустой экран с отказом сервера, а агент
 * переписки — тот же «Агент продаж» вторым пунктом.
 */

import {
  IconAdjustmentsHorizontal,
  IconAt,
  IconBan,
  IconBriefcase,
  IconFilterCheck,
  IconForms,
  IconHistory,
  IconLayoutDashboard,
  IconMailDollar,
  IconMailQuestion,
  IconMessageDollar,
  IconMessageQuestion,
  IconMessages,
  IconPlayerPlay,
  IconReceipt2,
  IconRobot,
  IconSpeakerphone,
  IconUsers,
  IconWorldDollar,
  IconWorldQuestion,
  IconWorldWww,
} from '@tabler/icons-react';
import type { Icon } from '@tabler/icons-react';

import { PART_PARAM } from '../api/stages';
import type { Part } from '../api/stages';
import type { Permission } from '../api/types';
import { SENDERS_TITLES } from '../api/senders';
import { LETTERS_TITLES } from '../letters/targets';
import { THREADS_TITLES } from '../threads/threadFilters';
import type { NavGroupKey, NavGroupSpec } from './NavGroup';
import type { WorkSection } from './work';

/** Экран общий у доноров и рекламодателей, а у продаж свой. */
const OUTREACH_STAGES = ['donors', 'advertisers'] as const;

export interface Section {
  path: string;
  /** Часть общего экрана — один этап (`?stage=…`): «Диалоги продаж» — только продажи.
   *  Пункт без части на том же пути — экран без неё: «Агент переписки» — все этапы. */
  part?: Part;
  title: string;
  /** Полное имя, когда подпись одна у нескольких пунктов («Письма» доноров и рекламодателей):
   *  его называет ссылка диктору и подсказка свёрнутого меню, им же озаглавлен экран. */
  name?: string;
  group: NavGroupKey;
  icon: Icon;
  permission?: Permission;
  /** Нужно ещё хотя бы одно из этих прав: иначе в разделе нечего смотреть. */
  anyOf?: readonly Permission[];
  /** Какое число ждущей работы стоит у пункта. */
  work?: WorkSection;
  /** Пункт ведёт туда, откуда из раздела ушли (`sectionPlace.ts`): список и запись —
   *  на одном экране, и возврат в раздел не должен закрывать открытую запись. */
  remember?: true;
}

/** Четыре группы (23.10.2026; с 11.10.2026 — три, до того — «Работа» и «Настройки»).
 *  Порядок внутри групп — прежний: к нему привыкли; письма и диалоги — после экранов, где
 *  выбирают адресатов. В группе продаж — сам раздел, затем части общих экранов в том
 *  порядке, в каком эти экраны стоят в меню. */
export const SECTIONS: Section[] = [
  { path: '/', title: 'Обзор', group: 'donors', icon: IconLayoutDashboard },
  {
    path: '/run',
    title: 'Прогон',
    group: 'donors',
    icon: IconPlayerPlay,
    permission: 'view',
    work: 'run',
  },
  { path: '/donors', title: 'Доноры', group: 'donors', icon: IconWorldWww, permission: 'view' },
  {
    path: '/selection',
    title: 'Отбор',
    group: 'donors',
    icon: IconFilterCheck,
    permission: 'view',
  },
  {
    path: '/forms',
    title: 'Формы',
    group: 'donors',
    icon: IconForms,
    permission: 'view',
    work: 'forms',
  },
  {
    path: '/letters',
    part: 'donors',
    title: 'Письма',
    name: LETTERS_TITLES.donors,
    group: 'donors',
    icon: IconMailQuestion,
    permission: 'view',
  },
  {
    path: '/threads',
    part: 'donors',
    title: 'Диалоги',
    name: THREADS_TITLES.donors,
    group: 'donors',
    icon: IconMessageQuestion,
    permission: 'view',
    work: 'donor_threads',
    remember: true,
  },
  {
    path: '/senders',
    part: 'donors',
    title: 'Домены рассылки',
    name: SENDERS_TITLES.donors,
    group: 'donors',
    icon: IconWorldQuestion,
    permission: 'view',
  },
  {
    path: '/advertisers',
    title: 'Рекламодатели',
    group: 'advertisers',
    icon: IconSpeakerphone,
    permission: 'advertisers',
    work: 'advertisers',
  },
  {
    path: '/letters',
    part: 'advertisers',
    title: 'Письма',
    name: LETTERS_TITLES.advertisers,
    group: 'advertisers',
    icon: IconMailDollar,
    permission: 'view',
  },
  {
    path: '/threads',
    part: 'advertisers',
    title: 'Диалоги',
    name: THREADS_TITLES.advertisers,
    group: 'advertisers',
    icon: IconMessageDollar,
    permission: 'view',
    work: 'advertiser_threads',
    remember: true,
  },
  {
    path: '/senders',
    part: 'advertisers',
    title: 'Домены рассылки',
    name: SENDERS_TITLES.advertisers,
    group: 'advertisers',
    icon: IconWorldDollar,
    permission: 'view',
  },
  // Своё право, а не `view`: раздел снимается с учётки поимённо (решение владельца 01.10).
  { path: '/sales', title: 'Продажи', group: 'sales', icon: IconBriefcase, permission: 'sales' },
  {
    path: '/threads',
    part: 'sales',
    title: THREADS_TITLES.sales,
    group: 'sales',
    icon: IconMessages,
    permission: 'view',
    work: 'sales_threads',
    remember: true,
  },
  {
    path: '/agent',
    part: 'sales',
    title: 'Агент продаж',
    group: 'sales',
    icon: IconRobot,
    permission: 'view',
  },
  {
    path: '/senders',
    part: 'sales',
    title: 'Домены рассылки',
    name: SENDERS_TITLES.sales,
    group: 'sales',
    icon: IconAt,
    permission: 'view',
  },
  {
    path: '/suppressions',
    title: 'Стоп-лист',
    group: 'settings',
    icon: IconBan,
    permission: 'view',
  },
  {
    path: '/settings',
    title: 'Пороги',
    group: 'settings',
    icon: IconAdjustmentsHorizontal,
    permission: 'view',
    anyOf: OUTREACH_STAGES,
  },
  {
    path: '/agent',
    title: 'Агент переписки',
    group: 'settings',
    icon: IconRobot,
    permission: 'view',
    anyOf: OUTREACH_STAGES,
  },
  { path: '/usage', title: 'Расход', group: 'settings', icon: IconReceipt2, permission: 'usage' },
  { path: '/users', title: 'Учётки', group: 'settings', icon: IconUsers, permission: 'users' },
  // Рядом с «Учётками» и под тем же правом: в журнале входы, права и пароли (11.10.2026).
  {
    path: '/journal',
    title: 'Журнал действий',
    group: 'settings',
    icon: IconHistory,
    permission: 'users',
  },
];

/** Ключ пункта — его адрес: путь, у части — с `?stage=…`. Он же — адрес пункта, пока
 *  память места пуста, и ключ этой памяти. */
/**
 * Пункты при видимых группах (`groups`). Группа «Доноры» есть — всё на своих местах, меню как было.
 * Без неё (роль «Рекламодатели», 02.11.2026) уходят её пункты, но два общие: «Обзор» встаёт первым
 * в первую видимую группу, а «Формы» — в группу рекламодателей: в них и очередь Этапа 2.
 */
export function placedSections(groups: readonly NavGroupSpec[]): Section[] {
  const keys = groups.map((group) => group.key);
  if (keys.includes('donors')) return SECTIONS;
  return SECTIONS.map((section) => {
    if (section.path === '/') return { ...section, group: keys[0] ?? section.group };
    if (section.path === '/forms' && keys.includes('advertisers')) {
      return { ...section, group: 'advertisers' };
    }
    return section;
  });
}

export function sectionKey(section: Pick<Section, 'path' | 'part'>): string {
  return section.part === undefined
    ? section.path
    : `${section.path}?${PART_PARAM}=${section.part}`;
}

/** Адрес внутри раздела: «Прогон» (`/run`) — и отчёт `/runs/27`, и его рассмотрение. */
function inside(path: string, pathname: string): boolean {
  return path === '/' ? pathname === '/' : pathname.startsWith(path);
}

/**
 * Пункт, которому принадлежит адрес, — ключом. Самый длинный подходящий путь; из пунктов
 * одного пути — тот, чья часть названа в адресе (`?stage=sales`), а без неё — пункт без
 * части. Части, пункта которой у человека нет (нет права), нет и в подсветке: адрес
 * достаётся пункту без части, как и экран (`readThreadFilters`). У «Писем» и «Диалогов»
 * пункта без части нет — их прежние адреса без части не подсвечивают ничего.
 */
export function activeKey(
  sections: readonly Section[],
  pathname: string,
  search: string,
): string | null {
  const matching = sections.filter((section) => inside(section.path, pathname));
  const longest = Math.max(0, ...matching.map((section) => section.path.length));
  const same = matching.filter((section) => section.path.length === longest);
  const part = new URLSearchParams(search).get(PART_PARAM);
  const chosen =
    same.find((section) => section.part !== undefined && section.part === part) ??
    same.find((section) => section.part === undefined);
  return chosen === undefined ? null : sectionKey(chosen);
}
