/**
 * Письма: очередь на отправку с предпросмотром.
 *
 * Единственный экран, где человек смотрит на текст до того, как тот
 * уйдёт постороннему. Отсюда всё его устройство.
 *
 * **Очередь слева, письмо справа.** Список нужен, чтобы выбирать,
 * а решение принимают по тексту — значит текст не прячется за щелчком
 * в отдельное окно. На узком окне столбцы складываются в один.
 *
 * **Отправка — по одному письму.** Кнопки «отправить всё» здесь нет
 * и не будет: она отменяет смысл экрана.
 *
 * **Что мешает отправке, сказано до нажатия, а не после.** Незаполненная
 * обязательная настройка и ненастоящий транспорт — не мелкий шрифт внизу,
 * а предупреждение рядом с кнопкой, и кнопка при первом из них
 * не нажимается.
 *
 * **Этапы не смешиваются.** Вопрос донору о цене и оффер рекламодателю
 * читаются разными глазами и уходят с разных доменов: у каждого своя
 * очередь, свой текст по умолчанию и своя воронка. У рекламодателей нет
 * прогонов — их находит обход доноров, — поэтому и выбора прогонов нет.
 *
 * **Смена этапа не перерисовывает экран.** Заголовок и переключатель стоят,
 * прежняя очередь видна приглушённой, пока не придёт новая, и не нажимается:
 * письмо одного этапа под переключателем другого — не то, что отправляют.
 * Раньше экран целиком сменялся значком загрузки и рисовался заново — «как
 * будто страница загружается заново» (замечание 25.09.2026).
 *
 * **Выбранное письмо всегда на виду.** На широком окне предпросмотр
 * закреплён рядом с очередью: письмо из середины списка открывалось в
 * четырёх с половиной тысячах пикселей выше окна. На узком предпросмотр
 * стоит над очередью, и выбор письма прокручивает к нему — а не оставляет
 * его после семидесяти семи строк списка.
 *
 * **Этапы — своими пунктами меню** (23.10.2026: «Письма» и «Диалоги» у Этапа 1 и Этапа 2 —
 * раздельно): «Письма донорам» — `?stage=donors`, без
 * переключателя; «Письма рекламодателям» — `?stage=advertisers`, переключатель из двух
 * аудиторий Этапа 2 (`targets.targetsOf`). Экран тот же, суженный адресом; без части —
 * прежний, со всеми тремя. Смена части — другой экран: выбор письма, правка текста и
 * прогоны одной части в другую не переезжают.
 *
 * **Как устроены письма адресата — в «i»** (слово владельца 10.11.2026): у переключателя
 * адресата, а где его нет («Письма донорам») — у заголовка. Под заголовком — только факты:
 * почта, «Ещё не писали», ждущие адреса и ждущие проверки адреса (`CheckLine`, 11.11.2026).
 *
 * **Письма без ответа — «Ждём ответа» под очередью** (`AwaitingReplies`, 16.11.2026): «Диалоги»
 * показывают только переписки с ответом, остальные переписки этапа — здесь, свёрнутой строкой.
 *
 * **Без обоих этапов — один отказ раздела, а не три отказа сервера** (проверка прода 10.11.2026):
 * учётка только продаж по прямой ссылке видела «Очередь не загрузилась» и два красных блока над
 * ней — каждый запрос экрана получал свой 403. Писем этих этапов у неё нет: экран говорит это
 * тем же «Раздел недоступен», что закрытый раздел (`RequireAccess`), и ничего не спрашивает.
 */

import { Alert, Badge, Button, Card, Grid, Group, Loader, Stack, Text } from '@mantine/core';
import { useMediaQuery, useReducedMotion } from '@mantine/hooks';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { RefObject } from 'react';
import { useSearchParams } from 'react-router-dom';

import { refusalOf } from '../api/client';
import { buildLetters, editLetter, listLetters, sendLetter, skipLetter } from '../api/letters';
import { mailSettingsList, settingsInWords } from '../api/labels';
import type { Corridor, LetterDraft, LetterStage, LettersView, QueuedLetter } from '../api/types';
import { useSession } from '../auth/AuthProvider';
import { RequireAccess } from '../auth/RequireAccess';
import { PageHead } from '../components/PageHead';
import { StageSwitch } from '../components/StageSwitch';
import { formatNumber, formatPercent } from '../format';
import { shownAddress, shownHost } from '../hostName';
import { BuildForm, LIMIT_DEFAULT, followupDays } from './BuildForm';
import { DeferredLetters } from './DeferredLetters';
import type { BuildProps } from './BuildForm';
import { AddressLine } from './AddressLine';
import { AwaitingReplies } from './AwaitingReplies';
import { buildCheckLine, checkedHint } from './addressCheck';
import { CheckLine } from './CheckLine';
import { EmptyQueue } from './EmptyQueue';
import { draftOf, sameDraft } from './LetterDraftEditor';
import { LetterPreview, toneOf } from './LetterPreview';
import { mailTile } from './mailTile';
import { uniquenessText } from './letterText';
import { QueueHead } from './QueueHead';
import { QueueAutosendLine } from './QueueAutosend';
import { RewriteTemplated } from './RewriteTemplated';
import { SendQueue } from './SendQueue';
import type { LetterTarget } from './targets';
import {
  ABOUT,
  LETTERS_TITLES,
  addressHint,
  audienceOf,
  lettersClosed,
  lettersPart,
  poolHint,
  stageOf,
  targetOf,
  targetsOf,
} from './targets';
import { UnknownOutcome } from './UnknownOutcome';
import { remember, remembered } from '../storage';
import { JobLine, jobRestarted } from '../jobs/JobLine';
import { notify } from '../notices';

/** Уже этого очередь и письмо стоят друг под другом (граница `md` у сетки). */
const ONE_COLUMN = '(max-width: 61.99em)';

/** Прокрутка к письму: плавно, а у того, кто просил без движения, — сразу. */
function scrollTo(calm: boolean): ScrollIntoViewOptions {
  return { behavior: calm ? 'auto' : 'smooth', block: 'start' };
}

const LETTERS_QUERY_KEY = ['letters'] as const;

/** Где экран помнит номер последней сборки — у каждого этапа свой. */
const BUILD_JOB_KEY = 'letters:last-build-job';

/** Где экран помнит выбранный этап: вернувшись, человек продолжает там же. */
const STAGE_KEY = 'letters:stage';

function jobKeyOf(target: LetterTarget): string {
  return target === 'donors' ? BUILD_JOB_KEY : `${BUILD_JOB_KEY}:${target}`;
}

export function LettersPage() {
  const [params] = useSearchParams();
  const { can } = useSession();
  // Ни одного этапа писем у учётки нет — отказ раздела с названием права; экран не
  // монтируется, и запросов, на которые сервер ответил бы 403, нет.
  const closed = lettersClosed(params, can);
  if (closed !== null) return <RequireAccess permission={closed}>{null}</RequireAccess>;
  const part = lettersPart(params, can);
  return <LettersScreen key={part ?? 'all'} part={part} />;
}

/** `part` — часть из адреса: доноры, Этап 2 или `null` — все три. */
function LettersScreen({ part }: { part: LetterStage | null }) {
  const { can } = useSession();
  const queryClient = useQueryClient();
  const options = targetsOf(part);
  const [target, setTarget] = useState<LetterTarget>(() =>
    targetOf(remembered(STAGE_KEY), options),
  );
  const stage = stageOf(target);
  const [chosen, setChosen] = useState<number | null>(null);
  // После «Отправить» следующее письмо само не открывается (боевой прогон
  // 06.10): на месте кнопки оказывалось письмо другому донору, и второй
  // щелчок ушёл бы ему без подтверждения. Следующее открывает человек.
  const [held, setHeld] = useState(false);
  const [campaign, setCampaign] = useState('');
  const [limit, setLimit] = useState<number>(LIMIT_DEFAULT);
  // Сроки добивок задаются здесь, при создании рассылки: их подбирают
  // по отклику, и у рассылки, которая уже идёт, они меняться не должны.
  // Пусто — значит взять умолчание сервера.
  const [followups, setFollowups] = useState<(number | null)[]>([null, null]);
  // Правка текста письма. `null` — не трогали: тогда на сервер ничего
  // не уходит, и одноимённая рассылка дополняется своим текстом.
  const [letterEdit, setLetterEdit] = useState<LetterDraft | null>(null);
  // Прогоны рассылки: письма получают только принятые доноры выбранных.
  const [runIds, setRunIds] = useState<number[]>([]);
  // Номер последней сборки переживает перезагрузку страницы: сборка идёт
  // минутами, и человек, вернувшийся к экрану, должен увидеть, чем кончилась.
  const [buildJobs, setBuildJobs] = useState<Record<LetterTarget, string | null>>(() => ({
    donors: remembered(jobKeyOf('donors')),
    advertisers: remembered(jobKeyOf('advertisers')),
    niche: remembered(jobKeyOf('niche')),
  }));
  const buildJob = buildJobs[target];
  const oneColumn = useMediaQuery(ONE_COLUMN) === true;
  const calm = useReducedMotion();
  const previewRef = useRef<HTMLDivElement>(null);
  // Выбор письма на узком окне прокручивает к нему — один раз, после того
  // как выбранное письмо отрисовано, а не на каждую перерисовку.
  const reveal = useRef(false);

  const query = useQuery({
    queryKey: [...LETTERS_QUERY_KEY, target],
    queryFn: () => listLetters(stage, audienceOf(target)),
    // Пока идёт очередь другого этапа, стоит прежняя — приглушённой. Без
    // этого экран целиком менялся на значок загрузки и рисовался заново.
    placeholderData: keepPreviousData,
  });
  const { data, error } = query;
  const stale = query.isPlaceholderData;

  // Правка текста, выбранные прогоны и письмо — свои у каждого этапа:
  // текст вопроса донору, уехавший в оффер рекламодателю, сервер
  // не примет, а человек не поймёт, откуда он взялся.
  const switchStage = (next: LetterTarget) => {
    setTarget(next);
    setChosen(null);
    setHeld(false);
    setLetterEdit(null);
    setRunIds([]);
    remember(STAGE_KEY, next);
  };

  // `data?.letters ?? []` в теле создаёт новый массив на каждую отрисовку,
  // и наблюдатель за очередью срабатывал бы всегда. Пустой список — константа.
  const letters = useMemo(() => data?.letters ?? [], [data]);
  const defaultDays = useMemo(() => data?.followup_default ?? [], [data]);
  const letterDefault = data?.letter_default ?? null;
  const letterChanged =
    letterEdit !== null && letterDefault !== null && !sameDraft(letterEdit, draftOf(letterDefault));
  const selected = held
    ? null
    : (letters.find((letter) => letter.id === chosen) ?? letters[0] ?? null);

  // Выбранное письмо могло уйти из очереди — отправили, пропустили.
  // Тогда выбор снимается, иначе экран показывает письмо, которого
  // в очереди уже нет.
  useEffect(() => {
    if (chosen !== null && !letters.some((letter) => letter.id === chosen)) setChosen(null);
  }, [chosen, letters]);

  useEffect(() => {
    if (!reveal.current) return;
    reveal.current = false;
    previewRef.current?.scrollIntoView(scrollTo(calm));
  }, [selected?.id, calm]);

  const choose = (id: number) => {
    // Рядом с очередью письмо и так на виду; в одну колонку оно над
    // списком, и без прокрутки выбор выглядел бы как «ничего не произошло».
    if (oneColumn && id === selected?.id) {
      previewRef.current?.scrollIntoView(scrollTo(calm));
      return;
    }
    reveal.current = oneColumn;
    setHeld(false);
    setChosen(id);
  };

  const refresh = () => queryClient.invalidateQueries({ queryKey: LETTERS_QUERY_KEY });

  const build = useMutation({
    mutationFn: () =>
      buildLetters({
        campaign: campaign.trim(),
        stage,
        audience: audienceOf(target),
        limit,
        followup_days: followupDays(followups, defaultDays),
        ...(letterChanged && letterEdit !== null ? { letter: letterEdit } : {}),
        // У рекламодателей прогонов нет: сервер откажет, если их прислать.
        ...(stage === 'donors' ? { run_ids: runIds } : {}),
      }),
    onSuccess: async (queued) => {
      setBuildJobs((was) => ({ ...was, [target]: queued.job_id }));
      remember(jobKeyOf(target), queued.job_id);
      // Номер сборки вкладки постоянный — сборка одна за раз: под ним уже новая задача.
      void jobRestarted(queryClient, queued.job_id);
      await refresh();
      notify({
        message: 'Сборка ушла в очередь задач: каждое письмо стоит вызова модели, это минуты',
        color: 'green',
      });
    },
    onError: (failure) =>
      notify({
        title: 'Не собрали',
        message: settingsInWords(refusalOf(failure)),
        color: 'red',
      }),
  });

  const send = useMutation({
    mutationFn: (id: number) => sendLetter(id),
    onSuccess: async (result) => {
      setHeld(true);
      await refresh();
      notify({
        message: result.real
          ? `Письмо ушло с ящика ${shownAddress(result.sender_email)}`
          : `Письмо помечено отправленным, но наружу НЕ ушло: транспорт не настроен`,
        color: result.real ? 'green' : 'yellow',
      });
    },
    onError: (failure) =>
      notify({
        title: 'Не отправили',
        message: settingsInWords(refusalOf(failure)),
        color: 'red',
      }),
  });

  const skip = useMutation({
    mutationFn: (id: number) => skipLetter(id),
    onSuccess: async () => {
      await refresh();
      notify({
        message: `Письмо убрано из очереди, этот ${ABOUT[target].who} в следующей сборке не появится`,
        color: 'yellow',
      });
    },
    onError: (failure) =>
      notify({
        title: 'Не убрали',
        message: settingsInWords(refusalOf(failure)),
        color: 'red',
      }),
  });

  const save = useMutation({
    mutationFn: ({ id, subject, body }: { id: number; subject: string; body: string }) =>
      editLetter(id, { subject, body }),
    onSuccess: async (letter) => {
      await refresh();
      notify({
        message: `Сохранено, отличие от шаблона — ${
          data === undefined
            ? formatPercent(letter.uniqueness)
            : uniquenessText(letter.uniqueness, data.corridor)
        }`,
        color: letter.verdict === null ? 'green' : 'yellow',
      });
    },
    onError: (failure) =>
      notify({
        title: 'Не сохранили',
        message: settingsInWords(refusalOf(failure)),
        color: 'red',
      }),
  });

  return (
    <Stack gap="lg">
      <Card className="glassPanel" p="xl">
        <Stack gap="md">
          {/* Заголовок и переключатель стоят при любой загрузке и любом
              отказе: без переключателя с этапа, который не загрузился,
              было бы не уйти. */}
          <Stack gap={6}>
            {/* Выбрать не из чего — переключателя нет, и пояснение — в «i» у заголовка. */}
            <PageHead
              title={part === null ? 'Письма' : LETTERS_TITLES[part]}
              {...(options.length > 1 ? {} : { hint: ABOUT[target].lead })}
            />
            <StageSwitch
              label="Кому письма"
              value={target}
              onChange={switchStage}
              stages={options}
              lead={ABOUT[target].lead}
            />
          </Stack>

          {data === undefined && error === null ? (
            <Loader size="sm" aria-label="Загружаем очередь писем" />
          ) : null}
          {data === undefined && error !== null ? (
            <Alert color="red" title="Очередь не загрузилась">
              {refusalOf(error)}
            </Alert>
          ) : null}

          {data !== undefined ? (
            <QueueControls
              view={data}
              target={target}
              stale={stale}
              canSend={can('send')}
              campaign={campaign}
              onCampaign={setCampaign}
              limit={limit}
              onLimit={setLimit}
              followups={followups}
              onFollowups={setFollowups}
              building={build.isPending}
              onBuild={() => build.mutate()}
              buildJob={buildJob}
              onBuildFinished={() => void refresh()}
              runIds={runIds}
              onRunIds={setRunIds}
              letterEdit={letterEdit}
              onLetterEdit={setLetterEdit}
            />
          ) : null}
        </Stack>
      </Card>

      {/* Зависшие письма — над пачкой: их исход решают до того, как слать дальше. У каждой
          вкладки свои: письмо бизнеса ниши решают там, откуда ушла его пачка. */}
      <UnknownOutcome stage={stage} audience={audienceOf(target)} canSend={can('send')} />
      {/* Ушли, а сервер получателя не принимает: платформа повторяет, исход придёт сам. */}
      <DeferredLetters stage={stage} audience={audienceOf(target)} />

      {/* Пачка — вкладки: на «Бизнесам ниши» уходят только их письма, на «Рекламодателям» —
          только письма по найденной ссылке; число на кнопке — очередь этой вкладки. */}
      {data !== undefined ? (
        <QueueHead
          total={data.queued_total}
          letters={letters}
          corridor={data.corridor}
          send={
            <Stack gap={6}>
              {/* Письма, оставшиеся шаблоном из-за отказа модели, — переписать до отправки. */}
              {can('send') && !stale ? (
                <RewriteTemplated
                  key={target}
                  stage={stage}
                  audience={audienceOf(target)}
                  count={data.templated ?? 0}
                  onFinished={() => void refresh()}
                />
              ) : null}
              {can('send') && !stale ? (
                <SendQueue
                  stage={stage}
                  audience={audienceOf(target)}
                  count={data.queued_total}
                  batchMax={data.batch_max}
                  blocked={data.blocked_by.length > 0}
                  blockedWhy={`Не нажимается, пока не задано ${mailSettingsList(data.blocked_by)}`}
                  autosend={data.autosend}
                  onFinished={() => void refresh()}
                />
              ) : null}
              {/* Очередь, которая уходит сама: строка и «Остановить» — под кнопкой пачки. */}
              {data.autosend && !stale ? (
                <QueueAutosendLine
                  stage={stage}
                  audience={audienceOf(target)}
                  autosend={data.autosend}
                  canStop={can('send')}
                  onChanged={() => void refresh()}
                />
              ) : null}
            </Stack>
          }
        />
      ) : null}

      {data !== undefined ? (
        <Queue
          view={data}
          target={target}
          stale={stale}
          letters={letters}
          selected={selected}
          previewRef={previewRef}
          canSend={can('send')}
          busy={send.isPending || skip.isPending || save.isPending}
          onChoose={choose}
          onSend={(id) => send.mutate(id)}
          onSkip={(id) => skip.mutate(id)}
          onSave={(id, subject, body) => save.mutate({ id, subject, body })}
        />
      ) : null}

      {/* Переписки этапа без ответа (16.11.2026): ответившие — в «Диалогах». Под очередью
          и свёрнуты в строку с числом: работа экрана — очередь. Список — этапа целиком,
          на обеих вкладках рекламодателей один. */}
      <AwaitingReplies key={stage} stage={stage} />
    </Stack>
  );
}

interface ControlsProps extends BuildProps {
  /** Показана очередь прежнего этапа, пока идёт новая. */
  stale: boolean;
  canSend: boolean;
  buildJob: string | null;
  onBuildFinished: () => void;
}

/** Сводка этапа, препятствия отправке и сборка очереди. */
function QueueControls({ stale, canSend, buildJob, onBuildFinished, ...build }: ControlsProps) {
  const { view, target } = build;
  const mail = mailTile(view.transport);

  return (
    // Прежний этап — приглушён и не нажимается: текст первого письма
    // донорам, поправленный под переключателем «Рекламодателям», сервер
    // бы не принял, а человек не понял бы, откуда он взялся.
    <Stack gap="md" className="staleRows" data-stale={stale || undefined} inert={stale}>
      {/* Факты этапа — строкой, а не четырьмя плитками по ~105 px под «0 / 0 / 0 /
          SendGrid» (аудит экранов 09.10.2026): «В очереди» и «Вне коридора» — в шапке
          самой очереди (`QueueHead`), где по ним действуют; почта — значком, янтарём,
          только когда письма не уходят. */}
      <Group gap="md" align="center">
        <Group gap={6} align="center">
          <Text size="sm">Почта</Text>
          <Badge variant="light" color={view.transport.real ? 'green' : 'yellow'}>
            {mail.value}
          </Badge>
          <Text size="sm" c="dimmed">
            {mail.hint}
          </Text>
        </Group>
        <Text size="sm">
          Ещё не писали <b>{formatNumber(view.funnel['ещё не писали'] ?? 0)}</b> ·{' '}
          {poolHint(view.funnel, target)}
          {addressHint(view.funnel, target)}
          {checkedHint(view.funnel)}
        </Text>
      </Group>
      {target !== 'donors' ? <AddressLine audience={audienceOf(target)} /> : null}
      <CheckLine funnel={view.funnel} />

      {view.blocked_by.length > 0 ? (
        <Alert color="yellow" title="Отправка пока не подключена">
          Не задано: {mailSettingsList(view.blocked_by)} — настраивается при подключении почты.
          Очередь собирается и видна, письма можно читать и править; отправить их получится после
          подключения.
        </Alert>
      ) : null}

      {view.transport.problem !== null ? (
        // Текст отказа транспорта пишется для журнала и называет переменные
        // окружения; на экране — словами (`settingsInWords`).
        <Alert color="yellow" title="Почта не подключилась">
          {settingsInWords(view.transport.problem)}
        </Alert>
      ) : null}

      {/* Свёрнута, пока в очереди есть письма; раскрытая руками остаётся раскрытой до
          смены адресатов — у каждых она своя. */}
      {canSend ? <BuildForm key={target} {...build} /> : null}

      {buildJob !== null ? (
        <JobLine jobId={buildJob} onFinished={onBuildFinished} describe={buildCheckLine} />
      ) : null}
    </Stack>
  );
}

interface QueueProps {
  view: LettersView;
  target: LetterTarget;
  stale: boolean;
  letters: QueuedLetter[];
  selected: QueuedLetter | null;
  previewRef: RefObject<HTMLDivElement | null>;
  canSend: boolean;
  busy: boolean;
  onChoose: (id: number) => void;
  onSend: (id: number) => void;
  onSkip: (id: number) => void;
  onSave: (id: number, subject: string, body: string) => void;
}

/** Очередь и выбранное письмо — или объяснение, почему очередь пуста. */
function Queue({
  view,
  target,
  stale,
  letters,
  selected,
  previewRef,
  canSend,
  busy,
  onChoose,
  onSend,
  onSkip,
  onSave,
}: QueueProps) {
  if (letters.length === 0) {
    return <EmptyQueue funnel={view.funnel} target={target} stale={stale} />;
  }

  return (
    <Grid
      gutter="lg"
      align="flex-start"
      className="staleRows"
      data-stale={stale || undefined}
      inert={stale}
      aria-busy={stale || undefined}
    >
      {/* На узком окне письмо — над очередью: иначе оно стояло после всех
          строк списка, и выбранное приходилось искать прокруткой. */}
      <Grid.Col span={{ base: 12, md: 5 }} order={{ base: 2, md: 1 }}>
        <Card className="glass" p="xs">
          <Stack gap={4}>
            {letters.map((letter) => (
              <LetterRow
                key={letter.id}
                letter={letter}
                corridor={view.corridor}
                active={selected?.id === letter.id}
                onChoose={() => onChoose(letter.id)}
              />
            ))}
          </Stack>
        </Card>
      </Grid.Col>
      <Grid.Col
        span={{ base: 12, md: 7 }}
        order={{ base: 1, md: 2 }}
        className="letterPreviewCol"
        ref={previewRef}
      >
        {selected === null ? (
          <Card className="glass" p="xl">
            <Stack gap="xs" align="flex-start">
              <Text fw={500}>Письмо ушло</Text>
              <Text size="sm" c="dimmed">
                Следующее не открывается само: на месте кнопки «Отправить» оказалось бы письмо
                другому адресату. Выберите его в очереди.
              </Text>
              <Button
                variant="light"
                className="press"
                onClick={() => letters[0] && onChoose(letters[0].id)}
              >
                Открыть следующее
              </Button>
            </Stack>
          </Card>
        ) : (
          <LetterPreview
            letter={selected}
            corridor={view.corridor}
            blockedBy={view.blocked_by}
            transport={view.transport}
            canSend={canSend}
            busy={busy}
            onSend={() => onSend(selected.id)}
            onSkip={() => onSkip(selected.id)}
            onSave={(subject, body) => onSave(selected.id, subject, body)}
          />
        )}
      </Grid.Col>
    </Grid>
  );
}

interface RowProps {
  letter: QueuedLetter;
  corridor: Corridor;
  active: boolean;
  onChoose: () => void;
}

/** Строка очереди. Щёлкают по ней целиком — и с клавиатуры тоже: до этого
 *  выбрать письмо без мыши было нельзя вовсе. */
function LetterRow({ letter, corridor, active, onChoose }: RowProps) {
  return (
    <Card
      className={active ? 'glassQuiet press' : 'glassSlot press liftable'}
      p="sm"
      role="button"
      tabIndex={0}
      style={{ cursor: 'pointer' }}
      onClick={onChoose}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onChoose();
        }
      }}
      aria-current={active ? 'true' : undefined}
    >
      <Group justify="space-between" wrap="nowrap" gap="sm">
        <Stack gap={2} style={{ minWidth: 0 }}>
          <Text fw={active ? 600 : 500} truncate>
            {shownHost(letter.host)}
          </Text>
          <Text size="xs" c="dimmed" truncate>
            {shownAddress(letter.email) ?? 'адрес не определён'}
          </Text>
        </Stack>
        <Badge variant="light" color={toneOf(letter)}>
          {uniquenessText(letter.uniqueness, corridor)}
        </Badge>
      </Group>
    </Card>
  );
}
