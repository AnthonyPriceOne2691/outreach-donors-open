/**
 * Шапка «Диалогов» — одной строкой: заголовок, число и значок «i».
 *
 * До 09.10.2026 под заголовком стояли абзац о том, как считается состояние, строка
 * калибровки разбора и кнопка выгрузки — шапка в 220 px над таблицей диалогов
 * (аудит экранов 09.10.2026). Пояснение и калибровка — в подсказке «i»: их читают
 * раз, а не на каждом заходе; на экране — число.
 *
 * **Заголовок части — полное имя её пункта меню** (`THREADS_TITLES`, оно же — имя ссылки в
 * `layout/sections.ts`): «Диалоги с донорами», «Диалоги с рекламодателями», «Диалоги продаж».
 * Без части — «Диалоги».
 *
 * **В тесном месте — на ступень меньше** (`compact`, 23.10.2026): в колонке рядом с
 * перепиской (20rem) и на телефоне «Диалоги с рекламодателями» крупным заголовком рвались
 * на «Диалоги с / рекламодателями», а выгрузка лидов уезжала за край колонки. Имя части
 * стоит одной строкой; число, «i» и выгрузка не влезают — переносятся под него вместе.
 *
 * **«i» поясняет открытую вкладку** (11.11.2026): на «Диалогах» — как считается состояние, на
 * «Не привязаны» — что туда попадает (`UnboundAbout`). Значок один и стоит на том же месте:
 * смена вкладки шапку не двигает.
 */

import { Box, Group, Stack, Text, Title } from '@mantine/core';
import type { ReactNode } from 'react';

import type { Part } from '../api/stages';
import { useSession } from '../auth/AuthProvider';
import { InfoHint } from '../components/InfoHint';
import { formatNumber } from '../format';
import { ParseCalibration } from './ParseCalibration';
import { THREADS_TITLES } from './threadFilters';
import type { ThreadTab } from './threadTabs';
import { UnboundAbout } from './UnboundAbout';

interface Props {
  /** Всего диалогов; `undefined` — список ещё не пришёл. */
  total: number | undefined;
  /** Сколько под фильтром; `null` — фильтра нет. */
  found: number | null;
  /** Часть списка из адреса (`?stage=…`); `null` — без части. */
  part: Part | null;
  /** Колонка рядом с перепиской или телефон: заголовок на ступень меньше. */
  compact?: boolean;
  /** Выгрузка лидов — в конце строки, у правого края. */
  aside?: ReactNode;
  /** Открытая вкладка: её и поясняет «i». Не названа — диалоги. */
  tab?: ThreadTab;
}

/** «i» вкладки «Диалоги»: как считается состояние и — с правом доноров — калибровка разбора. */
function StateAbout() {
  const { can } = useSession();
  return (
    <InfoHint name="Как считается состояние диалога" width={340}>
      <Stack gap={6}>
        <Text size="sm" c="inherit">
          Состояние диалога считается по последнему событию: автоответчик ответом не считается, а
          отказ доставки останавливает цепочку и метит контакт.
        </Text>
        {can('donors') ? <ParseCalibration inherit /> : null}
      </Stack>
    </InfoHint>
  );
}

export function ThreadsTitle({ total, found, part, compact = false, aside, tab }: Props) {
  return (
    <Group gap="sm" align="center" style={{ rowGap: 4 }}>
      <Title order={compact ? 4 : 3}>{part === null ? 'Диалоги' : THREADS_TITLES[part]}</Title>
      <Group gap="sm" wrap="nowrap">
        {/* Полными чернилами, как у доноров: число стоит в углу панели,
            на блике стекла, и приглушённый тон там не держал норму. */}
        {total !== undefined && (
          <Text size="sm" c="var(--ink)" style={{ whiteSpace: 'nowrap' }}>
            {found === null
              ? `всего ${formatNumber(total)}`
              : `найдено ${formatNumber(found)} из ${formatNumber(total)}`}
          </Text>
        )}
        {tab === 'unbound' ? <UnboundAbout /> : <StateAbout />}
      </Group>
      {aside ? <Box ml="auto">{aside}</Box> : null}
    </Group>
  );
}
