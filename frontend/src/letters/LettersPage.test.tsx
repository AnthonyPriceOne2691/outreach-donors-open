/**
 * Экран писем: что видно до нажатия и что уходит на сервер.
 *
 * Проверяется не «отрисовалось», а три обещания экрана: текст письма
 * виден целиком, отправка не нажимается, пока её что-то блокирует,
 * и ненастоящий транспорт называет себя вслух. Все три — про то, чтобы
 * человек не узнал о препятствии после нажатия.
 */

import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { AppRoutes } from '../App';
import { ADMIN, NO_STUCK_LETTERS, OPERATOR, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import type { Call } from '../test/server';
import { serve } from '../test/server';

/** Адрес запроса из того, что отдали в `fetch`. */
function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}
const LETTER = {
  id: 7,
  host: 'digest-weekly.example.test',
  email: 'editor@digest-weekly.example.test',
  campaign: 'Демонстрация',
  status: 'queued',
  subject: 'Advertising rates for digest-weekly.example.test',
  body: 'Good afternoon to you,\n\nI have been reading digest-weekly.example.test.\n\nBest regards,\nAnna Ro',
  uniqueness: 0.19,
  verdict: null,
  followups: [
    {
      step: 1,
      subject: 'Advertising rates for digest-weekly.example.test',
      body: 'Hi again,\n\nI wrote to you last week about digest-weekly.example.test.',
      in_days: 7,
    },
    {
      step: 2,
      subject: 'Advertising rates for digest-weekly.example.test',
      body: 'Hello,\n\nThis is my last note about digest-weekly.example.test.',
      in_days: 14,
    },
  ],
};

const OFF_CORRIDOR = {
  ...LETTER,
  id: 8,
  host: 'city-news.example.test',
  email: 'info@city-news.example.test',
  uniqueness: 0.04,
  verdict: 'отличие 4% ниже коридора 15–25%: письмо слишком похоже на шаблон',
};

const LETTER_DEFAULT = {
  subject: 'Guest article on {{host}}',
  zones: [
    { name: 'greeting', kind: 'rewrite', title: 'Приветствие', text: 'Hi,' },
    { name: 'ask', kind: 'rewrite', title: 'Вопросы', text: 'Could you let me know:\n1. Price?' },
    { name: 'terms', kind: 'fixed', title: 'Условия', text: 'We pay promptly.' },
    { name: 'signature', kind: 'fixed', title: 'Подпись', text: 'Best regards,\n{{sender_name}}' },
  ],
};

/** Прогон, в котором кого-то приняли: из него и собирается рассылка. */
const RUN_WITH_ACCEPTED = {
  id: 18,
  status: 'done',
  country: 'us',
  keywords: 100,
  estimated_units: 15000,
  actual_units: 17000,
  estimate_error: 0.133,
  stats: null,
  started_at: '2026-09-23T16:21:00Z',
  alive_at: '2026-09-23T16:40:00Z',
  hosts: 500,
  reviewed: 0,
  disagreements: 0,
  queue: { pending: 380, accepted: 14 },
  reason: null,
};

/** Задача сборки, как её отдаёт сервер сразу после постановки. */
const BUILD_JOB = {
  job_id: 'j',
  kind: 'сборка писем',
  state: 'queued',
  title: 'в очереди',
  error: null,
  report: null,
  retries_left: 3,
  next_try_at: null,
  ended_at: null,
};

const VIEW = {
  letters: [LETTER, OFF_CORRIDOR],
  followup_default: [7, 14],
  letter_default: LETTER_DEFAULT,
  blocked_by: [],
  transport: { name: 'null', real: false, problem: null },
  corridor: { min: 0.15, max: 0.25 },
  funnel: { подходящих: 12, 'с адресом': 9, 'вне стоп-листа': 9, 'ещё не писали': 2 },
};

async function openLetters(
  view: Record<string, unknown> = {},
  routes: Record<string, unknown> = {},
  who = ADMIN,
) {
  localStorage.setItem(TOKEN_KEY, 'пропуск');
  const recorded = serve({
    'GET /api/auth/me': { body: who },
    'GET /api/letters': { body: { ...VIEW, ...view } },
    'GET /api/runs/with-accepted': { body: [RUN_WITH_ACCEPTED] },
    // После «Собрать очередь» строка задачи сама спрашивает её исход.
    'GET /api/jobs/j': { body: BUILD_JOB },
    ...NO_STUCK_LETTERS,
    ...(routes as Record<string, never>),
  });
  renderWith(<AppRoutes />, '/letters');
  await screen.findByRole('heading', { name: 'Письма' });
  // Заголовок стоит и до прихода очереди — ждём саму очередь: её шапку.
  await screen.findByRole('heading', { name: 'Очередь' });
  return recorded;
}

/** Пока в очереди есть письма, сборка свёрнута в строку — раскрываем. Раскрытие
 *  идёт кадром анимации, поэтому ждём, пока кнопка сборки станет видна. */
async function openBuild(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('button', { name: 'Сборка очереди' }));
  await screen.findByRole('button', { name: 'Собрать очередь' });
}

describe('цепочка писем', () => {
  it('добивки видны здесь же, а не приходят сюрпризом от донора', async () => {
    await openLetters();
    const user = userEvent.setup();

    await user.click(screen.getByRole('tab', { name: 'Добивка 1' }));

    expect(screen.getByText(/Hi again/)).toBeInTheDocument();
    expect(screen.getByText(/через 7 дн/)).toBeInTheDocument();
  });

  it('добивку не правят и не отправляют руками', async () => {
    await openLetters();
    const user = userEvent.setup();

    await user.click(screen.getByRole('tab', { name: 'Добивка 2' }));

    // Текст добивки один на всю рассылку и живёт шаблоном в коде;
    // уходит она по сроку, а не по кнопке.
    expect(screen.queryByRole('button', { name: 'Отправить' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Поправить' })).not.toBeInTheDocument();
  });

  it('смена письма возвращает к первому', async () => {
    await openLetters();
    const user = userEvent.setup();
    await user.click(screen.getByRole('tab', { name: 'Добивка 1' }));

    await user.click(screen.getByText('city-news.example.test'));

    expect(screen.getByRole('tab', { name: 'Первое письмо' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
  });

  it('сроки добивок уходят вместе с рассылкой', async () => {
    const recorded = await openLetters(
      {},
      { 'POST /api/letters/build': { body: { job_id: 'j' } } },
    );
    const user = userEvent.setup();
    await openBuild(user);

    await user.type(screen.getByLabelText('Кампания'), 'Май');
    await user.click(await screen.findByLabelText(/№18/));
    await user.clear(screen.getByLabelText('Добивка 1, дней'));
    await user.type(screen.getByLabelText('Добивка 1, дней'), '3');
    await user.click(screen.getByRole('button', { name: 'Собрать очередь' }));

    const call = recorded.calls.find((one: Call) => one.path === '/api/letters/build');
    expect(call?.body).toMatchObject({ campaign: 'Май', followup_days: [3, 14], run_ids: [18] });
  });
});

describe('прогоны рассылки', () => {
  it('в выборе все прогоны с принятыми, а не первая страница истории', async () => {
    // История прогонов с 25.09.2026 отдаётся страницами по десять. Выбор
    // рассылки брал тот же список и молча потерял бы старые прогоны
    // с принятыми донорами; теперь у него свой запрос.
    const ready = Array.from({ length: 12 }, (_, index) => ({
      ...RUN_WITH_ACCEPTED,
      id: 30 - index,
      queue: { accepted: index + 1 },
    }));
    const recorded = await openLetters({}, { 'GET /api/runs/with-accepted': { body: ready } });
    await openBuild(userEvent.setup());

    expect(await screen.findByLabelText(/№19 /)).toBeInTheDocument();
    expect(screen.getAllByRole('checkbox', { name: /^№\d+ · / })).toHaveLength(12);
    expect(recorded.calls.some((call: Call) => call.path.startsWith('/api/runs?'))).toBe(false);
  });
});

describe('очередь писем', () => {
  it('текст письма виден целиком, а не в виде сводки', async () => {
    await openLetters();

    // Смысл экрана в том, что спорное решение видит человек: пересказ
    // письма вместо письма этот смысл отменяет.
    expect(screen.getByText(/Best regards/)).toBeInTheDocument();
    expect(screen.getByText(/Good afternoon to you/)).toBeInTheDocument();
  });

  it('ненастоящий транспорт называет себя до нажатия', async () => {
    await openLetters();

    // Письмо, помеченное отправленным и никуда не ушедшее, выглядит
    // как работа — и это самая дорогая ложь на экране.
    expect(screen.getByText('Наружу письмо не уйдёт')).toBeInTheDocument();
  });

  it('предпросмотр говорит о почте фактом, словами плитки, а не обещанием', async () => {
    await openLetters();

    // До 08.10.2026 здесь стояло «Отправка заработает после подключения на
    // рабочем сервере» — неправда на рабочем сервере с выключенной почтой.
    const alert = screen.getByText('Наружу письмо не уйдёт').closest('[role="alert"]')!;
    expect(alert).toHaveTextContent(
      'Проверочная почта: письма собираются и правятся, но наружу не уходят. ' +
        '«Отправить» пометит письмо отправленным, но адресат его не получит.',
    );
    expect(screen.queryByText(/рабочем сервере/)).toBeNull();
  });

  it('не собравшаяся почта — не «проверочная», и «пометит отправленным» не сказано', async () => {
    // Такая отправка отказывает, и письмо остаётся в очереди.
    await openLetters({
      transport: { name: '—', real: false, problem: 'OUTREACH_SENDGRID_API_KEY не задан' },
    });

    const alert = screen.getByText('Наружу письмо не уйдёт').closest('[role="alert"]')!;
    expect(alert).toHaveTextContent(
      'Почта не подключилась: письма собираются и правятся, но наружу не уходят.',
    );
    expect(alert).not.toHaveTextContent(/пометит|Проверочная/);
  });

  it('настоящая почта — в предпросмотре о ней ни слова', async () => {
    await openLetters({ transport: { name: 'sendgrid', real: true, problem: null } });

    expect(screen.queryByText('Наружу письмо не уйдёт')).toBeNull();
    expect(screen.queryByText(/наружу не уходят/)).toBeNull();
  });

  it('незаполненная обязательная настройка блокирует кнопку', async () => {
    await openLetters({ blocked_by: ['OUTREACH_SENDER_NAME'] });

    // Наверху — почему так, у кнопки — почему она не нажимается. Разными
    // словами: два одинаковых предупреждения на экране читаются как сбой.
    // Имя настройки в окружении человеку на экране ничего не говорит.
    expect(screen.getByText(/Не задано: имя отправителя/)).toBeInTheDocument();
    expect(screen.queryByText(/OUTREACH_SENDER_NAME/)).not.toBeInTheDocument();
    expect(screen.getByText(/Кнопка не нажимается/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Отправить' })).toBeDisabled();
  });

  it('незаданное имя отправителя в письме — тихая пометка, а не крик', async () => {
    await openLetters({
      blocked_by: ['OUTREACH_SENDER_NAME'],
      letters: [{ ...LETTER, body: 'Best regards,\n«ИМЯ ОТПРАВИТЕЛЯ НЕ ЗАДАНО»' }],
    });

    expect(screen.getByText(/\[имя отправителя\]/)).toBeInTheDocument();
    expect(screen.queryByText(/НЕ ЗАДАНО/)).not.toBeInTheDocument();
    expect(screen.getByText(/подставится при подключении почты/)).toBeInTheDocument();
  });

  it('отличие вне коридора объясняется словами, а не только цветом', async () => {
    await openLetters();
    const user = userEvent.setup();

    await user.click(screen.getByText('city-news.example.test'));

    expect(screen.getByText(/ниже коридора 15–25%/)).toBeInTheDocument();
  });

  it('отправка уходит по одному письму', async () => {
    const recorded = await openLetters(
      { blocked_by: [] },
      {
        'POST /api/letters/7/send': {
          body: { id: 7, sender_email: 'outreach1@mail-alpha.example.test', real: false },
        },
      },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Отправить' }));

    await screen.findByText(/наружу НЕ ушло/);
    const posts = recorded.calls.filter((call: Call) => call.method === 'POST');
    expect(posts).toHaveLength(1);
    expect(posts[0]?.path).toBe('/api/letters/7/send');
  });

  it('после «Отправить» следующее письмо само не открывается — второй щелчок некуда', async () => {
    // Боевой прогон 06.10: после отправки на месте кнопки оказывалось письмо
    // другому донору, и двойной щелчок отправил бы и его.
    let sent = false;
    const recorded = await openLetters(
      { blocked_by: [] },
      {
        'GET /api/letters': () => ({
          body: {
            ...VIEW,
            blocked_by: [],
            letters: sent ? [OFF_CORRIDOR] : [LETTER, OFF_CORRIDOR],
          },
        }),
        'POST /api/letters/7/send': () => {
          sent = true;
          return { body: { id: 7, sender_email: 'outreach1@mail-alpha.example.test', real: true } };
        },
      },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Отправить' }));

    expect(await screen.findByText('Письмо ушло')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Отправить' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Открыть следующее' }));
    expect(await screen.findByRole('button', { name: 'Отправить' })).toBeInTheDocument();
    expect(recorded.calls.filter((call: Call) => call.method === 'POST')).toHaveLength(1);
  });

  it('правка отправляет новый текст и показывает пересчитанный процент', async () => {
    const recorded = await openLetters(
      {},
      {
        'PATCH /api/letters/7': { body: { ...LETTER, uniqueness: 0.22 } },
      },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Поправить' }));
    const field = screen.getByLabelText('Текст письма');
    await user.clear(field);
    await user.type(field, 'Другое письмо целиком');
    await user.click(screen.getByRole('button', { name: 'Сохранить' }));

    await screen.findByText(/отличие от шаблона — 22%/);
    const patch = recorded.calls.find((call: Call) => call.method === 'PATCH');
    expect(patch?.path).toBe('/api/letters/7');
  });

  it('пустая очередь объясняет, где кончились доноры', async () => {
    await openLetters({
      letters: [],
      funnel: { подходящих: 12, 'с адресом': 0, 'ещё не писали': 0 },
    });

    // Пустая очередь при «всем написали» и при «ни у кого нет адреса»
    // выглядит одинаково, а действия из них следуют разные.
    expect(screen.getByText('Очередь пуста')).toBeInTheDocument();
    const steps = screen.getByRole('list', { name: 'Где кончились адресаты' });
    expect(
      within(steps)
        .getAllByRole('listitem')
        .map((step) => step.textContent),
    ).toEqual(['подходящих 12', 'с адресом 0', 'ещё не писали 0']);
    expect(
      screen.getByText(
        'Кончились на ступени «с адресом»: пора добрать контакты — экран «Формы» и карточка донора.',
      ),
    ).toBeInTheDocument();
  });

  it('адресаты есть, а очередь не собрана — так и сказано, без «кончились»', async () => {
    await openLetters({
      letters: [],
      funnel: { подходящих: 12, 'с адресом': 9, 'ещё не писали': 4 },
    });

    expect(screen.getByText('Адресаты есть — очередь ещё не собрана.')).toBeInTheDocument();
    expect(screen.queryByText(/Кончились на ступени/)).not.toBeInTheDocument();
  });

  it('пока в очереди есть письма, сборка свёрнута в строку', async () => {
    await openLetters();
    const user = userEvent.setup();
    const toggle = screen.getByRole('button', { name: 'Сборка очереди' });

    // Работа здесь — читать и отправлять собранное; собирают раз в несколько дней.
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('button', { name: 'Собрать очередь' })).not.toBeInTheDocument();
    expect(screen.getByText('кампания, прогоны, текст первого письма')).toBeInTheDocument();

    await user.click(toggle);

    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(await screen.findByRole('button', { name: 'Собрать очередь' })).toBeInTheDocument();
  });

  it('у пустой очереди сборка раскрыта, и сворачивать её нечем', async () => {
    await openLetters({ letters: [] });

    // Собрать — следующее, что здесь делают; строка «Сборка очереди» стоила бы 40 px.
    expect(screen.getByRole('button', { name: 'Собрать очередь' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Сборка очереди' })).not.toBeInTheDocument();
  });

  it('без права на отправку очередь видна, а кнопки нет', async () => {
    await openLetters({}, {}, OPERATOR);

    // Донор виден дважды и это норма: строка очереди и заголовок письма.
    expect(screen.getAllByText('digest-weekly.example.test')).toHaveLength(2);
    expect(screen.getByRole('button', { name: 'Отправить' })).toBeDisabled();
    expect(screen.getByText(/отдельное право/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Собрать очередь' })).not.toBeInTheDocument();
  });

  it('коридор берётся с сервера, а не из числа на фронте', async () => {
    await openLetters({ corridor: { min: 0.1, max: 0.4 } });

    // Вне коридора — значком в шапке очереди, с коридором сервера (09.10.2026).
    expect(screen.getByText(/вне коридора \d+ · коридор 10–40%/)).toBeInTheDocument();
  });
});

describe('текст первого письма', () => {
  it('нетронутый текст не уходит на сервер', async () => {
    const recorded = await openLetters(
      {},
      { 'POST /api/letters/build': { body: { job_id: 'j' } } },
    );
    const user = userEvent.setup();
    await openBuild(user);

    await user.type(screen.getByLabelText('Кампания'), 'Май');
    await user.click(await screen.findByLabelText(/№18/));
    await user.click(screen.getByRole('button', { name: 'Собрать очередь' }));

    // Иначе одноимённая рассылка упиралась бы в «у неё уже свой текст».
    const call = recorded.calls.find((one: Call) => one.path === '/api/letters/build');
    expect(call?.body).not.toHaveProperty('letter');
  });

  it('поправленная зона уходит вместе с рассылкой', async () => {
    const recorded = await openLetters(
      {},
      { 'POST /api/letters/build': { body: { job_id: 'j' } } },
    );
    const user = userEvent.setup();
    await openBuild(user);

    // Текст — в окне (замечание 09.10.2026): правка остаётся и после «Готово».
    expect(screen.queryByRole('dialog', { name: 'Текст первого письма' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Текст первого письма' }));
    const dialog = await screen.findByRole('dialog', { name: 'Текст первого письма' });

    const terms = within(dialog).getByLabelText('Условия');
    await user.clear(terms);
    await user.type(terms, 'We pay within 48 hours.');
    await user.click(within(dialog).getByRole('button', { name: 'Готово' }));
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: 'Текст первого письма' })).toBeNull(),
    );
    expect(screen.getByText('поправлен')).toBeInTheDocument();

    await user.type(screen.getByLabelText('Кампания'), 'Май');
    await user.click(await screen.findByLabelText(/№18/));
    await user.click(screen.getByRole('button', { name: 'Собрать очередь' }));

    const call = recorded.calls.find((one: Call) => one.path === '/api/letters/build');
    expect(call?.body).toMatchObject({
      campaign: 'Май',
      letter: {
        subject: 'Guest article on {{host}}',
        zones: { terms: 'We pay within 48 hours.', greeting: 'Hi,' },
      },
    });
  });

  it('каждая зона говорит, что с ней сделает модель', async () => {
    await openLetters();
    const user = userEvent.setup();
    await openBuild(user);

    await user.click(screen.getByRole('button', { name: 'Текст первого письма' }));
    const dialog = await screen.findByRole('dialog', { name: 'Текст первого письма' });

    // Пометкой в строке подписи, а что она значит — один раз наверху окна (аудит 09.10.2026).
    expect(within(dialog).getAllByText('может переписать модель')).toHaveLength(2);
    expect(within(dialog).getAllByText('как есть')).toHaveLength(2);
    expect(within(dialog).getByText(/пишет заново под каждого донора/)).toBeInTheDocument();
    // Пометка — описание поля: её слышит и экранный диктор.
    expect(within(dialog).getByLabelText('Условия')).toHaveAccessibleDescription('как есть');
  });

  it('исходный текст возвращается одной кнопкой', async () => {
    await openLetters();
    const user = userEvent.setup();
    await openBuild(user);

    await user.click(screen.getByRole('button', { name: 'Текст первого письма' }));
    const dialog = await screen.findByRole('dialog', { name: 'Текст первого письма' });
    const reset = within(dialog).getByRole('button', { name: 'Вернуть исходный текст' });
    expect(reset).toBeDisabled();

    await user.type(within(dialog).getByLabelText('Условия'), ' Always.');
    expect(reset).toBeEnabled();
    await user.click(reset);

    expect(within(dialog).getByLabelText('Условия')).toHaveValue('We pay promptly.');
    expect(screen.getByText('по умолчанию')).toBeInTheDocument();
  });
});

describe('прогоны рассылки', () => {
  it('без выбранного прогона собрать нельзя', async () => {
    await openLetters();
    const user = userEvent.setup();
    await openBuild(user);

    await user.type(screen.getByLabelText('Кампания'), 'Май');

    // Рассылка — из принятых доноров выбранных прогонов, а не из всей базы.
    expect(screen.getByRole('button', { name: 'Собрать очередь' })).toBeDisabled();
    expect(await screen.findByLabelText(/№18.*принято 14/)).toBeInTheDocument();
  });
});

const OFFER = {
  ...LETTER,
  id: 21,
  host: 'brand.example.test',
  email: 'marketing@brand.example.test',
  campaign: 'Сентябрь',
  subject: 'Your placement on donor.example.test',
  body: 'Hello there,\n\nIt was your link on donor.example.test, anchored "best CRM".',
};

const OFFER_VIEW = {
  ...VIEW,
  stage: 'advertisers',
  letters: [OFFER],
  letter_default: {
    subject: 'Your placement on {{donor_host}}',
    zones: [
      { name: 'greeting', kind: 'rewrite', title: 'Приветствие', text: 'Hello there,' },
      {
        name: 'offer',
        kind: 'fixed',
        title: 'Кто мы',
        text: 'It was your link on {{donor_host}}, anchored "{{anchor}}", on {{page_url}}.',
      },
      {
        name: 'signature',
        kind: 'fixed',
        title: 'Подпись',
        text: 'Best regards,\n{{sender_name}}',
      },
    ],
  },
  funnel: {
    рекламодателей: 5,
    'со ссылкой': 5,
    'цена донора свежая': 0,
    'с адресом': 0,
    'вне стоп-листа': 0,
    'ещё не писали': 0,
  },
};

describe('этапы рассылки', () => {
  it('рекламодатели — своя очередь, и оффер не спутать с вопросом донору', async () => {
    const recorded = await openLetters(
      {},
      { 'GET /api/letters?stage=advertisers': { body: OFFER_VIEW } },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Рекламодателям' }));

    expect(await screen.findAllByText('brand.example.test')).not.toHaveLength(0);
    expect(screen.queryByText('digest-weekly.example.test')).not.toBeInTheDocument();
    expect(
      recorded.calls.some((call: Call) => call.path === '/api/letters?stage=advertisers'),
    ).toBe(true);
  });

  it('у рекламодателей нет прогонов: собрать можно без них, и этап уходит на сервер', async () => {
    const recorded = await openLetters(
      {},
      {
        'GET /api/letters?stage=advertisers': { body: OFFER_VIEW },
        'POST /api/letters/build': { body: { job_id: 'j' } },
      },
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole('radio', { name: 'Рекламодателям' }));
    await screen.findAllByText('brand.example.test');
    await openBuild(user);

    await user.type(screen.getByLabelText('Кампания'), 'Сентябрь');

    expect(screen.queryByText('Прогоны рассылки')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Собрать очередь' }));
    const call = recorded.calls.find((one: Call) => one.path === '/api/letters/build');
    expect(call?.body).toMatchObject({ campaign: 'Сентябрь', stage: 'advertisers' });
    expect(call?.body).not.toHaveProperty('run_ids');
  });

  it('пустая очередь рекламодателей называет ступень, на которой они кончились', async () => {
    await openLetters(
      {},
      { 'GET /api/letters?stage=advertisers': { body: { ...OFFER_VIEW, letters: [] } } },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Рекламодателям' }));

    expect(await screen.findByText('цена донора свежая 0')).toBeInTheDocument();
    expect(
      screen.getByText(/Кончились на ступени «цена донора свежая»: сначала нужны ответы доноров/),
    ).toBeInTheDocument();
    // Воронка накопительная: «с адресом 0» стоит после нуля на цене и про адреса
    // не говорит — совет искать контакты отправил бы платить за поиск впустую.
    expect(screen.queryByText(/искать контакты/)).not.toBeInTheDocument();
  });

  it('переключение этапа запоминается: вернувшись, человек продолжает там же', async () => {
    await openLetters({}, { 'GET /api/letters?stage=advertisers': { body: OFFER_VIEW } });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Рекламодателям' }));

    expect(localStorage.getItem('letters:stage')).toBe('advertisers');
  });

  it('выбранный этап помнится до следующего захода', async () => {
    localStorage.setItem('letters:stage', 'advertisers');

    const recorded = await openLetters(
      {},
      { 'GET /api/letters?stage=advertisers': { body: OFFER_VIEW } },
    );

    expect(await screen.findAllByText('brand.example.test')).not.toHaveLength(0);
    expect(recorded.calls.some((call: Call) => call.path === '/api/letters')).toBe(false);
  });
});

const NICHE_LETTER = {
  ...OFFER,
  id: 31,
  host: 'bookie.example.test',
  email: 'partners@bookie.example.test',
  campaign: 'Октябрь',
  subject: 'Sponsored articles on sports betting sites',
  body: 'Hello there,\n\nWe place articles with a link on sites that cover sports betting.',
};

const NICHE_VIEW = {
  ...OFFER_VIEW,
  audience: 'niche',
  letters: [NICHE_LETTER],
  letter_default: {
    subject: 'Sponsored articles on {{niche}} sites',
    zones: [
      { name: 'greeting', kind: 'rewrite', title: 'Приветствие', text: 'Hello there,' },
      {
        name: 'offer',
        kind: 'fixed',
        title: 'Кто мы',
        text: 'We place articles on sites that cover {{niche}}, such as {{example_host}}.',
      },
    ],
  },
  funnel: {
    'бизнесов ниши': 3,
    'ждут решения': 2,
    'решено «пишем»': 1,
    'из них с адресом': 0,
    'ещё не писали': 0,
  },
};

const NICHE_PATH = '/api/letters?stage=advertisers&audience=niche';

describe('бизнесы ниши', () => {
  it('своя очередь и свой текст: оффер бизнесу не спутать с оффером по ссылке', async () => {
    const recorded = await openLetters({}, { [`GET ${NICHE_PATH}`]: { body: NICHE_VIEW } });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Бизнесам ниши' }));

    expect(await screen.findAllByText('bookie.example.test')).not.toHaveLength(0);
    expect(recorded.calls.some((call: Call) => call.path === NICHE_PATH)).toBe(true);
    // Как устроен оффер бизнесу — в «i» у переключателя (слово владельца 10.11.2026).
    await user.click(screen.getByRole('button', { name: 'Пояснение к «Бизнесам ниши»' }));
    expect(await screen.findByText(/пример нашей площадки той же темы/)).toBeInTheDocument();
    await user.keyboard('{Escape}');
    expect(localStorage.getItem('letters:stage')).toBe('niche');
    await openBuild(user);
    await user.click(screen.getByRole('button', { name: 'Текст первого письма' }));
    // Текст письма — в окне (#253): его содержимое появляется не сразу.
    const dialog = await screen.findByRole('dialog', { name: 'Текст первого письма' });
    expect(
      within(dialog).getByText(/\{\{example_host\}\} — пример нашей площадки/),
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/пишет заново под каждый бизнес/)).toBeInTheDocument();
  });

  it('сборка уходит с аудиторией и без прогонов', async () => {
    const recorded = await openLetters(
      {},
      {
        [`GET ${NICHE_PATH}`]: { body: NICHE_VIEW },
        'POST /api/letters/build': { body: { job_id: 'j' } },
      },
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole('radio', { name: 'Бизнесам ниши' }));
    await screen.findAllByText('bookie.example.test');
    await openBuild(user);

    await user.type(screen.getByLabelText('Кампания'), 'Октябрь');
    await user.click(screen.getByRole('button', { name: 'Собрать очередь' }));

    const call = recorded.calls.find((one: Call) => one.path === '/api/letters/build');
    expect(call?.body).toMatchObject({ stage: 'advertisers', audience: 'niche' });
    expect(call?.body).not.toHaveProperty('run_ids');
  });

  it('пустая очередь называет ступень, на которой бизнесы кончились', async () => {
    await openLetters({}, { [`GET ${NICHE_PATH}`]: { body: { ...NICHE_VIEW, letters: [] } } });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Бизнесам ниши' }));

    expect(
      await screen.findByText(/Кончились на ступени «из них с адресом»: адрес ищется сам/),
    ).toBeInTheDocument();
    expect(screen.getByText('решено «пишем» 1')).toBeInTheDocument();
    // Без решения — не ступень: «пишем» им ещё могут сказать.
    expect(
      screen.getByText('Ждут решения 2 — «пишем» ставят на экране «Рекламодатели».'),
    ).toBeInTheDocument();
  });
});

const UNSIGNED_BODY = 'Good afternoon,\n\nBest regards,\n«ИМЯ ОТПРАВИТЕЛЯ НЕ ЗАДАНО»';

describe('незаданное — тихой пометкой везде', () => {
  it('в добивке громких меток нет, как и в первом письме', async () => {
    await openLetters({
      blocked_by: ['OUTREACH_SENDER_NAME'],
      letters: [
        {
          ...LETTER,
          body: UNSIGNED_BODY,
          followups: [{ ...LETTER.followups[0], body: 'Hi again,\n\n«ИМЯ ОТПРАВИТЕЛЯ НЕ ЗАДАНО»' }],
        },
      ],
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole('tab', { name: 'Добивка 1' }));

    expect(screen.getByText(/Hi again/)).toHaveTextContent('[имя отправителя]');
    expect(screen.queryByText(/НЕ ЗАДАН/)).not.toBeInTheDocument();
    expect(screen.getByText(/подставится при подключении почты/)).toBeInTheDocument();
  });

  it('в правке — пометка, а на сервер уходит громкая метка: по ней отправка откажет', async () => {
    const recorded = await openLetters(
      { letters: [{ ...LETTER, body: UNSIGNED_BODY }] },
      { 'PATCH /api/letters/7': { body: { ...LETTER, body: UNSIGNED_BODY } } },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Поправить' }));
    const field = screen.getByLabelText('Текст письма');
    expect(field).toHaveValue('Good afternoon,\n\nBest regards,\n[имя отправителя]');
    expect(screen.queryByDisplayValue(/НЕ ЗАДАН/)).not.toBeInTheDocument();

    await user.type(field, '{Control>}{Home}{/Control}Dear editor, ');
    await user.click(screen.getByRole('button', { name: 'Сохранить' }));

    await screen.findByText(/Сохранено/);
    const patch = recorded.calls.find((call: Call) => call.method === 'PATCH');
    expect(patch?.body).toMatchObject({
      body: 'Dear editor, Good afternoon,\n\nBest regards,\n«ИМЯ ОТПРАВИТЕЛЯ НЕ ЗАДАНО»',
    });
  });
});

describe('отличие вне коридора', () => {
  const ABOVE = {
    ...LETTER,
    id: 9,
    host: 'edge.example.test',
    uniqueness: 0.254,
    verdict: 'отличие 25,4% выше коридора 15–25%: переписано больше, чем просили',
  };

  it('с десятой, и коридор назван один раз', async () => {
    await openLetters({ letters: [ABOVE] });

    // Целыми процентами вышло бы «25% выше коридора 15–25%».
    expect(screen.getByText('отличие 25,4%')).toBeInTheDocument();
    const alert = screen.getByText('Отличие вне коридора').closest('[role="alert"]')!;
    expect(alert.textContent?.match(/15–25%/g)).toHaveLength(1);
  });
});

describe('смена этапа', () => {
  it('не убирает верх экрана: прежняя очередь стоит приглушённой, пока не придёт новая', async () => {
    await openLetters();
    // Ответ очереди рекламодателей держим, пока не отпустим: так видно,
    // что стоит на экране в промежутке.
    const answered = vi.mocked(globalThis.fetch).getMockImplementation()!;
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) => {
      // Держится только очередь: блоки вкладки («Исход неизвестен», «Доставка откладывается»)
      // спрашивают свои адреса с тем же `stage=advertisers` и отвечают как обычно.
      if (urlOf(input).endsWith('/letters?stage=advertisers')) {
        await gate;
        return new Response(JSON.stringify(OFFER_VIEW), {
          headers: { 'content-type': 'application/json' },
        });
      }
      return answered(input, init);
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Рекламодателям' }));

    expect(screen.getByRole('heading', { name: 'Письма' })).toBeInTheDocument();
    expect(screen.queryByLabelText('Загружаем очередь писем')).not.toBeInTheDocument();
    const queue = screen.getByText('city-news.example.test').closest('[aria-busy]');
    expect(queue).toHaveAttribute('data-stale', 'true');

    release();

    expect(await screen.findAllByText('brand.example.test')).not.toHaveLength(0);
    expect(screen.queryByText('city-news.example.test')).not.toBeInTheDocument();
    expect(document.querySelector('[data-stale]')).toBeNull();
  });
});

describe('выбранное письмо на виду', () => {
  /** Узкое окно: очередь и письмо — в одну колонку. Заглушку снимает
   *  `restoreAllMocks` после теста (`test/setup.ts`). */
  function narrowWindow() {
    vi.spyOn(window, 'matchMedia').mockImplementation((query: string) => ({
      matches: query.includes('max-width: 61.99em'),
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }));
  }

  it('на узком окне выбор письма прокручивает к нему', async () => {
    narrowWindow();
    const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView');
    await openLetters();
    const user = userEvent.setup();

    await user.click(screen.getByText('city-news.example.test'));

    await waitFor(() => expect(scrolled).toHaveBeenCalled());
    const target = scrolled.mock.contexts.at(-1) as HTMLElement;
    expect(within(target).getByText(/ниже коридора/)).toBeInTheDocument();
  });

  it('рядом с очередью письмо и так видно — прокрутки нет', async () => {
    const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView');
    await openLetters();
    const user = userEvent.setup();

    await user.click(screen.getByText('city-news.example.test'));

    expect(await screen.findByText(/ниже коридора/)).toBeInTheDocument();
    expect(scrolled).not.toHaveBeenCalled();
  });

  it('письмо выбирают и с клавиатуры', async () => {
    await openLetters();
    const user = userEvent.setup();

    const row = screen.getByText('city-news.example.test').closest('[role="button"]')!;
    (row as HTMLElement).focus();
    await user.keyboard('{Enter}');

    expect(await screen.findByText(/ниже коридора/)).toBeInTheDocument();
  });
});

describe('отказ транспорта словами', () => {
  it('имя переменной окружения на экран не попадает', async () => {
    await openLetters({
      transport: {
        name: '—',
        real: false,
        problem:
          'OUTREACH_SENDGRID_API_KEY не задан — боевой транспорт выбран, а ключа платформы нет. ' +
          'Письма никуда не уйдут',
      },
    });

    expect(screen.getByText(/^Ключ почтовой платформы не задан — боевой транспорт/)).toBeVisible();
    expect(screen.queryByText(/OUTREACH_/)).not.toBeInTheDocument();
  });

  it('и в отказе отправки тоже', async () => {
    await openLetters(
      {},
      {
        'POST /api/letters/7/send': {
          status: 409,
          body: {
            detail:
              'Адрес editor@x.test не в списке разрешённых получателей ' +
              '(OUTREACH_ALLOWED_RECIPIENTS). Пока список не пуст, боевая отправка идёт только на свои адреса',
          },
        },
      },
    );
    const user = userEvent.setup();

    await user.click(screen.getByRole('button', { name: 'Отправить' }));

    expect(await screen.findByText(/\(список разрешённых получателей\)/)).toBeInTheDocument();
    expect(screen.queryByText(/OUTREACH_/)).not.toBeInTheDocument();
  });
});

describe('почта словами', () => {
  /** Почта целиком: подпись, значок и пояснение — строкой фактов (09.10.2026). */
  function mailTileOnScreen(): HTMLElement {
    return screen.getByText('Почта').parentElement as HTMLElement;
  }

  it('настоящая почта — имя платформы, а не код транспорта', async () => {
    await openLetters({ transport: { name: 'sendgrid', real: true, problem: null } });

    const tile = mailTileOnScreen();
    expect(within(tile).getByText('SendGrid')).toBeInTheDocument();
    expect(within(tile).getByText('письма уходят')).toBeInTheDocument();
    expect(within(tile).queryByText('sendgrid')).not.toBeInTheDocument();
  });

  it('нулевой транспорт — проверочная почта, письма не уходят', async () => {
    await openLetters({ transport: { name: 'null', real: false, problem: null } });

    const tile = mailTileOnScreen();
    expect(within(tile).getByText('не подключена')).toBeInTheDocument();
    expect(within(tile).getByText('проверочная почта, письма не уходят')).toBeInTheDocument();
  });

  it('не собравшаяся настоящая почта проверочной не называется', async () => {
    await openLetters({
      transport: { name: '—', real: false, problem: 'OUTREACH_SENDGRID_API_KEY не задан' },
    });

    const tile = mailTileOnScreen();
    expect(within(tile).getByText('письма не уходят')).toBeInTheDocument();
    expect(within(tile).queryByText(/проверочная/)).not.toBeInTheDocument();
  });
});
