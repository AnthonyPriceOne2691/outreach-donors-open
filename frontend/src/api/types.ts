/** Что отдаёт сервер. Имена полей повторяют схему API один в один:
 *  перевод на ходу — лишний слой, в котором опечатка видна не сразу. */

import type { QueueAutosend } from './autosend';
import type { ContactStatus } from './contactStatus';
import type { PriceDetails, PriceFacets, RowPrice } from './donorPrice';
import type { ForecastLimits } from './forecastLimits';
import type { LeadLetterCard } from './leadLetterTypes';
import type { PriceOrigin, PriceRefusal } from './manualPrice';
import type { Offer } from './offers';
import type { SamePrice } from './priceRecheck';
import type { RedirectCard } from './redirectTypes';
import type { Stage } from './stages';
export type Role = 'admin' | 'operator' | 'donors' | 'advertisers';

/** Именованные действия. Ровно те же, что в матрице прав на сервере. */
export type Permission =
  | 'view'
  | 'run'
  | 'settings'
  | 'prices'
  | 'send'
  | 'senders'
  | 'users'
  | 'sales'
  | 'advertisers'
  | 'donors'
  | 'usage'
  | 'spend';

export interface Me {
  id: number;
  email: string;
  role: Role;
  /** Что человек может на самом деле — роль вместе с точечными исключениями.
   *  Приходит готовым списком, чтобы фронт не повторял у себя матрицу прав
   *  и не разъезжался с ней: кнопка есть, а запрос отказывает. */
  permissions: Permission[];
  must_change_password: boolean;
  last_login_at: string | null;
  /** Вход с кодом из приложения включён (23.11.2026). */
  totp_enabled: boolean;
  /** Роль требует вход с кодом (`AUTH_TOTP_REQUIRED_ROLES` сервера): выключить его нельзя. */
  totp_required: boolean;
}

export interface SignedIn {
  token: string;
  token_type: string;
  expires_in_hours: number;
  user: Me;
}

/** Секрет для приложения-аутентификатора — строкой и ссылкой `otpauth://`. Один раз. */
export interface TotpSetup {
  secret: string;
  uri: string;
  issuer: string;
  account: string;
}

/** Код включён: новый пропуск с карточкой и коды восстановления — один раз. */
export interface TotpEnabled extends SignedIn {
  recovery_codes: string[];
  note: string;
}

export interface UserCard extends Me {
  /** Чем права отличаются от роли. Отобрать обратно можно только это. */
  overrides: Partial<Record<Permission, boolean>>;
  is_active: boolean;
}

export interface OneTimePassword {
  user: UserCard;
  password: string;
  note: string;
}

export interface AccessPatch {
  role?: Role;
  is_active?: boolean;
  permissions?: Partial<Record<Permission, boolean>>;
}

/** Состояние ящика рассылки со стороны отправки. */
export type SenderStatus = 'free' | 'working' | 'paused';

export interface SenderCard {
  id: number;
  domain: string;
  email: string;
  enabled: boolean;
  status: SenderStatus;
  sent_today: number;
  daily_cap: number;
  /** День разгона; 0 — разгон закончен. */
  warmup_day: number;
  /** Сколько писем можно сегодня: на разгоне это меньше дневного капа. */
  warmup_allowance: number;
  warmup_finished: boolean;
  paused_at: string | null;
  pause_reason: string | null;
}

export interface SendersView {
  senders: SenderCard[];
  /** Сколько доменов сейчас может отправлять. Ноль означает, что рассылка
   *  остановлена целиком — об этом предупреждают до нажатия. */
  enabled_domains: number;
}

/** Состояние диалога. Считается сервером по событиям, не хранится. */
export type ThreadState =
  | 'queued'
  | 'waiting'
  | 'replied'
  | 'needs_review'
  | 'priced'
  | 'declined'
  | 'free'
  | 'bounced'
  | 'unsubscribed'
  | 'stopped'
  | 'lead'
  | 'lead_taken'
  | 'lead_refused'
  | 'lead_clarified'
  | 'lead_timer'
  | 'lead_empty_asked'
  | 'sales_pending'
  | 'recheck';

export interface ThreadCard {
  id: number;
  host: string;
  contact_email: string | null;
  campaign: string;
  /** Этап рассылки: донору писали о цене, рекламодателю — оффер, продажам — лиду. */
  stage: Stage;
  state: ThreadState;
  /** Переписка с ответом — диалог: ответил человек, или ответ ждёт разбора, или цена из него
   *  принята (сервер, `outreach/threads.is_answered`, 16.11.2026). «Диалоги» доноров и
   *  рекламодателей показывают такие, «Ждём ответа» на экране «Письма» — остальные. Сервер
   *  отдаёт поле всегда; в типе оно необязательное, чтобы карточки, записанные в тестах до
   *  него, оставались верными. Нет поля — не судим: ни в «Ждём ответа», ни мимо. */
  answered?: boolean;
  messages_sent: number;
  last_event_at: string | null;
  last_reply_at: string | null;
  price_white: string | null;
  price_grey: string | null;
  currency: string | null;
  redirect?: RedirectCard | null;
  /** Письмо лиду без человека: уточнение или таймер. Пусто — лид не парковали. */
  lead_letter?: LeadLetterCard | null;
}

export type MessageStatus = 'queued' | 'sending' | 'sent' | 'delivered' | 'bounced' | 'stopped';

export interface LetterCard {
  id: number;
  step: number;
  status: MessageStatus;
  subject: string | null;
  body: string | null;
  sent_at: string | null;
  /** Доля изменённых слов относительно шаблона, 0–1 — как у письма в очереди. */
  uniqueness: number | null;
  /** Номер входящего ответа, на который это наше письмо отвечает. */
  answers_reply_id: number | null;
}

export type ReplyKind = 'human' | 'auto_reply' | 'bounce' | 'unsubscribe';

/** Вложение ответа: сведения о файле. Сам файл — отдельным запросом
 *  (`downloadAttachment`) и только на скачивание. */
export interface ReplyAttachment {
  id: number;
  name: string;
  /** Байт. `null` — размер неизвестен: файл назван, но не пришёл. */
  size: number | null;
  content_type: string | null;
  /** Файл сохранён и скачивается. */
  accepted: boolean;
  /** Почему не сохранён — словами сервера. */
  reason: string | null;
}

export interface IncomingCard {
  id: number;
  kind: ReplyKind;
  /** Почему ответ — автоответ: правило разбора, у подписи автомата — и заголовок. */
  kind_reason?: string | null;
  raw_body: string;
  /** То, что написал человек, — без цитаты нашего письма и подписи (то же правило,
   *  что у разбора цены). Экран показывает его, письмо целиком — по раскрытию.
   *  Необязательное: сервер до 09.10.2026 поля не отдавал — тогда весь текст. */
  fresh_body?: string;
  received_at: string;
  /** Адрес, с которого ответили. Может отличаться от того, кому писали:
   *  на общий ящик смотрит секретарь и пересылает письмо редактору. */
  from_email: string | null;
  subject: string | null;
  /** Прайс приходит вложением чаще, чем текстом: ответ с файлом
   *  не должен выглядеть пустым. */
  attachments: ReplyAttachment[];
  price_white: string | null;
  price_grey: string | null;
  currency: string | null;
  offers?: Offer[] | null;
  payment_methods: string[] | null;
  confidence: number | null;
  /** Продаёт ли донор размещение по разбору: sells, declines, unclear. */
  placement: string | null;
  /** Ждёт ли разбор человека. Считает сервер: порог живёт в настройках,
   *  и второй его экземпляр на фронте разъехался бы при первой правке. */
  needs_review: boolean;
  /** Перекрыт ответом с этим номером: позже донор назвал цену, она принята, — не разбирают. */
  superseded_by?: number | null;
  /** Почему ответ ждёт человека не по уверенности разбора, — словами: автоответ с суммой
   *  в валюте (модель автоответы не разбирает) или ответ лида продаж. Решает сервер тем же
   *  правилом, что приём; пусто или нет поля (записан до поля) — обычный ответ. */
  review_reason?: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  /** Ответ рекламодателя — лид: его не разбирают, а берут в работу. */
  lead: boolean;
  /** `refused` — лид в отказе (25.11.2026), в CRM не ушёл; `clarified` и `timer` — лид припаркован
   *  моделью, ему пишет система (02.12.2026, `threads/LeadRefuse.tsx`); `empty_asked` — ответ
   *  пришёл пустым, и система его переспросила (10.12.2026); иначе — `null`. */
  decision: 'refused' | 'clarified' | 'timer' | 'empty_asked' | null;
  /** Ответ лида пришёл без текста и вложений (10.12.2026, `replies/empty_reply.py` сервера): под
   *  ним строка «Письмо пришло без текста и вложений». Нет поля — сервер старше поля. */
  empty?: boolean;
  /** Ответ на перезапрос цены без числа — прежняя цена донора для «Цена та же». */
  same_price?: SamePrice | null;
}

export interface ReviewPrice {
  price_white: string | null;
  price_grey: string | null;
  currency: string | null;
  /** Нет поля — оплата не правится, остаётся найденной разбором (12.10.2026). */
  payment_methods?: string[];
  /** Донор ответил «не продаём размещения» — поля цены при этом пусты. */
  declines?: boolean;
}

export interface Reviewed {
  id: number;
  reviewed_by: string;
  stored_price: boolean;
  seller_answer: 'sells' | 'declines' | null;
}

export type DonorStatus = 'suitable' | 'unsuitable' | 'unchecked';
// Исход поиска адреса — своим файлом вместе со словами (`contactStatus.ts`).
export type { ContactStatus };
/** Ступень лестницы, давшая адрес, — значения сервера (`ContactSource`): чужое значение
 *  оставляло колонку «Откуда» пустой. Сверку держит тест сервера. */
export type ContactSource = 'page' | 'whois' | 'provider' | 'manual';
export type RunStatus = 'queued' | 'estimating' | 'running' | 'done' | 'stopped';

export interface PoolRequest {
  preset: string;
  country: string;
  /** Про что ключи. Пусто — законный исход: широкий пул иногда и нужен.
   *  Несколько тем дают больше доменов на тот же потолок: внутри темы
   *  выдача пересекается сама с собой, между темами почти нет. */
  topics?: string[];
  cap?: number;
}

export interface KeywordPool {
  keywords: string[];
  /** На каких языках собирали. Выводятся из страны, оператор их не задаёт. */
  languages: string[];
  asked: number;
  received: number;
  rejected: number;
  near_duplicates: number;
  /** Отказы модели. Пул, собранный наполовину из-за них, внешне
   *  неотличим от пула, который модель честно не набрала. */
  refusals: string[];
  tokens: number;
  model: string;
}

/** Режим покупки выдачи (`backend/features/serp/modes.py`): цена против ожидания. */
export type SerpMode = 'standard' | 'priority' | 'live';

export interface RunRequest {
  keywords: string[];
  country: string;
  depth_pages: number;
  /** Потолок юнитов на этот прогон. Пусто — весь остаток по капу. */
  cap?: number;
  /** Режим выдачи. Пусто — умолчание сервиса, быстрый. */
  serp_mode?: SerpMode;
}

export interface Forecast extends ForecastLimits {
  keywords: number;
  depth_pages: number;
  expected_results: number;
  expected_domains: number;
  units_screen: number;
  units_metrics: number;
  units_by_country: number;
  units_total: number;
  units_left: number;
  units_cap: number | null;
  budget: number;
  /** Помещается ли смета в бюджет. По этому полю блокируется кнопка. */
  affordable: boolean;
  shortfall: number;
  /** Кап и наш расход — на цикл ключа (с `cycle_start`); кап `null` — см. `cap_unknown`. */
  units_spent_in_cycle: number;
  cap_left: number;
  cycle_start: string;
  cycle_by_key: boolean;
  cap_unknown: string | null;
  /** Потолок, названный человеком для этого прогона. */
  run_ceiling: number | null;
  /** Ожидаемая стоимость выдачи в долларах. Другой счёт, не юниты. */
  serp_cost_usd: number;
  /** Режим, по которому посчитана цена выдачи, и сколько её ждать, секунд. */
  serp_mode: SerpMode;
  serp_wait_s: number;
  /** Доля уникальных, которой посчитаны домены сметы: по ней экран называет дубли. */
  unique_share: number;
}

export interface RunCard {
  id: number;
  status: RunStatus;
  country: string;
  keywords: number;
  estimated_units: number | null;
  actual_units: number | null;
  /** На сколько смета разошлась с фактом, в долях. */
  estimate_error: number | null;
  stats: Record<string, unknown> | null;
  started_at: string;
  /** Последний признак жизни: у идущего прогона — удар heartbeat, а не запись итога. */
  alive_at: string;
  /** Сколько доменов дала выдача. Появляется раньше любых трат. */
  hosts: number | null;
  /** О скольких доменах прогона человек сказал своё (рассмотрение или «Отбор»)
   *  и сколько раз разошёлся с судьёй. Считается при чтении: решают после. */
  reviewed: number;
  disagreements: number;
  /** Очередь рассмотрения: статус → сколько. Пусто — прогон сделан до очереди. */
  queue: Partial<Record<ReviewDecision, number>>;
  /** Почему прогон остановлен или прерывался — словами человека, без имён
   *  классов (их сервер убирает и из старых записей). `null` — причины нет. */
  reason: string | null;
  /** Кто запустил — почта из записи журнала о запуске; `null` — записи нет. */
  started_by: string | null;
}

export interface RunsView {
  runs: RunCard[];
  /** Сколько прогонов всего, а не на этой странице. */
  total: number;
  /** Номер страницы (с единицы) и её размер: по ним и `total` экран считает страницы. */
  page: number;
  limit: number;
  /** Сколько воркеров слушает очередь. `null` — спросить не удалось,
   *  и это не ноль: неизвестность и пустота требуют разных слов. */
  workers: number | null;
  /** Сколько прогонов стоит в очереди — по всей истории, а не на этой
   *  странице: «задачу некому взять» касается и того, кто смотрит вторую. */
  queued: number;
}

export interface RunQueued {
  run_id: number;
  job_id: string;
  note: string;
}

/** Метрики донора: в сроке, пора обновить, не проверялись (`browse.Freshness`). */
export type DonorFreshness = 'fresh' | 'stale' | 'never';

export interface DonorRowCard extends RowPrice {
  id: number;
  host: string;
  status: DonorStatus;
  reject_reason: string | null;
  dr: number | null;
  org_traffic: number | null;
  geo: string | null;
  geo_top_share: number | null;
  /** Топ-5 стран с долями (16.10.2026) и признак неполной: в ней одна верхняя страна. */
  geo_breakdown?: { country: string; share: number }[] | null;
  geo_partial?: boolean;
  contacts: number;
  contact_status: ContactStatus | null;
  last_price: string | null;
  last_price_currency: string | null;
  metrics_refreshed_at: string | null;
  /** Данные ещё в сроке годности: за них уже заплачено. */
  fresh: boolean;
  /** То же правило, что у фильтра «Данные», — считает сервер. */
  freshness: DonorFreshness;
}

/** Кто ждёт решения человека: из них получаются доноры. */
export interface DonorsWaiting {
  domains: number;
  /** Прогоны, в очередях которых ждут, новые первыми. */
  runs: number[];
}

export interface DonorsPage extends PriceFacets {
  rows: DonorRowCard[];
  total: number;
  /** Вердикт → сколько доноров, по всем донорам экрана, а не по фильтру. */
  counts: Record<string, number>;
  /** Страна (код) → сколько доноров: варианты фильтра «Гео». */
  countries: Record<string, number>;
  /** Состояние метрик → сколько доноров: варианты фильтра «Данные». */
  freshness: Partial<Record<DonorFreshness, number>>;
  /** Сколько строк выгрузка кладёт в файл за раз. */
  export_limit: number;
  waiting: DonorsWaiting;
}

export interface ContactCard {
  id: number;
  email: string;
  source: ContactSource;
  last_contacted_at: string | null;
  last_replied_at: string | null;
  /** Почему адрес нельзя удалить; `null` — можно. */
  removal_refusal: string | null;
  /** Письмо сюда не дошло: ящика нет или его больше не читают. Письма
   *  на такой адрес не собираются — следующее уходит на другой. */
  bounced: boolean;
}

/** Решение человека о домене: донор — только принятый (`donors/standing.py`). */
export type DonorReview = 'accepted' | 'rejected';

export interface DonorFullCard
  extends Omit<DonorRowCard, 'contacts'>, PriceOrigin, PriceRefusal, PriceDetails {
  geo_breakdown: { country: string; share: number }[] | null;
  /** Разбивка неполная: в ней одна верхняя страна — до 16.10.2026 остальные не
   *  спрашивали, когда она совпадала со страной прогона. */
  geo_partial: boolean;
  metrics: Record<string, unknown> | null;
  expires_at: string | null;
  contact_attempted_at: string | null;
  last_price_at: string | null;
  last_offers?: Offer[] | null;
  /** Адреса в том порядке, в каком их берёт сборка писем: лучший первым. */
  contacts: ContactCard[];
  /** Почему поиск адреса сейчас не ставится; `null` — ставится. Правило то же,
   *  что у общего поиска, и решает его сервер — экран только показывает. */
  contact_refusal: string | null;
  /** `null` — кандидат, ещё не решали. Кто и когда решил — рядом. */
  review: DonorReview | null;
  review_by?: string | null;
  review_at?: string | null;
  /** Прогон, в очереди которого о домене решают или решили. */
  review_run: number | null;
  /** На какой адрес ушло бы первое письмо — запросом сборки писем. */
  letter_contact_id: number | null;
  /** Почему письмо не соберётся ни на один адрес; `null` с адресом — адресов нет. */
  letter_blocked: string | null;
  /** Что сказать рядом с адресом письма: прежние письма не дошли, и это уйдёт
   *  на следующий адрес. `null` — сказать нечего. */
  letter_note: string | null;
  /** Переписки с донором на Этапе 1 — новая первой: «Открыть диалог →» ведёт в неё.
   *  Пусто — писем донору ещё не было. */
  threads: number[];
}

export interface ThresholdsBody {
  min_dr: number;
  min_org_traffic: number;
  min_refdomains: number;
  min_keywords: number;
}

export interface ThresholdsVersion extends ThresholdsBody {
  version: number;
  created_by: string | null;
  created_at: string;
}

/** Допустимые значения порога: целые от `min` до `max` включительно. */
export interface ThresholdRange {
  min: number;
  max: number;
}

export interface ThresholdsView {
  /** Пусто, пока порогов не заводили: тогда действуют умолчания. */
  current: ThresholdsVersion | null;
  defaults: ThresholdsBody;
  history: ThresholdsVersion[];
  /** Границы каждого порога — те же, по которым отказывает сервер. */
  limits: Record<keyof ThresholdsBody, ThresholdRange>;
}

export type UsageProvider = 'ahrefs' | 'serp' | 'llm' | 'email' | 'hunter';

export interface ArticleCard {
  provider: UsageProvider;
  operation: string;
  units: number;
  amount_usd: string;
  calls: number;
}

export interface SpendingView {
  since: string;
  articles: ArticleCard[];
  units_by_provider: Record<string, number>;
  amount_by_provider: Record<string, string>;
  total_units: number;
  total_amount: string;
  /** Остаток **у провайдера**: ключ общий с соседней системой, поэтому
   *  её траты тоже уменьшают это число. `null` — спросить не удалось. */
  ahrefs_left: number | null;
  ahrefs_left_error: string | null;
  /** Остаток денег у источника выдачи. Счёт свой, чужого расхода в нём нет. */
  serp_left_usd: string | null;
  serp_spent_by_us: string;
  serp_left_error: string | null;
}

/** Границы коридора отличия. Приходят с сервера: второй экземпляр чисел
 *  на фронте разъехался бы с настройкой при первой её правке, и экран
 *  показывал бы «в коридоре» там, где его уже нет. */
export interface Corridor {
  min: number;
  max: number;
}

export interface LetterTransport {
  name: string;
  /** Уходит ли письмо на самом деле. У нулевого транспорта — нет, и
   *  показать это обязательно: письмо, помеченное отправленным и никуда
   *  не ушедшее, выглядит как работа. */
  real: boolean;
  /** Почему транспорт не собрался, если не собрался. */
  problem: string | null;
}

/** Письмо в очереди — целиком, вместе с текстом. */
export interface Followup {
  /** 1 — первое напоминание, 2 — последнее. */
  step: number;
  subject: string;
  body: string;
  /** Через сколько дней после предыдущего письма уйдёт. */
  in_days: number;
}

export interface QueuedLetter {
  id: number;
  host: string;
  email: string | null;
  campaign: string;
  status: MessageStatus;
  subject: string | null;
  body: string | null;
  /** Доля изменённых слов относительно шаблона, 0–1. */
  uniqueness: number | null;
  /** Что не так с этим числом. Пусто — в коридоре. */
  verdict: string | null;
  /** Добивки этого донора — текстом, каким они уйдут. */
  followups: Followup[];
}

export interface LetterZone {
  name: string;
  /** `rewrite` — переписывает модель под донора, `fixed` — уходит как есть. */
  kind: 'rewrite' | 'fixed';
  title: string;
  text: string;
}

/** Текст первого письма по зонам — для правки перед созданием рассылки. */
export interface LetterDraftView {
  subject: string;
  zones: LetterZone[];
}

/** Поправленный текст: тема и содержимое зон по именам. */
export interface LetterDraft {
  subject: string;
  zones: Record<string, string>;
}

/** Этап рассылки: донорам — вопрос о цене, рекламодателям — оффер под найденную ссылку. */
export type LetterStage = 'donors' | 'advertisers';

export interface LettersView {
  /** Чья это очередь: у этапов свои письма, текст по умолчанию и воронка. */
  stage: LetterStage;
  letters: QueuedLetter[];
  /** Сроки добивок по умолчанию: их предлагает сервер, а не помнит фронт. */
  followup_default: number[];
  /** Текст первого письма по умолчанию — тот, что лежит в коде. */
  letter_default: LetterDraftView;
  /** Настройки, из-за которых отправить нельзя ни одно письмо. */
  blocked_by: string[];
  transport: LetterTransport;
  corridor: Corridor;
  /** Где кончились адресаты: пустая очередь при «всем написали» и при
   *  «ни у кого нет адреса» выглядит одинаково. Ступени у этапов свои. */
  funnel: Record<string, number>;
  /** Вся очередь этапа: `letters` — только её начало, а кнопка пачки называет всю. */
  queued_total: number;
  /** Писем очереди, оставшихся шаблоном из-за отказа модели: «Переписать шаблонные · N». */
  templated?: number;
  /** Сколько писем берёт одна пачка «Отправить очередь»: число называет сервер. */
  batch_max: number;
  /** Уходит ли очередь сама (`letters/autosend.py` на сервере): отметка в окне пачки и
   *  строка под кнопкой. Нет поля — сервер старше режима: окно пачки — прежнее. */
  autosend?: QueueAutosend;
}

export interface BuildLettersRequest {
  campaign: string;
  /** Кому. Нет — донорам: так сервер понимает и старые запросы. */
  stage?: LetterStage;
  country?: string;
  niche?: string[];
  limit?: number;
  /** Через сколько дней после предыдущего письма уходят добивки. */
  followup_days?: number[];
  /** Поправленный текст первого письма. Нет — текст по умолчанию
   *  у новой рассылки или собственный у найденной. */
  letter?: LetterDraft;
  /** Прогоны, из принятых доноров которых собирается рассылка. У
   *  рекламодателей прогонов нет — сервер откажет, если их прислать. */
  run_ids?: number[];
}

export interface BuildQueued {
  job_id: string;
}

export interface SendResult {
  id: number;
  sender_email: string;
  real: boolean;
}

/** Почему адресату не пишем. Имена те же, что в базе и в журнале. */
export type SuppressionReason = 'unsubscribed' | 'complained' | 'supplier' | 'manual';

export interface StopEntry {
  id: number;
  host: string | null;
  email: string | null;
  reason: SuppressionReason;
  /** Пусто — запрет действует на всех этапах. */
  stage: Stage | null;
  created_by: string | null;
  created_at: string;
  /** Докуда запись держит. Пусто — навсегда. */
  expires_at: string | null;
  /**
   * Срок вышел: запись видна, но письма больше не держит. Считает
   * сервер — сравнение дат здесь шло бы по часам браузера.
   */
  expired: boolean;
  /**
   * Решение адресата, а не наше: снимается только с причиной. Считает
   * сервер — свой экземпляр правила на фронте разошёлся бы с ним
   * на первой новой причине.
   */
  donor_decision: boolean;
}

export interface StopListView {
  rows: StopEntry[];
  total: number;
  donor_decisions: number;
  /** Сколько строк уже истекло и никого не держит. */
  expired: number;
}

/** Одна тревога сторожа тишины: что молчит и что это значит. */
export interface AlarmCard {
  code: string;
  title: string;
  detail: string;
}

export interface WatchdogView {
  alarms: AlarmCard[];
}

/** Воронка главной: ниже `accepted` — среди доноров; «С адресом» — адрес есть в базе. */
export interface OverviewDonors {
  total: number;
  /** Не проверены метриками — не отсеяны, их добирают позже. */
  unchecked: number;
  suitable: number;
  accepted: number;
  rejected: number;
  with_email: number;
  form_only: number;
  /** Скольким донорам ушло хотя бы одно письмо. */
  written: number;
  /** Сколько ответили человеком, а не автоответчиком. */
  replied: number;
  priced: number;
  /** Цена не старше срока годности. */
  priced_fresh: number;
}

/** Что без человека не сдвинется. */
export interface OverviewWaiting {
  /** Доменов ждут решения в очередях прогонов — каждый один раз. */
  review: number;
  /** Прогоны с ожидающими, новые первыми. */
  review_runs: number[];
  prices: number;
  leads: number;
  forms: number;
  advertisers: number;
  niche: number;
  /** Из ждущих на «Формах» — рекламодателей; нет поля — сервер старше экрана. */
  advertiser_forms?: number;
}

export interface OverviewLetters {
  queued: number;
  /** Ушло всего, вместе с отказами доставки. */
  sent: number;
  delivered: number;
  bounced: number;
}

export interface OverviewView {
  donors: OverviewDonors;
  waiting: OverviewWaiting;
  letters: { donors?: OverviewLetters; advertisers?: OverviewLetters };
  /** Последний прогон — той же карточкой, что строка истории прогонов. */
  last_run: RunCard | null;
  /** Юниты Ahrefs, потраченные нами в цикле ключа (с `ahrefs_since`), против капа; кап `null`
   *  — размер ключа неизвестен; `ahrefs_by_key` ложь — цикл календарный. */
  ahrefs_units: number;
  ahrefs_cap: number | null;
  ahrefs_since: string;
  ahrefs_by_key: boolean;
  serp_usd: string;
  transport: LetterTransport;
  /** Ответов, не привязанных ни к одному нашему письму, — тем же условием,
   *  что у вкладки «Не привязаны» на экране диалогов. */
  unbound_replies: number;
}

/** Состояние поиска контактов: сколько ждёт, идёт ли сейчас, чем кончился прошлый. */
export interface ContactsState {
  pending: number;
  running: boolean;
  job_id: string | null;
  last: Record<string, unknown> | null;
  workers: number | null;
  /** Исход последней задачи целиком — в том числе упавшей или ждущей повтора. */
  job?: JobCard | null;
}

/** Исход фоновой задачи словами человека (`/api/jobs/{id}`). */
export type JobState =
  | 'queued'
  | 'running'
  | 'retry_wait'
  | 'done'
  | 'refused'
  | 'failed'
  | 'unknown';

export interface JobCard {
  job_id: string;
  kind: string;
  state: JobState;
  title: string;
  error: string | null;
  report: Record<string, unknown> | null;
  retries_left: number | null;
  next_try_at: string | null;
  ended_at: string | null;
}

export interface ContactsQueued {
  job_id: string;
  pending: number;
}

/** Донор из ручной очереди: у него есть форма и нет адреса. */
export interface FormCard {
  donor_id: number;
  domain_id: number;
  host: string;
  dr: number | null;
  org_traffic: number | null;
  attempted_at: string | null;
}

export interface FormsView {
  rows: FormCard[];
  /** Сколько ждёт рук всего, а не на этой странице. */
  total: number;
  /** Какая это страница и сколько на ней доноров — размер называет сервер. */
  page: number;
  limit: number;
  monthly_left: number;
  monthly_cap: number;
  /** Ждут рук во вкладке рекламодателей; нет поля — сервер старше экрана. */
  advertisers_waiting?: number;
  /** Через сколько дней после прошлого поиска закрытому «Не вышло» поищут адрес снова. */
  retry_days?: number;
}

/** Кандидат в рекламодатели: балл скоринга и всё, по чему решает человек. */
export interface CandidateCard {
  id: number;
  donor_host: string;
  target_root: string;
  points: number;
  verdict: 'bought' | 'pending' | 'skipped' | 'blocked';
  /** Причины строками: их читают глазами, а не разбирают кодом. */
  reasons: string[];
  links: number;
  pages: number;
  /** Страница и анкор, под которые будет написано письмо, и когда вышла статья. */
  best_page_url: string | null;
  best_anchor: string | null;
  best_published?: string | null;
  confirmed: boolean | null;
  decided_by: string | null;
  decided_at: string | null;
  /** Ответ на решение: что сказать рядом — «рекламодатель уже ответил». */
  warning?: string | null;
}

export interface CandidatesView {
  rows: CandidateCard[];
  waiting: number;
  /** Счётчики по всем вердиктам: по отсеянным видно, что список работает. */
  counts: Record<string, number>;
}

// --- отбор: кто принят, кто отклонён, кем и почему ----------------------

export type SelectionTab = 'accepted' | 'review' | 'rejected';
export type JudgeDecider = 'rule' | 'model' | 'arbiter';
export type HumanIntent = 'publisher' | 'sells_own' | 'non_commercial';
export type SellerAnswerKind = 'sells' | 'free' | 'declines';

/** Фильтры под колонками отбора — по одному на колонку. `none` — «из этого
 *  источника ничего»: донора нет, вердикта нет, ответа нет. */
export type SelectionThresholds = DonorStatus | 'none';
export type SelectionJudge = JudgeDecider | 'none';
export type SelectionAnswer = 'answered' | 'none' | SellerAnswerKind;
export type SelectionHuman = 'unreviewed' | 'reviewed' | 'disagrees';

export interface MachineView {
  intent: string | null;
  recommendation: 'accept' | 'review' | 'reject' | null;
  decided_by: JudgeDecider | null;
  quote: string | null;
  reason: string | null;
  source_url: string | null;
  home_shop: string[];
  home_reached: boolean | null;
  judged_at: string | null;
}

export interface SellerView {
  answer: SellerAnswerKind | null;
  answered_at: string | null;
  price: string | null;
  currency: string | null;
}

export interface HumanView {
  intent: HumanIntent | null;
  note: string | null;
  decided_at: string | null;
}

export interface SelectionCard {
  domain_id: number;
  host: string;
  tab: SelectionTab;
  donor_id: number | null;
  status: DonorStatus | null;
  reject_reason: string | null;
  dr: number | null;
  org_traffic: number | null;
  machine: MachineView;
  human: HumanView;
  seller: SellerView;
  disagrees: boolean;
}

export interface SelectionView {
  rows: SelectionCard[];
  total: number;
  /** Номер страницы и её размер — размер называет сервер. */
  page: number;
  limit: number;
  tabs: Record<SelectionTab, number>;
  reviewed: number;
  disagreements: number;
  layers: Partial<Record<JudgeDecider, { checked: number; agreed: number }>>;
  /** Сколько доноров ответили, продают ли размещение. */
  answered: number;
  /** Сходимость судьи с ответами доноров — точность отбора в главном. */
  answer_layers: Partial<Record<JudgeDecider, { checked: number; agreed: number }>>;
}

// --- калибровка разбора ответов -----------------------------------------

export interface VersionCalibration {
  version: string;
  reviewed: number;
  as_is: number;
  edited: number;
  wrong: Record<string, number>;
  auto_stored: number;
  waiting: number;
}

export interface CalibrationView {
  versions: VersionCalibration[];
}

// --- Рассмотрение прогона ---

export type ReviewDecision = 'pending' | 'accepted' | 'rejected';
export type ReviewTier = 'likely' | 'open' | 'doubtful';

/** Кандидат очереди рассмотрения прогона. Имя своё, а не `CandidateCard`:
 *  так называется кандидат в рекламодатели, и два интерфейса с одним именем
 *  TypeScript молча склеивал в один — у каждого появлялись чужие поля. */
export interface ReviewCandidate {
  candidate_id: number;
  domain_id: number;
  host: string;
  status: ReviewDecision;
  /** Ярус по совету судьи: сверху вероятные доноры, внизу сомнительные. */
  tier: ReviewTier;
  /** Решение перенесено из прошлого прогона. */
  carried: boolean;
  decided_by: string | null;
  decided_at: string | null;
  note: string | null;
  dr: number | null;
  org_traffic: number | null;
  geo: string | null;
  geo_top_share: number | null;
  contact_status: ContactStatus | null;
  /** По каким ключам прогона нашёлся домен. */
  found_by: string[];
  /** Почему стоит первым в ярусе: сайт сам продаёт размещение. Пусто — признака нет. */
  sells: string | null;
  /** Чей голос сказал «продаёт»: признак показывается один раз, в колонке
   *  своего источника (ответ — у «Донор ответил», судья — у судьи). */
  sells_by: SellsBy | null;
  machine: MachineView;
  seller: SellerView;
}

/** Откуда известно, что сайт продаёт размещение. */
export type SellsBy = 'answer' | 'human' | 'judge' | 'door';

export interface ReviewRunHead {
  id: number;
  country: string;
  keywords: number;
  created_at: string;
}

/** Что дал один ключ: сколько нашёл и что из этого решил человек. */
export interface KeywordYield {
  keyword: string;
  /** Доменов в выдаче по ключу — всех, до порогов и судьи. */
  found: number;
  /** Дошли до рассмотрения (годны по порогам). */
  queued: number;
  accepted: number;
  rejected: number;
  pending: number;
  /** В скольких прогонах ключ был. */
  runs: number;
}

export interface ReviewView {
  run: ReviewRunHead;
  rows: ReviewCandidate[];
  /** Что дали ключи прогона. `null` — прогон не хранит, какой ключ что нашёл. */
  keywords: KeywordYield[] | null;
  counts: Record<ReviewDecision, number>;
  /** Скрыто под фильтром сомнительных: судья советует отказ. */
  hidden: number;
}

export interface DecideResult {
  changed: number;
  accepted: number;
  contacts_job_id: string | null;
}
