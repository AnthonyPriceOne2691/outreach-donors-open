/**
 * Режим автоотправки и результат последнего прохода под кнопкой пачки.
 * Включённый режим сохраняется и при неизвестном исходе письма.
 * Когда проход стоит, показываем причину и действия человека раньше прогноза.
 *
 * Идёт — «Очередь уходит сама с … · включил … · ушло N», под ней — чем кончился последний
 * проход, словами сервера (ящики на паузе до …, писать некому — продолжит завтра, почта
 * отказала …), и кнопка «Остановить»: письма остаются в очереди и дальше уходят только кнопкой.
 * Время в словах прохода — по часам смотрящего, как момент прохода перед ними (`passLine`).
 * Рубильник сервиса выключен — так и сказано: проходы стоят, хотя запуск не остановлен.
 * Остановлена — одной строкой: когда, кем или почему («очередь кончилась»). Не включалась ни
 * разу — строки нет.
 *
 * Отказ остановки — строкой здесь же, как у пачки: уведомление внизу экрана не видели.
 *
 * **Две очереди на одном экране — каждая со своей подписью** (`label`): на панели рекламодателей
 * строки ссылок и бизнесов ниши стоят рядом, и две «Сама больше не уходит с …» без подписи
 * читались дублем (разведка 10.11.2026). На экране писем очередь одна — та, что выбрана, и
 * подписи нет.
 *
 * **Срок — из прогноза рассылки** (`GET /letters/forecast`): пока очередь уходит сама, прогноз
 * считает её паузой ящиков, их мощностью с разгоном и окном получателей — «остаток уйдёт ≈ за
 * 3 дня, к 01.11». Прогноз — этапа целиком: у рекламодателей — обеих вкладок. Срока нет — слова
 * прогноза, почему.
 */

import { Button, Group, Stack, Text } from '@mantine/core';
import { useMutation, useQuery } from '@tanstack/react-query';

import type { QueueAutosend, QueueEta } from '../api/autosend';
import { refusalOf } from '../api/client';
import { queueEta, stopAutosend } from '../api/letters';
import type { LetterAudience } from '../api/letters';
import type { Stage } from '../api/stages';
import type { UnknownLettersView } from '../api/unknownOutcome';
import { formatDateTime, formatNumber, plural } from '../format';
import { viewerClockWords } from './viewerClock';

interface Props {
  stage: Stage;
  audience?: LetterAudience;
  /** Чья очередь — подписью в начале строки, когда их на экране две; нет — строка без подписи. */
  label?: string;
  autosend: QueueAutosend;
  /** Право «отправлять письма»: без него кнопки «Остановить» нет, строка — есть. */
  canStop: boolean;
  onChanged: () => void;
}

/** Строка с подписью очереди: «Бизнесам ниши: сама больше не уходит с …». */
function labeled(line: string, label: string | undefined): string {
  return label === undefined ? line : `${label}: ${line.charAt(0).toLowerCase()}${line.slice(1)}`;
}

/** Сервер оставляет запуск включённым, пока ждёт решения по письму.
 *  Отдельного признака неизвестного исхода в QueueAutosendView нет.
 *  Выключенный рубильник имеет тот же приоритет, что в passLine. */
export function unknownOutcomeHeld(autosend: QueueAutosend): boolean {
  return (
    autosend.running &&
    !autosend.off &&
    /исход письма №\d+ неизвестен|«Исход неизвестен»/i.test(autosend.state ?? '')
  );
}

/** Состояние режима, время включения, инициатор и число ушедших писем. */
export function runningLine(autosend: QueueAutosend, label?: string): string {
  const who = autosend.started_by ? ` · включил ${autosend.started_by}` : '';
  const sent = formatNumber(autosend.sent);
  const mode = unknownOutcomeHeld(autosend) ? 'Автоотправка включена' : 'Очередь уходит сама';
  return labeled(`${mode} с ${formatDateTime(autosend.since)}${who} · ушло ${sent}`, label);
}

/** «Сама больше не уходит с 29.10, 18:00: остановлено кнопкой … (кем)». */
export function stoppedLine(autosend: QueueAutosend, label?: string): string {
  const who = autosend.stopped_by ? ` (${autosend.stopped_by})` : '';
  const why = autosend.stop_reason ? `: ${autosend.stop_reason}` : '';
  return labeled(
    `Сама больше не уходит с ${formatDateTime(autosend.stopped_at)}${why}${who}`,
    label,
  );
}

/** «Остаток уйдёт ≈ за 3 дня, к 01.11» — или слова прогноза, почему срока нет. */
export function etaLine(eta: QueueEta, held = false): string {
  if (eta.day === null || eta.sending_days === null) return eta.words;
  const days = eta.sending_days;
  // День прогноза — дата без времени («2026-11-01»): число и месяц — из неё самой, без пояса.
  const [, month, day] = eta.day.split('-');
  const span = `${formatNumber(days)} ${plural(days, 'день', 'дня', 'дней')}`;
  if (held) return `Прогноз для остатка очереди — ≈ ${span}, к ${day}.${month}`;
  return `Остаток уйдёт ≈ за ${span}, к ${day}.${month}`;
}

/** Чем кончился последний проход: «29.10.2026, 10:10: ушло N. ящики на паузе между письмами —
 *  ближайший освободится в 10:20». Момент прохода и время в словах сервера — в одних часах,
 *  смотрящего: сервер называет время по UTC, и строка читалась в двух поясах — «14:17: …
 *  освободится в 11:18 UTC», будто ящик освободился раньше прохода (12.11.2026, `viewerClock.ts`).
 *  Рубильник выключен — слова о нём: они не о проходе, и момента прохода перед ними нет. Сказать
 *  нечего — `null`. */
export function passLine(autosend: QueueAutosend): string | null {
  const words = autosend.off ?? autosend.state;
  if (!words) return null;
  if (autosend.off || !autosend.passed_at) return words;
  return `${formatDateTime(autosend.passed_at)}: ${viewerClockWords(words, autosend.passed_at)}`;
}

/** Обновляем прогноз очереди раз в минуту, как у продаж. */
function EtaLine({ stage, held }: { stage: Stage; held: boolean }) {
  const eta = useQuery({
    queryKey: ['letters', 'queue-eta', stage],
    queryFn: () => queueEta(stage),
    refetchInterval: 60_000,
  });
  if (!eta.data) return null;
  return (
    <Text size="sm" c="dimmed">
      {etaLine(eta.data, held)}
    </Text>
  );
}

/** Блок UnknownOutcome сам загружает список и обновляет его раз в минуту.
 *  Наблюдаем за тем же кэшем без дополнительного запроса. Решение доступно,
 *  только когда в списке этой вкладки появилось именно задержавшее проход письмо. */
function OutcomeHint({
  stage,
  audience,
  state,
  canSend,
}: {
  stage: Stage;
  audience: LetterAudience;
  state: string | null;
  canSend: boolean;
}) {
  const id = state?.match(/письм(?:а|е) №(\d+)/i)?.[1];
  const unknown = useQuery<UnknownLettersView>({
    queryKey: ['letters', 'unknown', stage, audience],
    enabled: false,
  });
  const listed =
    id !== undefined &&
    !unknown.isError &&
    unknown.data?.letters.some((letter) => String(letter.id) === id);

  if (!canSend) {
    return (
      <Text size="sm" fw={500}>
        Дождитесь сообщения платформы. Если исход останется неизвестным, решение по журналу
        платформы примет сотрудник с правом на отправку. Пока исход не установлен, не отправляйте
        письмо повторно.
      </Text>
    );
  }
  if (!listed) {
    return (
      <Text size="sm" fw={500}>
        Дождитесь сообщения платформы или появления этого письма в блоке «Исход неизвестен».
        Пока исход не установлен, не отправляйте письмо повторно.
      </Text>
    );
  }
  return (
    <Text size="sm" fw={500}>
      Проверьте журнал платформы по адресу и времени. В блоке «Исход неизвестен» выберите
      «Ушло», если письмо найдено, или «Вернуть в очередь», только если его нет в журнале.
      Пока исход не установлен, не отправляйте письмо повторно.
    </Text>
  );
}

export function QueueAutosendLine({
  stage,
  audience = 'links',
  label,
  autosend,
  canStop,
  onChanged,
}: Props) {
  const stop = useMutation({
    mutationFn: () => stopAutosend(stage, audience),
    onSuccess: onChanged,
  });
  if (!autosend.running) {
    if (!autosend.stopped_at) return null;
    // Когда очередь кончилась, причина остановки одновременно служит итогом прохода.
    const endedOnPass = autosend.state !== null && autosend.state === autosend.stop_reason;
    return (
      <Text size="sm" c={endedOnPass ? undefined : 'dimmed'}>
        {stoppedLine(autosend, label)}
      </Text>
    );
  }
  const passed = passLine(autosend);
  const held = unknownOutcomeHeld(autosend);
  return (
    <Stack gap={4}>
      <Group gap="sm" justify="space-between">
        <Text size="sm" style={{ flex: '1 1 16rem', minWidth: 0 }}>
          {runningLine(autosend, label)}
        </Text>
        {canStop ? (
          <Button
            size="xs"
            variant="default"
            loading={stop.isPending}
            onClick={() => stop.mutate()}
          >
            Остановить
          </Button>
        ) : null}
      </Group>
      {passed === null ? null : <Text size="sm">{passed}</Text>}
      {held ? (
        <OutcomeHint
          stage={stage}
          audience={audience}
          state={autosend.state}
          canSend={canStop}
        />
      ) : null}
      <EtaLine stage={stage} held={held} />
      {stop.isError ? (
        <Text size="sm" c="red">
          Не остановили: {refusalOf(stop.error)}
        </Text>
      ) : null}
    </Stack>
  );
}
