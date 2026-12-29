/**
 * Очередь писем продаж: подключены ли продажи, цепочка гипотезы, сборка и отправка пачкой.
 *
 * **Экран ничего не решает сам.** Подключены ли продажи и чего не хватает, полна ли
 * цепочка, сколько лидов ждёт письма — называет сервер (`GET /sales/queue`) тем же
 * правилом, каким откажут сборка и отправка. Не подключены — кнопки закрыты, и причины
 * названы словами отказа. Отказ сервера на нажатие (настройки сменились между чтением и
 * нажатием) — тоже словами: у кнопки сборки, а у пачки — словами общей кнопки.
 *
 * **Сборка — по гипотезе, пачка — по всем.** Сборка пишет первые письма лидам выбранной
 * гипотезы и ничего не отправляет: модель на каждое письмо — минуты, поэтому задачей.
 * Пачка — общая кнопка почты (`letters/SendQueue`) с этапом продаж, своей у продаж нет:
 * она берёт письма всех гипотез, кнопка называет их число, а вкладка говорит это словами
 * до нажатия. Кнопка пачки — только у кого есть право отправки; сборка без него закрыта
 * строкой почему (`WriteRight`): она пишет письма адресатам и тратит модель. Пока включена
 * автоотправка, кнопки пачки нет (решение владельца 13.10): пачка выбрала бы дневной лимит
 * ящиков за секунды, мимо паузы между письмами ящика, — вместо неё строка сервера, что письма
 * уходят сами и как отправить вручную.
 *
 * **«Писем за раз» держит набранное** (`components/NumberField`, правило `numberText`):
 * `NumberInput` подменял стёртое поле и «05» умолчанием посреди набора. Число — целое в
 * границах сервера (`limit_max`, тот же потолок, что у тела сборки); что с набранным не так —
 * словами у поля, и без годного числа «Собрать очередь» закрыта: запроса нет.
 *
 * **Отличие каждого письма — под строкой задачи**, когда сборка кончилась: лид, отличие
 * словами сервера, принятые зоны, вызовов модели, в очереди или ждёт (`BuildLetters`). Какие
 * переписанные зоны принять, чтобы письмо легло в коридор, подбирает сборка, а ни один набор
 * не лёг — зовёт модель заново сама; ждущие — первыми, длинный список — по «Показать все».
 * Добивки письма — в его строке, их тексты — по раскрытию (`BuildLetter`): здесь смотрят
 * очередь перед отправкой пачки, а добивки уйдут сами.
 *
 * **Автоотправка и автосборка — строкой сервера каждая** (`AutoLines`): включены ли, как часто
 * уходят письма, сколько их сейчас в окне получателя и почему проход стоит; хватает ли очереди
 * на сутки, кого соберёт сама или почему нет. Экран слова не пересчитывает: их говорит тот же
 * снимок, каким судит проход по расписанию.
 *
 * **«Лидов без письма» — все готовые лиды гипотезы без письма**, а под числом — скольким из них
 * сборка напишет (`will_write`, её же решением, тот же счёт, что «напишет» на «Рассылке»):
 * остальных она пока ждёт, почему — там же. Обещание «напишет» — только про эту часть, и «собирать
 * нечего» — по ней же: лидов, которым сборка напишет, и писем в очереди нет — «Собрать очередь»
 * закрыта, даже если без письма кто-то есть (их число и вход в «Рассылку» — в той же строке).
 *
 * **Когда уйдёт очередь продаж — одной строкой под числами** (`QueueEtaLine`): день из прогноза
 * рассылки и ссылка на вкладку «Рассылка», где план по дням, факт и ящики. Тот же ответ и тот же
 * ключ кэша, что у вкладки: срок на двух вкладках — одно число.
 *
 * **Одно число — один раз** (разведка экранов 10.11.2026): «В очереди продаж — всех гипотез» не
 * плиткой, когда оно равно очереди гипотезы — другие гипотезы ничего не ждут, и вторая плитка
 * повторила бы первую. Пачки нет, пока включена автоотправка, — строкой: головой слов сервера, а
 * целиком (как слать вручную и какая настройка) — в «i» рядом; темп уже сказан строкой режима.
 */

import {
  Alert,
  Badge,
  Button,
  Group,
  List,
  Loader,
  Select,
  SimpleGrid,
  Stack,
  Text,
} from '@mantine/core';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';

import { ApiError, refusalOf } from '../api/client';
import { fetchJob } from '../api/jobs';
import { buildSalesQueue } from '../api/sales';
import { chainLanguageTitle } from '../api/salesLabels';
import type { ChainState, HypothesisCard, SalesQueueView } from '../api/salesTypes';
import { useSession } from '../auth/AuthProvider';
import { HintLabel } from '../components/HintLabel';
import { InfoHint } from '../components/InfoHint';
import { Metric } from '../components/Metric';
import { NumberField } from '../components/NumberField';
import { numberRefusal, numberText, validNumber } from '../components/numberText';
import type { NumberRule } from '../components/numberText';
import { formatNumber } from '../format';
import { JobLine } from '../jobs/JobLine';
import { ACTIVE_JOB } from '../jobs/startedJob';
import { SendQueue } from '../letters/SendQueue';
import { notify } from '../notices';
import { forget, remember, remembered } from '../storage';
import { AutoLines } from './AutoLines';
import { BuildLetter } from './BuildLetter';
import { MailingLink, QueueEtaLine } from './QueueEtaLine';
import { nothingToSend, QueueOutcome } from './QueueOutcome';
import { reasonHead } from './mailingData';
import { buildJobKey, buildLetters, QUEUE_QUERY_KEY, queueLine, useSalesQueue } from './queueData';
import { useMayWrite, WriteRight } from './WriteRight';

/** Писем за раз, пока человек не поправил: как у сборки писем доноров. */
const DEFAULT_LIMIT = 50;

/** Писем сборки на экране сразу: читают первые — ждущие идут первыми, — остальные по
 *  «Показать все», как строки отчёта загрузки. */
const SHOWN_LETTERS = 10;

/** «Писем за раз» — целое от единицы до потолка сервера: тем же правилом, что тело сборки. */
function limitRule(view: SalesQueueView): NumberRule {
  return { decimals: 0, min: 1, max: view.limit_max };
}

/** Что с набранным не так — словами. Стёртое поле — «впишите», а не умолчание: умолчания
 *  никто не набирал. */
function limitRefusal(text: string, rule: NumberRule): string | null {
  return text.trim() === '' ? 'Впишите, сколько писем собрать' : numberRefusal(text, rule);
}

function Connection({ view }: { view: SalesQueueView }) {
  if (view.connected) {
    return (
      <Group gap="xs" px="md">
        <Badge variant="light" color="green">
          продажи подключены
        </Badge>
        <Text size="sm" c="dimmed" className="queueConnected">
          Учётка почты, отписка и «Отправитель» на месте. Письмо со старой ценой ждёт повторной
          сборки, с непроверенным адресом — проверки адреса.
        </Text>
      </Group>
    );
  }
  return (
    <Alert
      color="yellow"
      title="Продажи к почте не подключены"
      mx="md"
      // Имя настройки сервера — одно слово длиннее телефона (`OUTREACH_SALES_SENDGRID_API_KEY`):
      // без переноса где угодно плашка растягивалась по нему и срезала строки справа на
      // 21 px (снимок 390 px, 09.10.2026).
      styles={{ message: { overflowWrap: 'anywhere' } }}
    >
      <Text size="sm">Письма не соберутся и не уйдут, пока не исправлено:</Text>
      <List size="sm" mt={4} spacing={4}>
        {view.missing.map((why) => (
          <List.Item key={why}>{why}</List.Item>
        ))}
      </List>
    </Alert>
  );
}

/** Цепочка языка одной строкой: полна ли и чья — словами сервера. */
function chainLine(state: ChainState): string {
  const whose = state.source === 'own' ? 'своя цепочка гипотезы' : 'общая цепочка';
  if (state.missing.length === 0) return `${whose} полна — все шаблоны на этом языке есть.`;
  return `${whose}: нет ${state.missing.join(', ')} — лиды на этом языке ждут.`;
}

function Chains({ chains }: { chains: ChainState[] }) {
  return (
    <Stack gap={4} px="md">
      {chains.map((state) => (
        <Group key={state.language} gap="xs" wrap="nowrap" align="flex-start">
          <Badge
            variant="light"
            color={state.missing.length === 0 ? 'green' : 'yellow'}
            className="queueChainBadge"
          >
            {chainLanguageTitle(state.language)}
          </Badge>
          <Text size="sm" className="queueChain">
            {chainLine(state)}
          </Text>
        </Group>
      ))}
    </Stack>
  );
}

/** Письма сборки по одному — под строкой задачи, когда сборка кончилась: лид, отличие,
 *  принятые зоны, попыток, в очереди или ждёт. Исход задачи — из того же кэша, что у
 *  `JobLine`: второго опроса нет. */
function BuildLetters({ jobId }: { jobId: string }) {
  const [all, setAll] = useState(false);
  const job = useQuery({
    queryKey: ['job', jobId],
    queryFn: () => fetchJob(jobId),
    retry: false,
  });
  const letters = job.data?.state === 'done' ? buildLetters(job.data.report) : [];
  if (letters.length === 0) return null;
  const shown = all ? letters : letters.slice(0, SHOWN_LETTERS);
  return (
    <Stack gap={4}>
      <List size="sm" spacing={2} aria-label="Письма сборки">
        {shown.map((letter) => (
          <List.Item key={letter.lead_id}>
            <BuildLetter letter={letter} />
          </List.Item>
        ))}
      </List>
      {shown.length < letters.length && (
        <Group gap="sm">
          <Text size="sm" c="dimmed">
            Показаны {formatNumber(shown.length)} из {formatNumber(letters.length)} писем сборки.
          </Text>
          <Button variant="subtle" size="compact-sm" className="press" onClick={() => setAll(true)}>
            Показать все
          </Button>
        </Group>
      )}
    </Stack>
  );
}

/** Собирать нечего: лидов, которым сборка напишет, и писем в очереди у гипотезы нет. Без письма могут
 *  остаться те, кого сборка ждёт, — их число и вход в «Рассылку», где сказано почему. Подпись ссылки —
 *  своя («почему, сказано…»), а не «подробнее в «Рассылке»», как у строки срока выше: две одинаковые
 *  ссылки на одном экране читались бы повтором (снимок стенда 26.10.2026). */
function NothingToBuild({ view }: { view: SalesQueueView }) {
  return (
    <Text size="sm" c="dimmed" className="queueNothing">
      Лидов, которым сборка напишет, и писем в очереди у гипотезы нет — собирать нечего
      {view.unwritten === 0 ? (
        '.'
      ) : (
        <>
          ; без письма {formatNumber(view.unwritten)} —{' '}
          <MailingLink hypothesis={view.hypothesis_id}>почему, сказано в «Рассылке»</MailingLink>.
        </>
      )}
    </Text>
  );
}

function BuildQueue({ view }: { view: SalesQueueView }) {
  const client = useQueryClient();
  const mayWrite = useMayWrite();
  const hypothesis = view.hypothesis_id;
  const rule = limitRule(view);
  const [typed, setTyped] = useState(() => numberText(Math.min(DEFAULT_LIMIT, view.limit_max)));
  // Число берётся при нажатии: набранное не годится — числа нет, и кнопка закрыта.
  const limit = validNumber(typed, rule);
  const [jobId, setJobId] = useState<string | null>(() => remembered(buildJobKey(hypothesis)));
  // JobLine ведёт опрос. Здесь наблюдаем тот же кэш и различаем ожидание и ошибку чтения.
  const job = useQuery({
    queryKey: ['job', jobId],
    queryFn: () => fetchJob(jobId ?? ''),
    enabled: false,
    retry: false,
  });
  const missing = job.error instanceof ApiError && job.error.status === 404;
  const state = job.data?.state;
  const building =
    jobId !== null && !missing && (job.isError || state === undefined || ACTIVE_JOB.has(state));
  // Сервер хранит итог неделю. Устаревший номер забываем только у своей гипотезы.
  // Сообщение остаётся на экране до следующей постановки, опрос старой задачи прекращается.
  useEffect(() => {
    if (!missing || jobId === null) return;
    const key = buildJobKey(hypothesis);
    if (remembered(key) === jobId) forget(key);
  }, [hypothesis, jobId, missing]);
  const build = useMutation({
    mutationFn: (count: number) => buildSalesQueue({ hypothesis_id: hypothesis, limit: count }),
    onSuccess: (queued) => {
      // Номер постоянный. Сбрасываем прежний итог до показа новой задачи, чтобы старое
      // состояние «готово» не открыло кнопку во время первого запроса новой сборки.
      void client.resetQueries({ queryKey: ['job', queued.job_id], exact: true });
      setJobId(queued.job_id);
      remember(buildJobKey(hypothesis), queued.job_id);
      notify({ message: 'Сборка очереди ушла в очередь задач', color: 'green' });
    },
  });
  // Собирать нечего — по тем, кому сборка напишет (`will_write`), а не по всем без письма: лиды, которых
  // она ждёт (сайт у другого направления, нет цепочки на языке), «Собрать очередь» не откроют.
  const empty = view.will_write === 0 && view.queued === 0;
  return (
    <Stack gap={6} px="md">
      <Group align="flex-end" gap="md" wrap="wrap">
        {/* Пояснение — в «i» у подписи (`HintLabel`), как у «За раз» на «Письмах»: строка
            под полем раздувала его до своей ширины. Подпись — не `<label>`: в ней кнопка.
            Отказ — над полем: ряд с кнопкой выровнен по низу и не пляшет. */}
        <NumberField
          label={
            <HintLabel
              label="Писем за раз"
              hint="На одно письмо может уйти несколько вызовов модели."
            />
          }
          labelProps={{ labelElement: 'div' }}
          aria-label="Писем за раз"
          value={typed}
          onChange={setTyped}
          error={limitRefusal(typed, rule)}
          refusalAbove
          // Поле — по числу (до трёх знаков), а не 180 px; колонка — по подписи: «Писем за раз»
          // с «i» в 6,5rem вставала в две строки (аудит экранов 09.10.2026, как у порогов).
          styles={{ wrapper: { width: '6.5rem' } }}
          disabled={!mayWrite}
        />
        <Button
          className="press"
          disabled={!mayWrite || !view.connected || empty || limit === null || building}
          loading={build.isPending}
          onClick={() => {
            if (limit !== null && !building && !build.isPending) build.mutate(limit);
          }}
        >
          Собрать очередь
        </Button>
      </Group>
      {!mayWrite && <WriteRight what="Собирает очередь" />}
      {empty ? <NothingToBuild view={view} /> : null}
      {build.error !== null ? (
        <Alert color="red" title="Очередь не собрана">
          {refusalOf(build.error)}
        </Alert>
      ) : null}
      {jobId !== null && job.isPending ? (
        <Text size="sm" role="status">
          Проверяем состояние сборки…
        </Text>
      ) : null}
      {jobId !== null && job.error !== null ? (
        <Alert
          color="yellow"
          title={missing ? 'Предыдущая задача не найдена' : 'Состояние сборки неизвестно'}
        >
          <Stack gap={6} align="flex-start">
            <Text size="sm">{refusalOf(job.error)}</Text>
            {!missing && (
              <Button
                variant="light"
                size="compact-sm"
                loading={job.isFetching}
                onClick={() => void job.refetch()}
              >
                Проверить состояние сборки
              </Button>
            )}
          </Stack>
        </Alert>
      ) : null}
      {jobId !== null && !missing ? (
        <>
          <JobLine
            jobId={jobId}
            describe={(report) => queueLine(report, nothingToSend(report, view))}
            idle={(report) => nothingToSend(report, view)}
            onFinished={() => void client.invalidateQueries({ queryKey: QUEUE_QUERY_KEY })}
          />
          <QueueOutcome jobId={jobId} view={view} />
          <BuildLetters jobId={jobId} />
        </>
      ) : null}
    </Stack>
  );
}

function HypothesisQueue({ hypothesis }: { hypothesis: number }) {
  const client = useQueryClient();
  const { can } = useSession();
  const queue = useSalesQueue(hypothesis);
  const view = queue.data;
  if (view === undefined) {
    if (!queue.error) return <Loader aria-label="Загружаем очередь писем" m="md" />;
    return (
      <Alert color="red" title="Очередь писем не загрузилась">
        {refusalOf(queue.error)}
      </Alert>
    );
  }
  return (
    <Stack gap="md">
      <Connection view={view} />
      <Chains chains={view.chains} />
      <QueueTiles view={view} />
      <QueueEtaLine hypothesis={hypothesis} />
      <AutoLines autosend={view.autosend} autobuild={view.autobuild} />
      <BuildQueue key={hypothesis} view={view} />
      {/* Без своей карточки: на телефоне её поля съедали ширину, и кнопка пачки
          резала своё число (снимок 390 px, 07.10.2026). Пока включена автоотправка, кнопки
          нет — строка сервера вместо неё (`batch_off`): тем же правилом откажет и маршрут. */}
      {can('send') ? (
        <Stack gap={6} px="md">
          {view.batch_off !== null ? (
            <BatchOff words={view.batch_off} />
          ) : (
            <>
              <Text size="sm" c="dimmed">
                Пачка берёт очередь продаж целиком — письма всех гипотез, не только выбранной.
              </Text>
              <SendQueue
                stage="sales"
                count={view.stage_queued}
                batchMax={view.batch_max}
                blocked={!view.connected}
                onFinished={() => void client.invalidateQueries({ queryKey: QUEUE_QUERY_KEY })}
              />
            </>
          )}
        </Stack>
      ) : null}
    </Stack>
  );
}

/** Числа очереди плитками; «всех гипотез» — только когда в очереди ждут письма и других гипотез. */
function QueueTiles({ view }: { view: SalesQueueView }) {
  const others = view.stage_queued !== view.queued;
  return (
    <SimpleGrid cols={{ base: 1, xs: others ? 3 : 2 }} spacing="sm" px="md">
      <Metric
        title="Лидов без письма"
        value={formatNumber(view.unwritten)}
        hint={`сборка напишет ${formatNumber(view.will_write)}`}
      />
      <Metric title="Писем гипотезы в очереди" value={formatNumber(view.queued)} />
      {others ? (
        <Metric title="В очереди продаж — всех гипотез" value={formatNumber(view.stage_queued)} />
      ) : null}
    </SimpleGrid>
  );
}

/** Пачки нет, пока включена автоотправка: голова слов сервера — строкой, целиком — в «i». */
function BatchOff({ words }: { words: string }) {
  const head = reasonHead(words);
  return (
    <Group gap={4} wrap="nowrap" align="flex-start">
      <Text size="sm" c="dimmed" className="queueBatchOff">
        {head === words ? words : `${head}.`}
      </Text>
      {head === words ? null : (
        <InfoHint name="Почему пачки нет" width={360}>
          {words}
        </InfoHint>
      )}
    </Group>
  );
}

interface PaneProps {
  hypotheses: HypothesisCard[];
  /** Гипотеза раздела из адреса; не выбрана — первая: сборка идёт по одной гипотезе. */
  hypothesis: number | null;
  onHypothesis: (hypothesis: number) => void;
}

export function QueuePane({ hypotheses, hypothesis, onHypothesis }: PaneProps) {
  const chosen = hypothesis ?? hypotheses[0]?.id ?? null;
  if (chosen === null) {
    return (
      <Text size="sm" c="dimmed" px="md">
        Гипотез пока нет. Очередь собирается из лидов гипотезы — загрузите базу.
      </Text>
    );
  }
  return (
    <Stack gap="md">
      <Group justify="space-between" align="flex-end" wrap="wrap" gap="md" px="md">
        {/* Вступление — одной строкой, остальное — в «i» (аудит экранов 09.10.2026). */}
        <Group gap={4} wrap="nowrap" align="flex-start" style={{ flex: '1 1 20rem', minWidth: 0 }}>
          <Text size="sm">
            Сборка пишет первые письма лидам гипотезы, которые готовы к письмам, и ничего не
            отправляет.
          </Text>
          <InfoHint name="Как уходят письма продаж" width={340}>
            Уходят письма общей отправкой — пачкой или по одному, а при автоотправке — сами, по
            одному с ящика в окне получателя; добивки идут сами, в той же переписке.
          </InfoHint>
        </Group>
        <Select
          label="Гипотеза"
          allowDeselect={false}
          data={hypotheses.map((row) => ({ value: String(row.id), label: row.name }))}
          value={String(chosen)}
          onChange={(value) => {
            if (value !== null) onHypothesis(Number(value));
          }}
          w={{ base: '100%', xs: 280 }}
        />
      </Group>
      <HypothesisQueue key={chosen} hypothesis={chosen} />
    </Stack>
  );
}
