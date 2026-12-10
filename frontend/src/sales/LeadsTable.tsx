/**
 * Таблица лидов с фильтрами под заголовками — каждый под своей колонкой.
 *
 * **Фильтр живёт у колонки, которую сужает**, тем же словом, что стоит в её
 * ячейках (правило отбора, 26.09.2026): поиск — под лидом, гипотеза, состояние
 * и причина — под своими колонками. Список причин — из ответа сервера: это
 * его перечень, экран только называет коды словами.
 *
 * **Отказ назван дважды**: значком с причиной (по нему фильтруют) и словами
 * очистки (`cleaning_note`) — что именно нашлось: «дубль: адрес уже у лида №1».
 * Слова — за «!», целиком по нажатию (`LeadNote`, аудит экранов 09.10.2026): в
 * ячейке без переноса они вылезали за её края. Значок причины — `light`, как и
 * значок состояния: у контурного красный текст на светлом стекле намерился
 * 4,23 : 1 при норме 4,5 (мастер, 04.10.2026). Лид, оставшийся новым из-за
 * несработавшей проверки, несёт «!» с теми же словами: «проверка не выполнена: …» —
 * иначе он неотличим от ещё не очищенного. Лид «готов», чей сайт в работе у другого
 * направления, — янтарный значок «сайт занят» и «!» со словами сервера (`elsewhere`):
 * письмо ему не соберётся, пока сайт не освободится.
 *
 * **Ширины колонок — по самому длинному, что в них бывает**; узкому окну —
 * прокрутка (`FixedTable`). Строка не переносится, кроме колонок с текстом без
 * предела длины — компании и гипотезы (`wrapCell`). Первая колонка слева — в ней имя.
 *
 * **Пояс лида — смещением от UTC** («UTC+5», `zoneOffset.ts`): имя из базы поясов
 * («Europe/Berlin») раньше стояло кодом в каждой строке. Имя — в
 * подсказке у значения и в окне правки лида, где его и вписывают.
 *
 * **Правка лида — значком у имени** (`LeadEditModal`): имя, должность, компания, язык,
 * страна и пояс. Без права отправки — «Открыть»: окно смотреть, как у базы знаний.
 *
 * **Дата добавления — за гипотезой** (`LeadsAdded`): откуда лид и когда он появился в сервисе
 * читаются рядом, и на 1440 при развёрнутом меню колонка с её фильтром «с … по …» видна без
 * прокрутки вбок (просьба владельца 20.10.2026 — видеть добавленных за период).
 */

import {
  ActionIcon,
  Alert,
  Anchor,
  Badge,
  Box,
  Button,
  Group,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
} from '@mantine/core';
import { IconEye, IconPencil } from '@tabler/icons-react';
import { countryTitle } from '../api/labels';
import { LEAD_STATES, leadReasonTitle } from '../api/salesLabels';
import type { HypothesisCard, LeadCard, LeadState } from '../api/salesTypes';
import { Seams } from '../components/Seams';
import { shownAddress } from '../hostName';
import { dropdownBelow } from '../theme';
import { FixedTable } from './FixedTable';
import type { Column } from './FixedTable';
import { LEAD_STATE_KEYS, reasonOn } from './leadFilters';
import type { Emptiness, LeadFilters } from './leadFilters';
import { AddedCell, AddedFilter } from './LeadsAdded';
import { LeadNote, NOTE_SLOT } from './LeadNote';
import { zoneOffset } from './zoneOffset';

/** Ширины полей фильтра — по самому длинному значению: «отклонён» — узкое поле,
 *  причина «домен в работе у другого направления» не влезает ни в какое разумное
 *  поле, поэтому её список — по содержимому (`WIDE_LIST`), а поле — по короткой. */
const FIELD = {
  search: '12rem',
  hypothesis: '9rem',
  state: '7.5rem',
  // Поле — по короткой причине, длинная читается в списке (аудит экранов 09.10.2026).
  reason: '9rem',
} as const;

const COLUMNS: Column[] = [
  { title: 'Лид', width: '17rem' },
  // Имя и домен компании — по левому краю, как имя лида (аудит экранов 09.10.2026).
  { title: 'Компания', width: '13rem', start: true },
  { title: 'Гипотеза', width: '10rem' },
  // По фильтру под заголовком: «по» (16 px), зазор 4 и поле даты 112 px, с полями ячейки —
  // 156 px; заголовок — 121 px текста, дата в строке — 72 (замер в браузере, 20.10.2026).
  { title: 'Дата добавления', width: '9.75rem' },
  { title: 'Страна', width: '9rem' },
  { title: 'Состояние', width: '8rem' },
  // Самая длинная причина значком и «!» рядом: «домен в работе у другого направления» —
  // 258 px значка, 2 зазора и 28 «!», с полями ячейки 308 px (замер в браузере,
  // 09.10.2026). В 17rem не влезал и один значок: 278 px при 272.
  { title: 'Причина', width: '19.5rem' },
];

/** Уже этого таблица не сжимается и уезжает в прокрутку: сумма ширин (86,25rem). */
export const TABLE_MIN_WIDTH = 1380;

const ALL = 'all';

/** Список по ширине содержимого, а не поля: длинная причина иначе рвалась бы
 *  на три строки. Левый край — по полю, как у остальных списков. */
const WIDE_LIST = { ...dropdownBelow, width: 'max-content' } as const;

interface Choice {
  value: string;
  label: string;
}

interface FilterProps {
  label: string;
  width: string;
  value: string | null;
  choices: Choice[];
  onChange: (value: string | null) => void;
  wide?: boolean;
}

/** Выбор под колонкой: «все» и значения колонки, поле — по центру ячейки. */
function ColumnFilter({ label, width, value, choices, onChange, wide = false }: FilterProps) {
  const data: Choice[] = [{ value: ALL, label: 'все' }, ...choices];
  const pick = (picked: string | null) =>
    onChange(choices.find((choice) => choice.value === picked)?.value ?? null);
  return (
    <Group justify="center">
      <Select
        size="xs"
        w={width}
        aria-label={label}
        allowDeselect={false}
        value={value ?? ALL}
        data={data}
        onChange={pick}
        comboboxProps={wide ? WIDE_LIST : dropdownBelow}
      />
    </Group>
  );
}

export interface FilterRowProps {
  filters: LeadFilters;
  /** Поиск — как набран сейчас: в адрес он уходит после паузы. */
  search: string;
  onSearch: (value: string) => void;
  onFilter: (patch: Partial<LeadFilters>) => void;
  hypotheses: HypothesisCard[];
  /** Коды причин — порядком и перечнем сервера. */
  reasons: string[];
}

function FilterRow({ filters, search, onSearch, onFilter, hypotheses, reasons }: FilterRowProps) {
  return (
    <Table.Tr className="filterRow">
      <Table.Th>
        <TextInput
          size="xs"
          w={FIELD.search}
          placeholder="Адрес, имя, компания"
          aria-label="Поиск по адресу, имени или компании"
          value={search}
          onChange={(event) => onSearch(event.currentTarget.value)}
        />
      </Table.Th>
      <Table.Th />
      <Table.Th>
        <ColumnFilter
          label="Гипотеза"
          width={FIELD.hypothesis}
          value={filters.hypothesis === null ? null : String(filters.hypothesis)}
          choices={hypotheses.map((row) => ({ value: String(row.id), label: row.name }))}
          onChange={(value) => onFilter({ hypothesis: value === null ? null : Number(value) })}
        />
      </Table.Th>
      <Table.Th>
        <AddedFilter filters={filters} onFilter={onFilter} />
      </Table.Th>
      <Table.Th />
      <Table.Th>
        <ColumnFilter
          label="Состояние"
          width={FIELD.state}
          value={filters.state}
          choices={LEAD_STATE_KEYS.map((state) => ({
            value: state,
            label: LEAD_STATES[state].title,
          }))}
          onChange={(value) =>
            onFilter({ state: LEAD_STATE_KEYS.find((state) => state === value) ?? null })
          }
        />
      </Table.Th>
      <Table.Th>
        {/* У новых и готовых причины нет по определению: поля нет. */}
        {reasonOn(filters.state) && (
          <ColumnFilter
            label="Причина отказа"
            width={FIELD.reason}
            value={filters.reason}
            choices={reasons.map((code) => ({ value: code, label: leadReasonTitle(code) }))}
            onChange={(value) => onFilter({ reason: value })}
            wide
          />
        )}
      </Table.Th>
    </Table.Tr>
  );
}

function StateBadge({ state }: { state: LeadState }) {
  return (
    <Badge variant="light" color={LEAD_STATES[state].color}>
      {LEAD_STATES[state].title}
    </Badge>
  );
}

/** Письма лиду «готов» пока не идут: янтарный значок и «!» со словами сервера. Адрес проверял
 *  выдуманный проверяльщик, а задан живой, — до очистки по-настоящему; сайт в работе у другого
 *  направления — пока он не освободится (одна роль на сайт). */
function Waits({
  label,
  note,
  title,
}: {
  label: string;
  note: string;
  title?: string | undefined;
}) {
  return (
    <Group gap={2} justify="center" wrap="nowrap">
      <Badge variant="light" color="yellow" style={{ flexShrink: 0 }}>
        {label}
      </Badge>
      <LeadNote note={note} rejected={false} title={title} />
    </Group>
  );
}

/** Что очистка сказала о лиде: причина значком и «!» со словами, или вердикт проверки. */
function Outcome({ row }: { row: LeadCard }) {
  if (row.unproven) return <Waits label="проверить заново" note={row.unproven} />;
  if (row.elsewhere) {
    return <Waits label="сайт занят" note={row.elsewhere} title="Почему лид ждёт" />;
  }
  const rejected = row.rejection_reason !== null;
  const note =
    row.cleaning_note !== null ? <LeadNote note={row.cleaning_note} rejected={rejected} /> : null;
  if (row.rejection_reason !== null) {
    return (
      // Зазор — 2 px: у «!» своё поле вокруг значка, на глаз между ними 7 px.
      <Group gap={2} justify="center" wrap="nowrap">
        <Badge variant="light" color="red" style={{ flexShrink: 0 }}>
          {leadReasonTitle(row.rejection_reason)}
        </Badge>
        {/* Место под «!» держится и без слов — пустым местом, а не спрятанным значком:
            пустой «!» учил бы нажимать и ничего не находить. */}
        {note ?? <Box w={NOTE_SLOT} style={{ flexShrink: 0 }} aria-hidden="true" />}
      </Group>
    );
  }
  if (note !== null) return <Group justify="center">{note}</Group>;
  if (row.verification_status !== null) {
    return (
      <Text size="xs" c="dimmed">
        вердикт {row.verification_status}
      </Text>
    );
  }
  return (
    <Text size="sm" c="dimmed">
      —
    </Text>
  );
}

interface RowProps {
  row: LeadCard;
  /** Право записи (`WriteRight`); без него окно правки — смотреть. */
  mayWrite: boolean;
  onEdit: (row: LeadCard) => void;
}

/** Правка — значком у имени лида, а не колонкой справа: таблица шире панели и на 1440, и на
 *  телефоне, и кнопка в последней колонке уезжала в прокрутку. Без права — «Открыть». */
function EditLead({ row, mayWrite, onEdit }: RowProps) {
  const verb = mayWrite ? 'Править' : 'Открыть';
  return (
    <ActionIcon
      variant="subtle"
      color="gray"
      size="sm"
      radius="xl"
      aria-label={`${verb} лида ${shownAddress(row.email)}`}
      title={`${verb} лида`}
      style={{ flexShrink: 0 }}
      onClick={() => onEdit(row)}
    >
      {mayWrite ? <IconPencil size={15} /> : <IconEye size={15} />}
    </ActionIcon>
  );
}

/** Пояс лида под страной: смещение от UTC сейчас — «UTC+5», имя из базы поясов — в подсказке у
 *  значения. Браузер пояса не знает — имя как есть: одной строкой с многоточием
 *  («America/Argentina/ComodRivadavia» шире колонки), целиком — в той же подсказке. */
function LeadZone({ zone }: { zone: string }) {
  return (
    <Text size="xs" c="dimmed" lineClamp={1} title={zone} className="leadZone">
      {zoneOffset(zone) ?? zone}
    </Text>
  );
}

function LeadRow({ row, mayWrite, onEdit }: RowProps) {
  const who = [row.name, row.position].filter((part) => part !== null).join(' · ');
  return (
    <Table.Tr>
      <Table.Td className="cellName">
        <Group gap={4} wrap="nowrap" align="flex-start" justify="space-between">
          <Box style={{ minWidth: 0 }}>
            {/* Адрес и домен — по швам (`components/Seams`), а не посреди слова: имя то же,
                шов — место переноса без знака. У адреса шов и после «@», как на «Стоп-листе». */}
            <Text size="sm" fw={500} className="leadEmail">
              <Seams text={row.email} address />
            </Text>
            {who !== '' && (
              <Text size="xs" c="dimmed" className="leadWho">
                {who}
              </Text>
            )}
          </Box>
          <EditLead row={row} mayWrite={mayWrite} onEdit={onEdit} />
        </Group>
      </Table.Td>
      <Table.Td className="wrapCell" ta="left">
        {row.company !== null && <Text size="sm">{row.company}</Text>}
        <Anchor
          href={`https://${row.host}`}
          target="_blank"
          rel="noreferrer"
          size="xs"
          className="leadHost"
        >
          <Seams text={row.host} />
        </Anchor>
      </Table.Td>
      <Table.Td className="wrapCell">
        <Text size="sm">{row.hypothesis}</Text>
      </Table.Td>
      <AddedCell row={row} />
      <Table.Td>
        <Text size="sm">{countryTitle(row.country)}</Text>
        {row.timezone !== null && <LeadZone zone={row.timezone} />}
      </Table.Td>
      <Table.Td>
        <StateBadge state={row.status} />
      </Table.Td>
      <Table.Td>
        <Outcome row={row} />
      </Table.Td>
    </Table.Tr>
  );
}

/** Что предложить у пустой таблицы: сбросить фильтры. Лидов нет вовсе — «Загрузить
 *  базу» уже стоит в строке вкладок, вторая такая же кнопка читалась бы другим действием. */
function EmptyAction({ action, onReset }: { action: Emptiness['action']; onReset: () => void }) {
  if (action !== 'reset') return null;
  return (
    <Button variant="subtle" size="compact-sm" className="press" onClick={onReset}>
      Сбросить фильтры
    </Button>
  );
}

/** Почему пусто и что сделать — под шапкой таблицы или вместо неё, если лидов нет вовсе. */
export function LeadsEmpty({ empty, onReset }: { empty: Emptiness; onReset: () => void }) {
  const { title, detail, action } = empty;
  return (
    <Stack gap={6} align="flex-start" py="sm">
      <Text size="sm" fw={500}>
        {title}
      </Text>
      <Text size="sm" c="dimmed">
        {detail}
      </Text>
      <EmptyAction action={action} onReset={onReset} />
    </Stack>
  );
}

interface Props extends FilterRowProps {
  rows: LeadCard[];
  /** Строки прежнего фильтра — ждут замены. */
  stale: boolean;
  empty: Emptiness | null;
  refusal: string | null;
  onReset: () => void;
  mayWrite: boolean;
  onEdit: (row: LeadCard) => void;
}

/** Отказ сервера словами — и до первого ответа, и под шапкой таблицы вместо строк. */
export function LeadsRefused({ refusal }: { refusal: string }) {
  return (
    <Alert color="red" title="Лиды не загрузились">
      {refusal}
    </Alert>
  );
}

/** Что встаёт вместо строк: отказ сервера — или объяснение пустоты. */
function fillerOf(refusal: string | null, empty: Emptiness | null, onReset: () => void) {
  if (refusal !== null) return <LeadsRefused refusal={refusal} />;
  return empty === null ? undefined : <LeadsEmpty empty={empty} onReset={onReset} />;
}

export function LeadsTable({
  rows,
  stale,
  empty,
  refusal,
  onReset,
  mayWrite,
  onEdit,
  ...filters
}: Props) {
  return (
    <FixedTable
      columns={COLUMNS}
      minWidth={TABLE_MIN_WIDTH}
      className="filteredTable leadsTable"
      head={<FilterRow {...filters} />}
      stale={stale}
      filler={fillerOf(refusal, empty, onReset)}
      rows={rows.map((row) => (
        <LeadRow key={row.id} row={row} mayWrite={mayWrite} onEdit={onEdit} />
      ))}
    />
  );
}
