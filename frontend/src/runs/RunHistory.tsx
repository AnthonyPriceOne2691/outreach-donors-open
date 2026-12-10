/**
 * История прогонов: по странице, ровными колонками, без простыней в ячейках.
 *
 * Замечание 25.09.2026: «пагинация, максимум 10 прогонов на странице;
 * выровнять колонки; убрать большие сообщения, чтобы они не раздували
 * колонку». Три правила, и у каждого своя причина.
 *
 * **Страница считается на сервере и живёт в адресе** (`?page=2`). Срез
 * на экране значил бы грузить всю историю ради десяти строк; номер в адресе
 * переживает обновление и «назад». Размер страницы называет сервер
 * в ответе — своей копии числа у экрана нет.
 *
 * **Ширины колонок заданы, раскладка фиксированная.** При раскладке
 * по содержимому колонка шириной следует за самой длинной строкой
 * страницы, и на второй странице таблица встаёт иначе, чем на первой.
 *
 * **Причина остановки — за значком «!»** (`RunReason`): текст целиком
 * раздувал колонку состояния, и строки вставали разной высоты.
 *
 * **Номер прогона — ссылка на его отчёт** (`RunReportPage`, сверка ТЗ 11.10.2026):
 * проверено, прошло, отсеяно по каждому порогу, юниты и деньги. В строке им места
 * нет — колонки и так посчитаны по самому широкому, что в них бывает.
 */

import { Anchor, Badge, Box, Card, Group, Stack, Table, Text, VisuallyHidden } from '@mantine/core';
import { Link, useLocation } from 'react-router-dom';

import { competitorsOf } from '../api/competitors';
import { countryTitle, RUN_STATUSES } from '../api/labels';
import type { RunsPage } from '../api/runs';
import type { RunCard, RunsView, RunStatus } from '../api/types';
import { ColumnsHead } from '../components/ColumnsHead';
import type { Column } from '../components/ColumnsHead';
import { InfoHint } from '../components/InfoHint';
import { PageSwitch } from '../components/PageSwitch';
import { formatDateTime, formatNumber, plural } from '../format';
import { shownHost } from '../hostName';
import { TopicSilence } from '../topics/TopicNotes';
import { ReviewLink } from './ReviewLink';
import { RunReason } from './RunReason';

/** Состояния, в которых прогон ещё не кончился: пока такой есть,
 *  список обновляется сам. */
export const ACTIVE = new Set<RunStatus>(['queued', 'estimating', 'running']);

/** Колонки и их доли, сумма — сто процентов. Доли посчитаны по самому
 *  широкому, что бывает в колонке, а не по тому, что есть сейчас:
 *  «Саудовская Аравия», «считает смету» с «!», «исключено 123»,
 *  «расходится 123 из 400 · 31%», «принято 120 · отклонено 340».
 *  Уже `MIN_WIDTH` таблица не ужимается, а уезжает в прокрутку: значок
 *  «закончен» сжимался до «законч…», а «человек не смотрел» вставал
 *  по слову в строку. */
const COLUMNS: Column[] = [
  { title: 'Прогон', width: '12.2%' },
  { title: 'Состояние', width: '14.4%' },
  { title: 'Вход', width: '7%' },
  { title: 'Доменов', width: '9.7%' },
  { title: 'Смета', width: '6.5%' },
  { title: 'Факт', width: '6.5%' },
  { title: 'Расхождение', width: '10.8%' },
  { title: 'Судья', width: '16.5%' },
  { title: 'Рассмотрение', width: '16.4%' },
];

/** Меньше — прокрутка. Подобрано так, чтобы на ноутбуке в 1366 пикселей
 *  таблица вставала целиком, а самое длинное из возможного всё ещё
 *  помещалось в ячейку, пусть и заходя на её поля. */
const MIN_WIDTH = 1060;

/** Место под «!» — у каждой строки, с причиной или без. Иначе значки
 *  состояния в строках с причиной сдвигались бы влево на ширину «!»
 *  и стояли бы лесенкой. Ширина — как у кнопки `ActionIcon` размера md. */
const HINT_SLOT = 28;

/** Сколько страниц — по ответу сервера. Пока ответа нет — одна. */
export function pagesOf(view: RunsView | null): number {
  return view === null ? 1 : Math.max(1, Math.ceil(view.total / view.limit));
}

/** Сколько прошло с последней отметки о жизни. У идущего прогона это
 *  удар heartbeat: по времени последней записи медленный прогон
 *  неотличим от мёртвого, а по отметке — отличим. */
function aliveFor(moment: string): string {
  const seconds = Math.max(0, Math.round((Date.now() - new Date(moment).getTime()) / 1000));
  if (seconds < 90) return `${seconds} с назад`;
  return `${Math.round(seconds / 60)} мин назад`;
}

/** Сколько отрезал бы судья — из ветки отчёта. `null` — судья был выключен:
 *  ноль читался бы как «судил и никого не нашёл», а это другая новость. */
function judgeCut(run: { stats: Record<string, unknown> | null }): number | null {
  const judge = run.stats?.['judge'];
  if (typeof judge !== 'object' || judge === null) return null;
  const cut = (judge as Record<string, unknown>)['would_cut'];
  return typeof cut === 'number' ? cut : null;
}

/** Модель не ответила судье: у этих доменов вердикта нет, следующий прогон
 *  судит их снова. Отдельной меткой, а не нулём в «отрезал бы»: прогон
 *  без ключа модели показывал «отрезал бы 0», и неработающий судья выглядел
 *  как судья, никого не отрезавший. Причина — в подсказке: что чинить. */
function JudgeSilence({ run }: { run: { stats: Record<string, unknown> | null } }) {
  const judge = run.stats?.['judge'];
  if (typeof judge !== 'object' || judge === null) return null;
  const { unanswered, unanswered_reason: reason } = judge as Record<string, unknown>;
  if (typeof unanswered !== 'number' || unanswered === 0) return null;
  // Своей строкой, как «тематика: нет ответа»: в ряд с соседним значком ячейка судьи
  // вылезала за колонку (разведка 10.11.2026).
  return (
    <div>
      <Badge
        variant="light"
        size="sm"
        color="red"
        title={typeof reason === 'string' ? reason : undefined}
      >
        модель не ответила: {unanswered}
      </Badge>
    </div>
  );
}

/** Судить было не по чему — ни текста выдачи, ни главной: у этих доменов вердикта нет, и
 *  следующий прогон судит их снова (ревью 20.10.2026). Меткой, как неответ модели: иначе
 *  такие домены читались бы судом «посмотри». */
function JudgeBlind({ run }: { run: { stats: Record<string, unknown> | null } }) {
  const judge = run.stats?.['judge'];
  if (typeof judge !== 'object' || judge === null) return null;
  const blind = (judge as Record<string, unknown>)['no_text'];
  if (typeof blind !== 'number' || blind === 0) return null;
  // Своей строкой: «судить нечем» и «расходится … · …%» в ряд — ~255 px в колонке ~190, и
  // второй значок заходил на «Рассмотрение» (разведка 10.11.2026, прогон по конкурентам).
  return (
    <div>
      <Badge
        variant="light"
        size="sm"
        color="red"
        title="Ни текста выдачи, ни главной — вердикта нет, следующий прогон судит снова"
      >
        судить нечем: {blind}
      </Badge>
    </div>
  );
}

/** Ключи, выдачу по которым провайдер не отдал: заплачено, а не пришло.
 *  Отдельно от «ничего не нашлось» (25.09.2026): раньше они сливались,
 *  и прогон, у которого провайдер не успел, выглядел прогоном по неудачным
 *  ключам. Глубина 100 результатов собирается дольше, и такое вероятнее. */
function lostKeywords(run: { stats: Record<string, unknown> | null }): number {
  const lost = run.stats?.['keywords_lost'];
  return Array.isArray(lost) ? lost.length : 0;
}

/** Очередь рассмотрения прогона: сколько ждёт решения и ссылка к нему.
 *  Прогон кончается очередью, а не базой, — без этой ячейки её не найти.
 *  Ссылка несёт страницу истории (`from`): «К прогонам» в карточке ведёт
 *  на ту же страницу, а не на первую. */
function ReviewCell({ run, from }: { run: RunCard; from: string }) {
  const pending = run.queue.pending ?? 0;
  const accepted = run.queue.accepted ?? 0;
  const rejected = run.queue.rejected ?? 0;
  if (pending + accepted + rejected === 0) {
    return (
      <Text size="xs" c="dimmed">
        очереди нет
      </Text>
    );
  }
  return (
    <Stack gap={4} align="center">
      <ReviewLink run={run} from={from}>
        {pending > 0 ? `Рассмотреть ${pending}` : 'Открыть'}
      </ReviewLink>
      <Text size="xs" c="dimmed">
        принято {accepted} · отклонено {rejected}
      </Text>
    </Stack>
  );
}

function excludedIn(run: { stats: Record<string, unknown> | null }): number {
  const value = run.stats?.['excluded'];
  return typeof value === 'number' ? value : 0;
}

/** Колонка состояния: значок с местом под «!», признак жизни идущего, кто запустил и
 *  ключи без выдачи. */
function StatusCell({ run }: { run: RunCard }) {
  return (
    <Stack gap={4} align="center">
      {/* Место под «!» — с обеих сторон: держалось только справа, и значок
          состояния стоял на ~16 px левее оси колонки, не под заголовком
          (аудит экранов 09.10.2026). Слева — пустое место той же ширины. */}
      <Group justify="center" gap={4} wrap="nowrap">
        <Box w={HINT_SLOT} style={{ flexShrink: 0 }} aria-hidden="true" />
        <Badge variant="light" color={RUN_STATUSES[run.status].color} style={{ flexShrink: 0 }}>
          {RUN_STATUSES[run.status].title}
        </Badge>
        {/* Значок только там, где есть что сказать: пустой «!» учил бы
            человека нажимать и ничего не находить. Место под него
            держится всегда — пустым местом, а не спрятанным значком. */}
        {run.reason !== null ? (
          <RunReason reason={run.reason} status={run.status} />
        ) : (
          <Box w={HINT_SLOT} style={{ flexShrink: 0 }} aria-hidden="true" />
        )}
      </Group>
      {ACTIVE.has(run.status) && (
        <Text size="xs" c="dimmed">
          {aliveFor(run.alive_at)}
        </Text>
      )}
      {/* Кто запустил (ТЗ: «кто, когда, сколько потратил») — именем до «@»: колонка
          узкая, почта целиком — в подсказке и в отчёте прогона. */}
      {run.started_by ? (
        <Text size="xs" c="dimmed" truncate maw="100%" title={run.started_by}>
          запустил {run.started_by.split('@', 1)[0]}
        </Text>
      ) : null}
      {/* В колонке состояния, а не у числа ключей: это про то, чем
          кончился прогон, и в узкой колонке ключей метка не помещается. */}
      {lostKeywords(run) > 0 && (
        <Text size="xs" c="red">
          без выдачи: {lostKeywords(run)} из {formatNumber(run.keywords)}
        </Text>
      )}
    </Stack>
  );
}

/** Колонка «Вход»: число и слово под ним — ключей или конкурентов, домены конкурентов —
 *  подсказкой. Одно число «1» не отличало прогон по ключу от прогона по конкуренту (проверка
 *  прода 21.10.2026), а «0» читалось бы прогоном без входа. */
function EntryCell({ run }: { run: RunCard }) {
  const rivals = competitorsOf(run);
  const [count, word] =
    rivals.length > 0
      ? [rivals.length, plural(rivals.length, 'конкурент', 'конкурента', 'конкурентов')]
      : [run.keywords, plural(run.keywords, 'ключ', 'ключа', 'ключей')];
  return (
    <Stack
      gap={0}
      align="center"
      title={rivals.length > 0 ? rivals.map((rival) => shownHost(rival)).join(', ') : undefined}
    >
      <Text size="sm">{formatNumber(count)}</Text>
      <Text size="xs" c="dimmed">
        {word}
      </Text>
    </Stack>
  );
}

function HistoryRow({ run, from }: { run: RunCard; from: string }) {
  return (
    <Table.Tr>
      {/* «№27 · США» — одной строкой, дата — второй: ячейка в три строки делала строку
          истории выше соседних колонок (аудит экранов 09.10.2026). */}
      <Table.Td>
        <Text fw={500}>
          {/* Номер — ссылка на отчёт прогона, как домен в таблице доноров — на карточку:
              строка не раздувается кнопкой, а ссылку открывают и в новой вкладке. Чернила,
              а не акцент, и подчёркнута всегда — иначе ссылку не отличить от текста. */}
          <Anchor
            component={Link}
            to={`/runs/${run.id}`}
            state={{ from }}
            c="var(--ink)"
            underline="always"
            fw={500}
          >
            <VisuallyHidden>Отчёт прогона </VisuallyHidden>№{run.id}
          </Anchor>{' '}
          <Text span size="sm" fw={400} c="dimmed">
            · {countryTitle(run.country)}
          </Text>
        </Text>
        <Text size="xs" c="dimmed">
          {formatDateTime(run.started_at)}
        </Text>
      </Table.Td>
      <Table.Td>
        <StatusCell run={run} />
      </Table.Td>
      <Table.Td>
        <EntryCell run={run} />
      </Table.Td>
      <Table.Td>
        {formatNumber(run.hosts)}
        {excludedIn(run) ? (
          <Text size="xs" c="dimmed">
            исключено {excludedIn(run)}
          </Text>
        ) : null}
      </Table.Td>
      <Table.Td>{formatNumber(run.estimated_units)}</Table.Td>
      <Table.Td>{formatNumber(run.actual_units)}</Table.Td>
      <Table.Td>
        {/* Расхождение сметы и факта — единственная проверка сметы.
            Без неё оценка расхода ничем не подтверждается. */}
        {run.estimate_error === null
          ? '—'
          : `${run.estimate_error > 0 ? '+' : ''}${(run.estimate_error * 100).toFixed(0)}%`}
      </Table.Td>
      <Table.Td>
        {/* Доля расхождений человека с судьёй — единственная проверка
            судьи, как расхождение сметы и факта — проверка сметы. */}
        {judgeCut(run) === null ? (
          <Text size="xs" c="dimmed">
            выключен
          </Text>
        ) : (
          <Text size="sm">отрезал бы {judgeCut(run)}</Text>
        )}
        <JudgeSilence run={run} />
        <JudgeBlind run={run} />
        <TopicSilence run={run} />
        {/* Цвет несёт значок, а не текст: янтарь — «нужно внимание»,
            и на подложке значка чернила держат норму контраста. */}
        {run.reviewed === 0 ? (
          <Text size="xs" c="dimmed">
            человек не смотрел
          </Text>
        ) : (
          <Badge variant="light" size="sm" color={run.disagreements > 0 ? 'yellow' : 'green'}>
            расходится {run.disagreements} из {run.reviewed} ·{' '}
            {Math.round((run.disagreements / run.reviewed) * 100)}%
          </Badge>
        )}
      </Table.Td>
      <Table.Td>
        <ReviewCell run={run} from={from} />
      </Table.Td>
    </Table.Tr>
  );
}

/** Почему сумма «Рассмотреть» по строкам больше числа у «Прогона» в меню (проверка прода
 *  10.10.2026): домен, ждущий в нескольких очередях, — в каждой строке,
 *  а меню считает его один раз. Таких нет — подсказки нет. В «i» у заголовка «Рассмотрение»,
 *  а не абзацем под таблицей (разведка 10.11.2026): 32 слова во всю ширину, а число ждущих
 *  и так стоит у «Прогона» в меню — на экране оно один раз. */
function SharedQueues({ waiting, shared }: { waiting: number; shared: number }) {
  return (
    <InfoHint name="Почему в строках больше, чем в меню" width={320} interactive>
      <Text size="sm">
        Решения ждут {formatNumber(waiting)} {plural(waiting, 'домен', 'домена', 'доменов')} — это
        число у «Прогона» в меню. {formatNumber(shared)} из них стоят в очередях нескольких
        прогонов: в строках такой домен посчитан в каждой своей очереди, в меню — один раз.
      </Text>
    </InfoHint>
  );
}

/** Колонки страницы: у «Рассмотрения» — «i» про общие очереди, когда они есть. */
function columnsOf(view: RunsPage | null): Column[] {
  if (view === null || !(view.review_shared > 0)) return COLUMNS;
  const hint = <SharedQueues waiting={view.review_waiting} shared={view.review_shared} />;
  return COLUMNS.map((column) => (column.title === 'Рассмотрение' ? { ...column, hint } : column));
}

interface Props {
  view: RunsPage | null;
  page: number;
  onPage: (next: number) => void;
}

export function RunHistory({ view, page, onPage }: Props) {
  const rows = view?.runs ?? [];
  const pages = pagesOf(view);
  const { search } = useLocation();

  return (
    <Card className="glass" p="xs">
      {/* Таблица шире телефона — на узком окне уезжает в прокрутку, а не
          ужимает колонки. */}
      <Table.ScrollContainer minWidth={MIN_WIDTH}>
        <Table
          className="dataTable runsTable"
          layout="fixed"
          verticalSpacing="sm"
          horizontalSpacing="xs"
        >
          <ColumnsHead columns={columnsOf(view)} />
          <Table.Tbody>
            {rows.map((run) => (
              <HistoryRow key={run.id} run={run} from={search} />
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      {view !== null && view.total === 0 && (
        <Text size="sm" c="dimmed" p="lg">
          Прогонов ещё не было. Первый появится здесь сразу после запуска — вместе со сметой, с
          которой его потом сравнят.
        </Text>
      )}
      <PageSwitch
        label="Страницы истории прогонов"
        page={page}
        pages={pages}
        onChange={onPage}
        pt="xs"
        pb="sm"
      />
    </Card>
  );
}
