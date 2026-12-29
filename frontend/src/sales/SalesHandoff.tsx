/**
 * «Передать в CRM» — под лентой переписки продаж: сделка в Kommo и сообщение телемаркетологу в
 * Telegram.
 *
 * Слово владельца 26.10.2026: ответ лида с телефоном модель разобрала неуверенно, ответ ждал
 * человека, а передать лида было нечем — у переписки продаж нет формы решения (`ThreadPage`:
 * `reviewable = !sales && …`). Кнопка зовёт `POST /sales/threads/{N}/handoff` — тот же путь, что
 * вид «хочет говорить»: сделка в Kommo и сообщение в Telegram уходят задачей очереди, ответы
 * переписки снимаются с ожидания словами решения.
 *
 * **Рядом — «Закрыть без ответа»** (`SalesClose.tsx`, слово владельца 09.11.2026): автоответ
 * службы поддержки, принятый ответом человека, и пустой ответ передавать некому. Карточка поэтому
 * называется по ответу — «Ждёт человека · ответ …», а не по передаче.
 *
 * **Где и когда.** Карточкой под лентой, как форма решения доноров (`ReplyDecision`), одна на
 * переписку. У ответа, который ждёт человека, — «Ждёт человека · ответ …» с «Передать в CRM» и
 * «Закрыть без ответа». **У переписки, где лид ответил, а ответ уже разобран** (закрыт без ответа,
 * «пишите другому», «не сейчас»), — одна строка с «Передать в CRM» (слово владельца 30.11.2026:
 * лида, ответившего письмом, передают и после разбора). Отписавшемуся — нет:
 * звонить тому, кто просил не писать, нельзя (сервер откажет и сам, `handoff_manual`). Передача
 * уже есть — вместо кнопки показываем дату записи и два независимых результата.
 * Регистрация передачи не подтверждает создание сделки. Telegram подтверждает приём сообщения.
 * Сбой Kommo или недоставленное сообщение выделяем янтарной плашкой.
 *
 * **Лид передан, а его ответ ждёт человека** (замечание 08.12.2026). Новое письмо переданного
 * лида уходит той же передачей, но вид, который модель не разобрала уверенно, ждёт человека
 * (`reply_handoff`: без него, например, не встанет неуверенная отписка). Так же ждёт письмо, которое
 * разобрали раньше, чем завелась передача по соседнему письму: снятие ранних ответов
 * (`earlier_replies`) берёт только ответы до того, по которому передали. Карточка тогда — строка
 * передачи и под ней «Ждёт человека · ответ …» с «Закрыть без ответа». До этого у переданного лида
 * была одна строка, и ждущий ответ висел вечно: снять его было нечем, кроме письма лиду. Второго
 * «Передать в CRM» нет — передача одна на диалог (`handoff_manual`); подтверждение закрытия говорит,
 * что передача и сделка остаются.
 *
 * **Нажатие — с подтверждением у кнопки** (`ConfirmPopover`): лид уходит наружу, и писем продаж
 * ему больше нет. Пока запрос идёт — кнопка занята; итог — словами под кнопкой и уведомлением;
 * отказ — словами сервера под кнопкой и красным уведомлением, которое не гаснет само. Повтор не
 * ломает: сервер отвечает «уже передан», переписка перечитывается, на месте кнопки — строка
 * состояния. Итог и отказ — этой переписки: в соседней их нет.
 *
 * **Задача асинхронная.** Сразу после нажатия Kommo и Telegram «ждут задачи»; пока ждут, экран
 * перечитывает переписку раз в несколько секунд, но не дольше двух минут от передачи: дальше её
 * возьмёт проход по расписанию, и итог покажет следующее открытие переписки.
 *
 * Без права отправки писем кнопка закрыта, под ней — почему (`WriteRight`): право то же, что у
 * ответа в переписке.
 */

import { Alert, Button, Card, Group, Stack, Text } from '@mantine/core';
import { useMutation, useQuery } from '@tanstack/react-query';
import { useEffect } from 'react';
import type { ReactNode } from 'react';

import { ApiError, refusalOf } from '../api/client';
import { fetchThread } from '../api/outreach';
import type { ThreadView } from '../api/thread';
import type { IncomingCard } from '../api/types';
import { ConfirmPopover } from '../components/ConfirmPopover';
import { formatDateTime } from '../format';
import { shownAddress } from '../hostName';
import { notify, refuse, settle } from '../notices';
import { activeReply } from '../threads/threadTimeline';
import { handOver } from './handoffApi';
import type { HandedOver, SalesHandoff as Handoff, ThreadHandoff } from './handoffApi';
import { CloseButton, closedOn, useCloseWithoutAnswer, useRereadThread } from './SalesClose';
import { useMayWrite, WriteRight } from './WriteRight';

/** Пока Kommo или Telegram ждут задачи, переписка перечитывается так часто… */
export const SETTLE_EVERY_MS = 4000;
/** …и не дольше этого от передачи: дальше передачу берёт проход по расписанию. */
export const SETTLE_FOR_MS = 2 * 60 * 1000;

/** Отказ, ожидание повтора и неизвестный исход записи требуют внимания. */
const TROUBLE_KOMMO: ReadonlySet<string> = new Set(['retry', 'unconfirmed', 'failed']);

const ASK =
  'Передать лида в CRM? Сервис запишет передачу и попробует создать сделку в Kommo ' +
  'и отправить сообщение телемаркетологу в Telegram. Писем продаж лиду больше не будет, ' +
  'ответы переписки перестанут ждать человека.';

/** Подтверждение закрытия у переданного лида: сделка и передача остаются, а не «их не будет». */
const HANDED_ASK =
  'Закрыть без ответа? Ответ перестанет ждать человека. Передача уже записана. ' +
  'Если сделка создана, передача и сделка в Kommo остаются как есть. Писем продаж лиду и так нет.';

/** Передача ещё в пути: задача Kommo и Telegram не отработала, и прошло меньше двух минут. */
export function settling(handoff: Handoff | null): boolean {
  if (handoff === null) return false;
  const waits = handoff.kommo === 'pending' || handoff.telegram === 'pending';
  return waits && Date.now() - Date.parse(handoff.at) < SETTLE_FOR_MS;
}

/** Пока передача в пути — перечитывать переписку: итог задачи знает строка передачи. */
function useSettling(threadId: number, handoff: Handoff | null): void {
  useQuery({
    queryKey: ['thread', String(threadId)],
    queryFn: () => fetchThread(threadId),
    enabled: settling(handoff),
    refetchInterval: SETTLE_EVERY_MS,
  });
}

/** Ключ отказа в уведомлениях — свой у каждой переписки (`notices.ts`). */
const actionOf = (threadId: number) => `thread-handoff-${threadId}`;
const unknownOf = (threadId: number) => `${actionOf(threadId)}-unknown`;
const UNKNOWN = 'Исход запроса передачи неизвестен. Проверьте переписку перед повтором.';

/** Потеря ответа и ошибка сервера возможны уже после регистрации передачи. */
function explicitRefusal(failure: Error): boolean {
  return failure instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(failure.status);
}

/** У повтора сохраняем подробности обоих каналов на момент ответа сервера. */
function refusalMessage(failure: Error): string {
  return refusalOf(failure).replace(
    /^лид уже передан телемаркетологу: /i,
    'Передача уже записана. На момент повтора — ',
  );
}

/** Уведомление сообщает факт записи. Ожидание в карточке зависит от свежих состояний. */
function recordedMessage(done: HandedOver, current: Handoff | null): string {
  const words = ['Передача записана.'];
  if (done.queued) {
    words.push('Задача поставлена в очередь продаж.');
  } else if (current === null) {
    words.push('При регистрации задача не попала в очередь.');
  } else if (current.kommo === 'pending' && current.telegram === 'pending') {
    words.push('Задача не попала в очередь. Передача ждёт обработки по расписанию.');
  }
  const count = done.released.length;
  if (count === 1) words.push('Ответ больше не ждёт человека.');
  if (count > 1) words.push(`С ожидания человека снято ответов — ${count}.`);
  return words.join(' ');
}

/** Передать — с перечитыванием переписки, списка и чисел меню: ответ перестал ждать человека.
 *  Всё — по номеру переписки из нажатия: ответ может прийти, когда открыта уже соседняя. */
function useHandOver() {
  const reread = useRereadThread();
  return useMutation({
    mutationFn: (threadId: number) => handOver(threadId),
    retry: false,
    onSuccess: async (done, threadId) => {
      settle(actionOf(threadId));
      settle(unknownOf(threadId));
      notify({ message: recordedMessage(done, null), color: done.queued ? 'green' : 'yellow' });
      await reread(threadId);
    },
    onError: async (failure, threadId) => {
      if (explicitRefusal(failure)) {
        settle(unknownOf(threadId));
        refuse(actionOf(threadId), {
          title: 'Запрос передачи отклонён',
          message: refusalMessage(failure),
        });
      } else {
        settle(actionOf(threadId));
        refuse(unknownOf(threadId), { title: UNKNOWN, message: refusalOf(failure) });
      }
      // Проверяем наличие записи перечитыванием диалога без повторного POST.
      await reread(threadId);
    },
  });
}

/** Сервер также возвращает done при ручном закрытии без сделки. */
function kommoResult(handoff: Handoff): string {
  const words = handoff.kommo_words;
  if (handoff.kommo === 'unconfirmed') return `исход неизвестен — ${words}`;
  if (handoff.kommo === 'done' && /^сделка №\d+$/.test(words)) {
    return `${words} подтверждена`;
  }
  return words;
}

function HandoffLine({ handoff }: { handoff: Handoff }) {
  const telegram =
    handoff.telegram === 'sent' ? 'личное сообщение принято сервисом' : handoff.telegram_words;
  const trouble = TROUBLE_KOMMO.has(handoff.kommo) || handoff.telegram === 'undelivered';
  const status = (
    <Stack gap={2}>
      <Text size="sm" fw={600}>
        Передача записана {formatDateTime(handoff.at)}
      </Text>
      <Text size="sm">Kommo — {kommoResult(handoff)}</Text>
      <Text size="sm">Telegram — {telegram}</Text>
    </Stack>
  );
  return trouble ? (
    <Alert color="yellow" py={6} px="sm">
      {status}
    </Alert>
  ) : (
    status
  );
}

interface AskProps {
  reply: IncomingCard;
  unsubscribed: boolean;
  /** Идёт передача / идёт закрытие: пока одно в пути, второе не нажать. */
  busy: boolean;
  closing: boolean;
  onConfirm: () => void;
  onClose: () => void;
}

/** Чей ответ ждёт человека и когда он пришёл. */
function WaitingTitle({ reply }: { reply: IncomingCard }) {
  return (
    <Text size="sm" fw={600}>
      Ждёт человека · ответ {shownAddress(reply.from_email) ?? 'собеседника'},{' '}
      {formatDateTime(reply.received_at)}
    </Text>
  );
}

function HandoffAsk({ reply, unsubscribed, busy, closing, onConfirm, onClose }: AskProps) {
  const mayWrite = useMayWrite();
  if (unsubscribed) {
    return (
      <>
        <WaitingTitle reply={reply} />
        <Text size="sm">Лид отписался. Передать его в CRM нельзя.</Text>
        <CloseButton busy={closing} disabled={!mayWrite || busy} onConfirm={onClose} />
        {mayWrite ? null : <WriteRight what="Закрывает переписку без ответа" />}
      </>
    );
  }
  return (
    <>
      <WaitingTitle reply={reply} />
      <Group>
        <ConfirmPopover message={ASK} confirm="Передать" onConfirm={onConfirm}>
          {(ask) => (
            <Button
              color="lagoon"
              className="press"
              loading={busy}
              disabled={!mayWrite || closing}
              onClick={ask}
            >
              Передать в CRM
            </Button>
          )}
        </ConfirmPopover>
        <CloseButton busy={closing} disabled={!mayWrite || busy} onConfirm={onClose} />
      </Group>
      {mayWrite ? null : (
        <WriteRight what="Передаёт лида в CRM или закрывает переписку без ответа" />
      )}
    </>
  );
}

interface HandedProps {
  handoff: Handoff;
  reply: IncomingCard;
  closing: boolean;
  onClose: () => void;
}

/** Лид передан, а его ответ ждёт человека: строка передачи и «Закрыть без ответа», без второй
 *  передачи — сервер её не заводит. */
function HandedAsk({ handoff, reply, closing, onClose }: HandedProps) {
  const mayWrite = useMayWrite();
  return (
    <>
      <HandoffLine handoff={handoff} />
      <WaitingTitle reply={reply} />
      <CloseButton busy={closing} disabled={!mayWrite} onConfirm={onClose} message={HANDED_ASK} />
      {mayWrite ? null : <WriteRight what="Закрывает переписку без ответа" />}
    </>
  );
}

/** Лид ответил, ответ уже разобран, передачи нет — одна кнопка, без «Закрыть»: закрывать нечего. */
function HandoffOffer({ busy, onConfirm }: { busy: boolean; onConfirm: () => void }) {
  const mayWrite = useMayWrite();
  return (
    <>
      <Group>
        <ConfirmPopover message={ASK} confirm="Передать" onConfirm={onConfirm}>
          {(ask) => (
            <Button
              color="lagoon"
              variant="light"
              className="press"
              loading={busy}
              disabled={!mayWrite}
              onClick={ask}
            >
              Передать в CRM
            </Button>
          )}
        </ConfirmPopover>
      </Group>
      {mayWrite ? null : <WriteRight what="Передаёт лида в CRM" />}
    </>
  );
}

/** Лид ответил письмом и не просил больше не писать — его можно передать и после разбора ответа. */
export function offerable(thread: ThreadView): boolean {
  if (thread.card.state === 'unsubscribed') return false;
  return thread.incoming.some((reply) => reply.kind === 'human');
}

/** Итог нажатия словами — под кнопкой, словами сервера: отказ — розой, удача — приглушённо: мятные
 *  чернила на светлом стекле не держат нормы контраста (замер стенда — 4,18 : 1 на 1440), а «готово»
 *  мятой уже говорит уведомление. */
function Outcome({ said, refusal }: { said: string | null; refusal: Error | null }) {
  if (refusal !== null) {
    return (
      <Text size="sm" c="red">
        {refusalMessage(refusal)}
      </Text>
    );
  }
  return said === null ? null : (
    <Text size="sm" c="dimmed">
      {said}
    </Text>
  );
}

export type HandMutation = ReturnType<typeof useHandOver>;

/** Нажатие — только этой переписки: экран переписки не пересоздаётся при выборе соседней, и итог
 *  или отказ соседней здесь не показываются. */
export function pressedOn(hand: HandMutation, threadId: number, current?: Handoff | null) {
  if (hand.variables !== threadId) {
    return { busy: false, said: null, refusal: null, handoff: null };
  }
  return {
    busy: hand.isPending,
    said: hand.data ? recordedMessage(hand.data, current ?? hand.data.handoff) : null,
    refusal: hand.error,
    handoff: hand.data?.handoff ?? null,
  };
}

/** Что карточка показывает: передачу; передачу и ответ, который всё равно ждёт человека; ответ,
 *  который ждёт человека; кнопку после разбора — или ничего. */
type Shown =
  | { kind: 'line'; handoff: Handoff }
  | { kind: 'handed'; handoff: Handoff; reply: IncomingCard }
  | { kind: 'ask'; reply: IncomingCard; unsubscribed: boolean }
  | { kind: 'offer' };

function shownOf(thread: ThreadView, handoff: Handoff | null): Shown | null {
  const waiting = activeReply(thread.incoming, null);
  if (handoff !== null) {
    return waiting === null
      ? { kind: 'line', handoff }
      : { kind: 'handed', handoff, reply: waiting };
  }
  if (waiting !== null) {
    // Отписка действует на весь диалог, даже если другой ответ ещё ждёт человека.
    return { kind: 'ask', reply: waiting, unsubscribed: thread.card.state === 'unsubscribed' };
  }
  return offerable(thread) ? { kind: 'offer' } : null;
}

/** В карточке ответ, который ждёт человека, — у переданного лида тоже. */
function waitsIn(shown: Shown): boolean {
  return shown.kind === 'ask' || shown.kind === 'handed';
}

/** Нажатия карточки: занятость и действия этой переписки. */
interface Act {
  busy: boolean;
  closing: boolean;
  hand: () => void;
  close: (replyId: number) => void;
}

function bodyOf(shown: Shown, act: Act): ReactNode {
  switch (shown.kind) {
    case 'line':
      return <HandoffLine handoff={shown.handoff} />;
    case 'handed':
      return (
        <HandedAsk
          handoff={shown.handoff}
          reply={shown.reply}
          closing={act.closing}
          onClose={() => act.close(shown.reply.id)}
        />
      );
    case 'ask':
      return (
        <HandoffAsk
          reply={shown.reply}
          unsubscribed={shown.unsubscribed}
          busy={act.busy}
          closing={act.closing}
          onConfirm={act.hand}
          onClose={() => act.close(shown.reply.id)}
        />
      );
    case 'offer':
      return <HandoffOffer busy={act.busy} onConfirm={act.hand} />;
  }
}

type Said = { said: string | null; refusal: Error | null };

/** Итог под кнопками: нажатие передачи; итог закрытия — только пока в карточке ждущий ответ:
 *  после разбора его уже сказали уведомление и строка под ответом. */
function outcomeOf(pressed: Said, closed: Said, shown: Shown): Said {
  const own = waitsIn(shown) ? closed : { said: null, refusal: null };
  if (pressed.refusal !== null && !explicitRefusal(pressed.refusal)) {
    if (shown.kind === 'line' || shown.kind === 'handed') return own;
    return { said: `${UNKNOWN} ${refusalOf(pressed.refusal)}`, refusal: own.refusal };
  }
  return { said: pressed.said ?? own.said, refusal: pressed.refusal ?? own.refusal };
}

export function SalesHandoff({ thread }: { thread: ThreadView }) {
  const threadId = thread.card.id;
  const hand = useHandOver();
  const close = useCloseWithoutAnswer();
  const current = (thread as ThreadView & ThreadHandoff).handoff;
  const pressed = pressedOn(hand, threadId, current);
  const closed = closedOn(close, threadId);
  const handoff = current ?? pressed.handoff;
  // Запись в переписке подтверждает регистрацию даже при потере ответа POST.
  // Снимаем только предупреждение о неизвестном исходе этой переписки.
  useEffect(() => {
    if (current) settle(unknownOf(threadId));
  }, [current, threadId, pressed.refusal]);
  useSettling(threadId, handoff);
  const shown = shownOf(thread, handoff);
  if (shown === null) return null;
  const act: Act = {
    busy: pressed.busy,
    closing: closed.busy,
    hand: () => hand.mutate(threadId),
    close: (replyId) => close.mutate({ threadId, replyId }),
  };
  return (
    <Card
      component="section"
      className="glass"
      px="md"
      py="sm"
      aria-label={waitsIn(shown) ? 'Ответ ждёт человека' : 'Передача в CRM'}
    >
      <Stack gap={8} align="flex-start">
        {bodyOf(shown, act)}
        <Outcome {...outcomeOf(pressed, closed, shown)} />
      </Stack>
    </Card>
  );
}
