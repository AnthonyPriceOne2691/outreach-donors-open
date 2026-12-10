/**
 * Переписка лентой, как в мессенджере: наши письма справа, письма собеседника слева.
 *
 * **Лента живёт в своём блоке с прокруткой и открывается на последнем письме.**
 * До 09.10.2026 каждое письмо было полной карточкой во всю ширину, и переписка
 * растягивалась в простыню: до разбора ответа приходилось листать (замечание
 * Anthony по первому настоящему ответу донора, 08.10.2026).
 *
 * **В пузыре ответа — то, что написал человек.** Цитата нашего же письма и подпись
 * с трекинговыми ссылками — по раскрытию: «Показать цитату и подпись». Что отрезано,
 * решает сервер тем же правилом, что разбор цены (`fresh_body`).
 *
 * **Рядом с ответом — то, что из него разобрали**, значками: цена, оплата, все
 * названные цены. Форма разбора у каждого ответа и растягивала ленту — теперь она
 * одна, под лентой (`ReplyDecision`), а пузырь открывает её кнопкой.
 *
 * Отметки доставки — одна галочка и две: принято платформой и доставлено на сервер
 * получателя. Прочитано не показываем: отслеживание открытий требует
 * картинки-маячка, а она сама по себе повод уйти в спам.
 *
 * **Поле ответа выросло — лента держит нижний край** (`feedBottom.ts`, проверка QA
 * 10.10.2026): значки приложенных файлов закрывали низ последнего ответа.
 *
 * **Что почта сказала о доставке — строкой под письмом** (29.10.2026, `deliveryLine.ts`):
 * «Доставка откладывается: сервер получателя не отвечает · 14 попыток с 10:26», отказ —
 * словами причины. До этого письмо без исхода стояло одной галочкой «принято платформой».
 *
 * **Почему ответ — автоответ — рядом со значком** (27.11.2026, `kind_reason`): правило разбора,
 * у подписи автомата — и заголовок. Заголовков письма в базе нет, и спорный автоответ иначе
 * проверить было нечем.
 *
 * **Письмо лиду без человека — строкой под ответом, по которому лид припаркован** (02.12.2026,
 * `LeadLetterLine`): уточнили предложение или лид на таймере, до какого дня, ушло ли письмо, а
 * снято или истекло — почему. Слова — сервера.
 */

import { Badge, Button, Card, Group, ScrollArea, Stack, Text } from '@mantine/core';
import { Fragment, type ReactNode, useEffect, useMemo, useRef, useState } from 'react';

import { AgentDraftBanner } from '../agent/AgentDraftBanner';
import { REPLY_KINDS, SELLER_ANSWERS, THREAD_STATES } from '../api/labels';
import type { LetterDelivery } from '../api/delivery';
import type { LetterWithFiles } from '../api/files';
import { CLARIFY_STEP, EMPTY_ASK_STEP, REMINDER_STEP } from '../api/leadLetterTypes';
import type { LeadLetterCard } from '../api/leadLetterTypes';
import { PRICE_RECHECK_STEP } from '../api/priceRecheck';
import { REDIRECT_STEP } from '../api/redirectTypes';
import type { RedirectCard } from '../api/redirectTypes';
import type { Corridor, IncomingCard, LetterCard } from '../api/types';
import { capitalized, formatDateTime, formatMoney } from '../format';
import { shownAddress } from '../hostName';
import { corridorText, readable, uniquenessText } from '../letters/letterText';
import { DeliveryMark, DeliveryNote } from './DeliveryMarks';
import { useBottomKept } from './feedBottom';
import { LeadLetterLine } from './LeadLetterLine';
import { leadDecided, leadPick, leadState } from './LeadRefuse';
import { LetterFiles } from './LetterFiles';
import { ReplyFiles } from './ReplyFiles';
import { ReplyOffers } from './ReplyOffers';
import { feedOf, freshOf, waitsForPerson } from './threadTimeline';

const when = formatDateTime;

/** Строка под пустым ответом лида — как у сервера (`replies/empty_reply.LINE`). */
export const EMPTY_REPLY = 'Письмо пришло без текста и вложений';

/** Наше письмо в ленте: с файлами и с тем, что почта сказала о доставке. */
type FeedLetter = LetterWithFiles & LetterDelivery;

/** Чьё и какое письмо: первое, добивка, перезапрос цены, наш ответ на ответ собеседника, письмо
 *  на адрес, который назвал ответ, или письмо лиду без человека. У письма переадресации и писем
 *  лиду тоже есть ответ, на который они идут, — поэтому шаг проверяется раньше. */
export function letterTitle(letter: LetterCard): string {
  if (letter.step === REDIRECT_STEP) return 'письмо на адрес из ответа';
  if (letter.step === CLARIFY_STEP) return 'уточнение предложения';
  if (letter.step === REMINDER_STEP) return 'напоминание по таймеру';
  if (letter.step === EMPTY_ASK_STEP) return 'переспрос пустого ответа';
  if (letter.answers_reply_id !== null) return 'наш ответ';
  if (letter.step === PRICE_RECHECK_STEP) return 'перезапрос цены';
  return letter.step === 0 ? 'первое письмо' : `добивка ${letter.step}`;
}

interface OurProps {
  letter: FeedLetter;
  corridor: Corridor;
  /** Кому ушло письмо переадресации — адрес из ответа. */
  to: string | null;
}

function OurBubble({ letter, corridor, to }: OurProps) {
  return (
    <div className="bubbleRow bubbleRowOurs">
      <article className="bubble bubbleOurs" aria-label={`Наше письмо: ${letterTitle(letter)}`}>
        <Text size="xs" fw={600} className="bubbleWho">
          {letterTitle(letter)}
        </Text>
        {to !== null ? (
          <Text size="xs" style={{ overflowWrap: 'anywhere' }}>
            → {shownAddress(to)}
          </Text>
        ) : null}
        {/* Тема — у первого письма и у письма на новый адрес: у добивок и ответов она та же, с «Re:». */}
        {(letter.step === 0 || letter.step === REDIRECT_STEP) && letter.subject !== null ? (
          <Text size="sm" fw={600} mt={2}>
            {readable(letter.subject).text}
          </Text>
        ) : null}
        {/* Громкая метка незаданной подписи — тихой пометкой, как на экране писем. */}
        <Text size="sm" className="bubbleText">
          {readable(letter.body).text}
        </Text>
        {/* Доля, а не проценты: сервер отдаёт 0–1, как у письма в очереди. Коридор —
            с сервера, слово — то же, что на экране писем. */}
        {letter.uniqueness !== null ? (
          <Text size="xs" c="dimmed" mt={4}>
            Отличие от шаблона {uniquenessText(letter.uniqueness, corridor)} — коридор{' '}
            {corridorText(corridor)}
          </Text>
        ) : null}
        <LetterFiles messageId={letter.id} files={letter.attachments} />
        <DeliveryNote letter={letter} />
        <Group gap={6} justify="flex-end" wrap="nowrap" className="bubbleMeta">
          <Text size="xs" c="dimmed">
            {when(letter.sent_at)}
          </Text>
          <DeliveryMark status={letter.status} />
        </Group>
      </article>
    </div>
  );
}

/** Значки цены и оплаты из разбора. */
function priceBadges(reply: IncomingCard): ReactNode[] {
  const badges: ReactNode[] = [];
  if (reply.price_white !== null) {
    badges.push(
      <Badge key="white" variant="light" color="green">
        белая {formatMoney(reply.price_white, reply.currency)}
      </Badge>,
    );
  }
  if (reply.price_grey !== null) {
    badges.push(
      <Badge key="grey" variant="light" color="yellow">
        серая {formatMoney(reply.price_grey, reply.currency)}
      </Badge>,
    );
  }
  for (const method of reply.payment_methods ?? []) {
    badges.push(
      <Badge key={`pay-${method}`} variant="light" color="gray">
        {method}
      </Badge>,
    );
  }
  return badges;
}

/** Что разбор нашёл в ответе — рядом с текстом, а не вместо: видно, откуда взялось число. */
function Parsed({
  reply,
  active,
  sales,
}: {
  reply: IncomingCard;
  active: boolean;
  sales: boolean;
}) {
  const badges = priceBadges(reply);
  // Кто подтвердил — у разбора под лентой, когда он открыт; здесь — когда закрыт. У ответа
  // продаж цены нет: кто решил, говорит причина словами («передан телемаркетологу вручную: …»).
  if (reply.reviewed_by !== null && !reply.lead && !sales && !active) {
    badges.push(
      <Badge key="confirmed" variant="light" color="green">
        подтвердил {reply.reviewed_by}
      </Badge>,
    );
  }
  return (
    <>
      {badges.length > 0 ? (
        <Group gap={6} mt={8} wrap="wrap">
          {badges}
        </Group>
      ) : null}
      <ReplyOffers offers={reply.offers} />
    </>
  );
}

/** Кнопка в пузыре, открывающая разбор под лентой. Разбирать нечего — кнопки нет: у лида в
 *  отказе человека — в CRM его не передают, а кто и когда решил, пузырь и так говорит (`leadPick`). */
function pickLabel(reply: IncomingCard, reviewable: boolean): string | null {
  if (reply.lead) return leadPick(reply);
  if (!reviewable) return null;
  return waitsForPerson(reply) ? 'Разобрать' : 'Поправить цену';
}

/** Значок лида: ждёт человека — или решён, теми же словами, что состояние переписки в списке. */
function leadMark(reply: IncomingCard): { title: string; color: string } {
  if (reply.reviewed_at === null) return { title: 'лид', color: 'yellow' };
  return THREAD_STATES[leadState(reply)];
}

/** Шапка пузыря ответа: кто ответил и что с ответом — значками. */
function ReplyHead({ reply }: { reply: IncomingCard }) {
  const kind = REPLY_KINDS[reply.kind];
  const mark = leadMark(reply);
  return (
    <Group gap={6} mb={4} wrap="wrap">
      <Text size="xs" fw={600} className="bubbleWho">
        {shownAddress(reply.from_email) ?? 'собеседник'}
      </Text>
      {reply.kind !== 'human' && (
        <Badge variant="light" color={kind.color} size="sm">
          {kind.title}
        </Badge>
      )}
      {reply.kind_reason && (
        <Text size="xs" c="dimmed">
          признак: {reply.kind_reason}
        </Text>
      )}
      {waitsForPerson(reply) && !reply.lead && (
        <Badge variant="light" color="yellow" size="sm">
          ждёт разбора
        </Badge>
      )}
      {reply.lead && (
        <Badge variant="light" color={mark.color} size="sm">
          {mark.title}
        </Badge>
      )}
    </Group>
  );
}

/** Текст ответа: написанное человеком, письмо целиком — по раскрытию. */
function ReplyText({ reply }: { reply: IncomingCard }) {
  const [whole, setWhole] = useState(false);
  const shown = freshOf(reply);
  return (
    <>
      <Text size="sm" className="bubbleText">
        {whole ? reply.raw_body : shown.text}
      </Text>
      {shown.cut && (
        <Button
          variant="subtle"
          size="compact-xs"
          mt={4}
          aria-expanded={whole}
          onClick={() => setWhole(!whole)}
        >
          {whole ? 'Скрыть цитату и подпись' : 'Показать цитату и подпись'}
        </Button>
      )}
    </>
  );
}

/**
 * Почему перекрытый ответ не разбирают — строкой в его пузыре; не перекрыт — пусто.
 * Без строки ответ со значком «белая 250 $» стоял бы без «ждёт разбора» и без кнопки,
 * и непонятно почему (проверка прода 10.10.2026: цену уточнили следующим письмом).
 * Перекрыл ответ без цены — «не продаёт» или «бесплатно» — строка называет его словами
 * отбора: последнее слово донора побеждает (11.10.2026), и цены у переписки нет вовсе.
 */
function supersededNote(reply: IncomingCard, incoming: IncomingCard[]): string | null {
  const by = reply.superseded_by ?? null;
  if (by === null) return null;
  const later = incoming.find((other) => other.id === by);
  const at = later === undefined ? '' : ` от ${when(later.received_at)}`;
  const said = later === undefined ? null : answerWithoutPrice(later);
  if (said !== null) {
    return `Последнее слово донора — «${said}» в ответе${at}: этот разбирать не нужно.`;
  }
  return `Цену переписки задаёт более поздний ответ${at} — этот разбирать не нужно.`;
}

/** «Не продаёт» или «берёт бесплатно» у ответа без цены; иначе пусто. */
function answerWithoutPrice(reply: IncomingCard): string | null {
  if (reply.price_white !== null || reply.price_grey !== null) return null;
  return reply.placement === 'declines' || reply.placement === 'free'
    ? SELLER_ANSWERS[reply.placement].title
    : null;
}

/** Пометки под текстом: ответ лида пришёл пустым, почему ответ продаж ждёт человека, кто ведёт
 *  взятый лид и почему перекрытый ответ не разбирают. */
function ReplyNotes({
  reply,
  active,
  sales,
  superseded,
}: {
  reply: IncomingCard;
  active: boolean;
  sales: boolean;
  superseded: string | null;
}) {
  return (
    <>
      {/* Пустой ответ (10.12.2026): без текста и вложений, в пузыре — одна цитата. */}
      {reply.empty ? (
        <Text size="sm" c="dimmed" mt="xs">
          {EMPTY_REPLY}
        </Text>
      ) : null}
      {/* «Ждёт человека» — только у ждущего: у разобранного ответа продаж причина — итог
          («не сейчас: диалог закрыт», «передан телемаркетологу вручную: …»). */}
      {sales && reply.review_reason ? (
        <Text size="sm" c="dimmed" mt="xs">
          {reply.needs_review ? 'Ждёт человека: ' : ''}
          {reply.needs_review ? reply.review_reason : capitalized(reply.review_reason)}.
        </Text>
      ) : null}
      {superseded !== null ? (
        <Text size="sm" c="dimmed" mt="xs">
          {superseded}
        </Text>
      ) : null}
      {/* Кто ведёт взятый лид или отправил его в отказ — видно без раскрытия разбора; у
          открытого разбора это строка под лентой, второй раз её не печатаем. */}
      {reply.lead && reply.reviewed_at !== null && !active ? (
        <Text size="sm" c="dimmed" mt="xs">
          {leadDecided(reply)}
        </Text>
      ) : null}
    </>
  );
}

interface TheirProps {
  reply: IncomingCard;
  /** Этот ответ разбирают под лентой — пузырь подсвечен. */
  active: boolean;
  /** К ответу применима форма цены: донорский ответ человека или автоответ с суммой. */
  reviewable: boolean;
  /** Ответ лида продаж: причину ожидания называет сервер, разбора под лентой нет. */
  sales: boolean;
  /** Почему ответ перекрыт — словами (`supersededNote`); не перекрыт — пусто. */
  superseded: string | null;
  onPick: (replyId: number) => void;
}

function TheirBubble({ reply, active, reviewable, sales, superseded, onPick }: TheirProps) {
  const pick = active ? null : pickLabel(reply, reviewable);
  return (
    <div className="bubbleRow bubbleRowTheirs">
      <article
        className={active ? 'bubble bubbleTheirs bubbleActive' : 'bubble bubbleTheirs'}
        aria-label={`Ответ ${shownAddress(reply.from_email) ?? 'собеседника'}`}
      >
        <ReplyHead reply={reply} />
        <ReplyText reply={reply} />
        <ReplyNotes reply={reply} active={active} sales={sales} superseded={superseded} />
        {/* Прайс приходит файлом чаще, чем текстом: ответ с вложением не должен
            выглядеть пустым. Файл скачивается, но не показывается внутри страницы —
            он пришёл снаружи (docs/SECURITY.md). */}
        <ReplyFiles replyId={reply.id} files={reply.attachments} />
        <Parsed reply={reply} active={active} sales={sales} />
        <Group justify="space-between" gap="xs" wrap="nowrap" className="bubbleMeta">
          {pick !== null ? (
            <Button variant="light" size="compact-xs" onClick={() => onPick(reply.id)}>
              {pick}
            </Button>
          ) : (
            <span />
          )}
          <Text size="xs" c="dimmed">
            {when(reply.received_at)}
          </Text>
        </Group>
      </article>
    </div>
  );
}

interface FeedProps {
  letters: FeedLetter[];
  incoming: IncomingCard[];
  corridor: Corridor;
  /** Ответ, который разбирают под лентой. */
  activeId: number | null;
  reviewable: (reply: IncomingCard) => boolean;
  /** Переадресация диалога: у её письма в ленте — адрес, куда оно ушло. */
  redirect?: RedirectCard | null;
  /** Письмо лиду без человека: строка — под ответом, по которому лид припаркован. */
  leadLetter?: LeadLetterCard | null;
  sales: boolean;
  onPick: (replyId: number) => void;
  /** Лента забирает остаток колонки высотой окна (переписка рядом со списком,
   *  `ThreadsScreen`), а не растёт до своего потолка. */
  fill?: boolean;
  /** Поле ответа — внизу той же карточки, под лентой, как в мессенджере (`Composer`). */
  composer?: ReactNode;
}

export function ThreadFeed({
  letters,
  incoming,
  corridor,
  activeId,
  reviewable,
  redirect = null,
  leadLetter = null,
  sales,
  onPick,
  fill = false,
  composer = null,
}: FeedProps) {
  const viewport = useRef<HTMLDivElement>(null);
  const items = useMemo(() => feedOf(letters, incoming), [letters, incoming]);
  // Открываемся на последнем письме: разбирают и отвечают на свежее. Новое письмо
  // в ленте (ответили, пришёл ответ) — снова вниз.
  useEffect(() => {
    const node = viewport.current;
    if (node !== null) node.scrollTop = node.scrollHeight;
  }, [items.length]);
  useBottomKept(viewport, items.length > 0, fill);
  if (items.length === 0) return null;
  const bubbles = (
    <Stack gap="sm" p="md" className="threadFeed" aria-label="Переписка">
      {items.map((item) =>
        item.kind === 'letter' ? (
          <OurBubble
            key={`letter-${item.letter.id}`}
            letter={item.letter}
            corridor={corridor}
            to={redirect?.letter_id === item.letter.id ? redirect.address : null}
          />
        ) : (
          <Fragment key={`reply-${item.reply.id}`}>
            <TheirBubble
              reply={item.reply}
              active={item.reply.id === activeId}
              reviewable={reviewable(item.reply)}
              sales={sales}
              superseded={supersededNote(item.reply, incoming)}
              onPick={onPick}
            />
            <LeadLetterLine card={leadLetter} replyId={item.reply.id} />
            {/* Черновик агента — сразу за ответом, на который он написан. */}
            <AgentDraftBanner replyId={item.reply.id} />
          </Fragment>
        ),
      )}
    </Stack>
  );
  if (fill) {
    return (
      <Card className="glassPanel threadFeedFill" p={0}>
        <ScrollArea
          className="threadFeedScroll"
          type="auto"
          scrollbars="y"
          offsetScrollbars
          viewportRef={viewport}
        >
          {bubbles}
        </ScrollArea>
        {composer}
      </Card>
    );
  }
  return (
    <Card className="glassPanel" p={0}>
      <ScrollArea.Autosize
        mah="min(68vh, 760px)"
        type="auto"
        scrollbars="y"
        offsetScrollbars
        viewportRef={viewport}
      >
        {bubbles}
      </ScrollArea.Autosize>
      {composer}
    </Card>
  );
}
