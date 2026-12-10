/**
 * Обзор: тревоги сторожа тишины и сводка.
 *
 * Тревога сторожа встаёт на главной, потому что поломка этого класса не
 * показывает себя нигде. А в тишине сторожа на экране нет вовсе
 * (замечание 25.09.2026): карточка «всё тихо» ничего не сообщала. Поэтому
 * проверяется и то, что тревога видна, и то, что в тишине карточки нет,
 * хотя сторож спрошен.
 *
 * Сводка проверяется по тому, по чему решают: сколько ждёт человека
 * и куда ведёт каждая плитка, в каком состоянии почта и сколько
 * потрачено. Сами числа считает сервер — здесь проверяется, что экран
 * показывает их, а не свои.
 */

import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import type { Me, OverviewView } from '../api/types';
import { AppRoutes } from '../App';
import { ADMIN, OVERVIEW, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import type { Answer, Recorded } from '../test/server';
import { serve } from '../test/server';

async function openOverview(
  alarms: unknown[] = [],
  overview: Answer = { body: OVERVIEW },
  me: Me = ADMIN,
): Promise<Recorded> {
  localStorage.setItem(TOKEN_KEY, 'пропуск');
  const recorded = serve({
    'GET /api/auth/me': { body: me },
    'GET /api/watchdog': { body: { alarms } },
    'GET /api/overview': overview,
  });
  renderWith(<AppRoutes />, '/');
  // «Обзор» есть и в меню, и в заголовке карточки — ждём заголовок.
  await screen.findByRole('heading', { name: 'Обзор' });
  return recorded;
}

/** Сводка с упором юнитов: на ключе выбрано больше нашего — соседняя система на общем ключе. */
const ON_KEY = {
  ...OVERVIEW,
  ahrefs_binding: 'key',
  ahrefs_left: 39_000,
  ahrefs_left_of: 100_000,
};

/** Имя «i» у заголовка «Прогон и расход». */
const UNITS_HINT = 'Чьи числа у юнитов Ahrefs';

/** Плашка тревоги по её заголовку. */
async function alarmOf(title: string) {
  const alarm = (await screen.findByText(title)).closest<HTMLElement>('[role="alert"]');
  if (alarm === null) throw new Error(`Тревога «${title}» не плашкой`);
  return within(alarm);
}

/** Плитка сводки по её подписи — она же ссылка целиком. */
async function tile(title: string): Promise<HTMLElement> {
  const label = await screen.findByText(title);
  const link = label.closest('a');
  if (link === null) throw new Error(`Плитка «${title}» не ссылка`);
  return link;
}

describe('сторож тишины на обзоре', () => {
  it('тревога видна целиком, вместе с тем, что делать', async () => {
    await openOverview([
      {
        code: 'delivery-silence',
        title: 'Платформа молчит о доставке',
        detail: '12 писем отправлены больше 6 часов назад, и ни по одному не пришло события.',
      },
    ]);

    expect(await screen.findByText('Платформа молчит о доставке')).toBeInTheDocument();
    expect(screen.getByText(/ни по одному не пришло события/)).toBeInTheDocument();
  });

  it('у тревоги — метка, есть ли повод для беспокойства, и строка пометки сервера', async () => {
    // Слово Anthony 29.10.2026: тревога о доставке встревожила человека, хотя исход письма
    // пришёл бы сам. Метка — у заголовка, почему и что делать — словами сервера, как в Telegram.
    const worry =
      'Есть повод для беспокойства — ни одно письмо направления не получает статусов: проверить адрес вебхука и подпись в кабинете платформы.';
    const calm =
      'Повода для беспокойства нет — сервер получателя тянет: платформа повторяет доставку до 72 часов, и исход придёт сам.';
    await openOverview([
      {
        code: 'delivery-silence:donors',
        title: 'Платформа молчит о доставке — направление доноров',
        detail: '…',
        stage: 'donors',
        concern: { cause: true, words: worry },
      },
      {
        code: 'delivery-pending:advertisers',
        title: 'Письма без исхода доставки — направление рекламодателей',
        detail: '…',
        stage: 'advertisers',
        concern: { cause: false, words: calm },
      },
      { code: 'unmarked', title: 'Тревога без пометки', detail: '…', stage: null },
    ]);

    const silence = await alarmOf('Платформа молчит о доставке — направление доноров');
    expect(silence.getByText(worry)).toBeInTheDocument();
    expect(silence.getByText('есть повод').closest('.mantine-Badge-root')).toHaveStyle({
      '--badge-bg': 'var(--mantine-color-yellow-light)',
    });
    const unmarked = await alarmOf('Тревога без пометки');
    expect(unmarked.queryByText(/повод/)).not.toBeInTheDocument();

    // Слово Anthony 02.11.2026: без повода — тихой строкой, те же слова по нажатию.
    expect(
      screen.queryByText('Письма без исхода доставки — направление рекламодателей'),
    ).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Без повода для беспокойства · 1' }));
    const pending = await alarmOf('Письма без исхода доставки — направление рекламодателей');
    expect(pending.getByText(calm)).toBeInTheDocument();
    expect(pending.getByText('повода нет').closest('.mantine-Badge-root')).toHaveStyle({
      '--badge-bg': 'var(--mantine-color-green-light)',
    });
  });

  it('в полосе — заголовок и что делать, подробности — по «Подробнее» у места', async () => {
    // Разбор экранов 10.11.2026: тревога капа стояла над «Обзором» абзацем в 62 слова. Что
    // делать — на виду, остальное по нажатию; закрытое не отрисовано.
    const todo =
      'Есть повод для беспокойства — следующий прогон может не уложиться в остаток: поднять лимит ключа — в Ahrefs, если прогоны нужны до обнуления.';
    const detail =
      'Тревога: осталось 2 000 юнитов из 50 000 — выбрано 96%, обнуление ключа 21 ноября. Упирается в лимит ключа — он общий с соседней системой';
    await openOverview([
      {
        code: 'ahrefs-key-95',
        title: 'Кап Ahrefs выбран на 95% и больше',
        detail,
        stage: null,
        concern: { cause: true, words: todo },
      },
    ]);

    const alarm = await alarmOf('Кап Ahrefs выбран на 95% и больше');
    expect(alarm.getByText(todo)).toBeInTheDocument();
    const more = alarm.getByRole('button', { name: 'Подробнее' });
    expect(more).toHaveAttribute('aria-expanded', 'false');
    expect(alarm.queryByText(detail)).not.toBeInTheDocument();

    await userEvent.click(more);

    expect(more).toHaveAttribute('aria-expanded', 'true');
    expect(alarm.getByText(detail)).toBeInTheDocument();
  });

  it('тревоги только без повода — красных полос нет, тихая строка одна', async () => {
    await openOverview([
      {
        code: 'key-80',
        title: 'Кап выбран на 80 % и больше',
        detail: '…',
        stage: null,
        concern: { cause: false, words: 'Повода для беспокойства нет — остаток ещё есть.' },
      },
    ]);

    expect(
      await screen.findByRole('button', { name: 'Без повода для беспокойства · 1' }),
    ).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it.each([
    ['без права «Продажи» тревоги о почте продаж нет — даже присланной сервером', false],
    ['с правом «Продажи» тревога о почте продаж на месте', true],
  ])('%s', async (_, sales) => {
    // Решение Anthony 10.10.2026 (П2б): сервер без права тревог о почте продаж не считает, а
    // экран не показывает их и сам; общая тревога (`stage: null`) видна всем.
    const permissions = ADMIN.permissions.filter((one) => sales || one !== 'sales');
    const alarms = [
      { code: 'delivery-silence', title: 'Платформа молчит о доставке', detail: '…', stage: null },
      { code: 'all-paused:sales', title: 'Все ящики продаж на паузе', detail: '…', stage: 'sales' },
    ];
    await openOverview(alarms, { body: OVERVIEW }, { ...ADMIN, permissions });

    expect(await screen.findByText('Платформа молчит о доставке')).toBeInTheDocument();
    expect(screen.queryByText('Все ящики продаж на паузе') !== null).toBe(sales);
  });

  it('в тишине сторожа на экране нет, но спрошен он всё равно', async () => {
    const recorded = await openOverview([]);

    // Сводка отрисована — значит, ответ сторожа тоже успел прийти.
    await screen.findByText('Рассмотреть домены');
    expect(recorded.calls.some((call) => call.path === '/api/watchdog')).toBe(true);
    expect(screen.queryByText('Сторож тишины')).not.toBeInTheDocument();
    expect(screen.queryByText(/Тихо и правильно/)).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});

describe('сводка на главной', () => {
  it('работа для человека — плитками, и каждая ведёт туда, где её делают', async () => {
    await openOverview();

    const review = await tile('Рассмотреть домены');
    expect(review).toHaveAttribute('href', '/runs/18/review');
    expect(within(review).getByText('400')).toBeInTheDocument();
    expect(within(review).getByText('в очереди №18')).toBeInTheDocument();

    // В тот же фильтр, которым плитка посчитана, а не во весь список.
    // Цену разбирают у доноров, лид — у рекламодателей: плитка ведёт в диалоги своей части.
    expect(await tile('Разобрать цены')).toHaveAttribute(
      'href',
      '/threads?stage=donors&state=needs_review',
    );
    expect(await tile('Лиды рекламодателей')).toHaveAttribute(
      'href',
      '/threads?stage=advertisers&state=lead',
    );
    expect(await tile('Заполнить формы')).toHaveAttribute('href', '/forms');
    expect(await tile('Кандидаты в рекламодатели')).toHaveAttribute(
      'href',
      '/advertisers?view=review',
    );
  });

  it('кандидаты в рекламодатели — числом меню, и бизнесы ниши в нём названы', async () => {
    // Проверка прода 10.10.2026: у «Рекламодателей» стояли одни спорные, а бизнесы ниши,
    // ждущие «пишем / не пишем» на том же экране, не считались нигде.
    await openOverview([], {
      body: { ...OVERVIEW, waiting: { ...OVERVIEW.waiting, advertisers: 40, niche: 30 } },
    });

    const advertisers = await tile('Кандидаты в рекламодатели');
    expect(within(advertisers).getByText('40')).toBeInTheDocument();
    expect(within(advertisers).getByText('спорных 10 · бизнесов ниши 30')).toBeInTheDocument();
  });

  it('формы рекламодателей — в числе «Заполнить формы» и названы', async () => {
    // Сверка ТЗ 11.10.2026: у «Форм» вкладка рекламодателей, и число её ждущих — в той же
    // плитке; донорская часть сходится с «и N с формой» в воронке доноров.
    await openOverview([], {
      body: { ...OVERVIEW, waiting: { ...OVERVIEW.waiting, forms: 99, advertiser_forms: 2 } },
    });

    const forms = await tile('Заполнить формы');
    expect(within(forms).getByText('99')).toBeInTheDocument();
    expect(within(forms).getByText('доноров 97 · рекламодателей 2')).toBeInTheDocument();
  });

  it('доноры с адресом — ссылкой на тот же фильтр списка доноров', async () => {
    await openOverview();

    expect(await tile('С адресом')).toHaveAttribute('href', '/donors?has_contact=true');
  });

  it('пустая очередь говорит, что пусто, а рассмотрение ведёт к прогонам', async () => {
    const quiet: OverviewView = {
      ...OVERVIEW,
      waiting: {
        review: 0,
        review_runs: [],
        prices: 0,
        leads: 0,
        forms: 0,
        advertisers: 0,
        niche: 0,
      },
    };
    await openOverview([], { body: quiet });

    const review = await tile('Рассмотреть домены');
    expect(review).toHaveAttribute('href', '/run');
    expect(within(review).getByText('очереди разобраны')).toBeInTheDocument();
    expect(screen.getByText('все ответы разобраны')).toBeInTheDocument();
  });

  it('несколько очередей названы по номерам, новые первыми', async () => {
    await openOverview([], {
      body: { ...OVERVIEW, waiting: { ...OVERVIEW.waiting, review_runs: [24, 21, 18, 17] } },
    });

    const review = await tile('Рассмотреть домены');
    expect(review).toHaveAttribute('href', '/runs/24/review');
    expect(within(review).getByText('в очередях №24, №21, №18 и ещё 1')).toBeInTheDocument();
  });

  it('почта не подключена — сказано спокойно и как есть, а не обещанием', async () => {
    await openOverview();

    expect(await screen.findByText('почта не подключена')).toBeInTheDocument();
    // Словами плитки «Почта» на экране писем. «Подключается на рабочем сервере»
    // стояло до 08.10.2026 и было ложью на рабочем сервере с выключенной почтой.
    expect(
      screen.getByText('Проверочная почта: письма собираются и правятся, но наружу не уходят.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/рабочем сервере/)).toBeNull();
  });

  it('настоящая почта не собралась — не «проверочная»', async () => {
    await openOverview([], {
      body: { ...OVERVIEW, transport: { name: '—', real: false, problem: 'ключа нет' } },
    });

    expect(await screen.findByText('почта не подключена')).toBeInTheDocument();
    expect(
      screen.getByText('Почта не подключилась: письма собираются и правятся, но наружу не уходят.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Проверочная почта/)).toBeNull();
  });

  it('последний прогон — своими числами, без второго «Рассмотреть»', async () => {
    await openOverview();

    expect(await screen.findByText('Прогон №18')).toBeInTheDocument();
    expect(
      screen.getByText(/ключей 100 · доменов 500 · потрачено 17 000 юн\./),
    ).toBeInTheDocument();
    // Очередь этого прогона уже в «Ждут человека»: второе «Рассмотреть»
    // на том же экране читалось бы как сбой. Ссылка такая ровно одна — плитка.
    expect(screen.getAllByRole('link', { name: /^Рассмотреть/ })).toHaveLength(1);
  });

  it('наш расход — своим числом, остаток — у того, во что упрёмся, и полоса — его же', async () => {
    // Проверка прода 10.11.2026: «потрачено N из капа» читалось остатком «кап минус N», а на
    // «Расходе» осталось меньше — ключ общий с соседней системой. Числа выдуманные.
    await openOverview([], { body: ON_KEY });

    // Период — цикл ключа (16.10.2026), выдача — с первого числа.
    // Строка — из частей (число — жирным): ищется по началу, сверяется целиком.
    expect(await screen.findByText(/^Юниты Ahrefs — потрачено нами/)).toHaveTextContent(
      /^Юниты Ahrefs — потрачено нами за цикл ключа, с 21 октября: 40 000$/,
    );
    expect(screen.getByText(/^На ключе осталось/)).toHaveTextContent(
      /^На ключе осталось 39 000 из 100 000$/,
    );
    // Полоса — те же два числа: выбрано на ключе 61 000 из 100 000, а не наши 40 000.
    const meter = screen.getByRole('progressbar', { name: 'Выбрано на ключе Ahrefs' });
    expect(meter).toHaveAttribute('aria-valuenow', '61');
    expect(screen.queryByText(/40 000 из/)).toBeNull();
  });

  it.each([
    ['cap', 'По нашему капу осталось 3 000 из 15 000', 'Выбрано от нашего капа Ahrefs', '80'],
    [
      'workspace',
      'В пространстве Ahrefs осталось 20 000 из 500 000',
      'Выбрано в пространстве Ahrefs',
      '96',
    ],
  ] as const)(
    'упор «%s» назван своими словами и своими числами',
    async (binding, said, name, at) => {
      const [left, of] = binding === 'cap' ? [3_000, 15_000] : [20_000, 500_000];
      await openOverview([], {
        body: { ...ON_KEY, ahrefs_binding: binding, ahrefs_left: left, ahrefs_left_of: of },
      });

      expect(await screen.findByText(/осталось$/)).toHaveTextContent(said);
      expect(screen.getByRole('progressbar', { name })).toHaveAttribute('aria-valuenow', at);
    },
  );

  it('чьи числа у юнитов — в «i» у заголовка: наш журнал, счётчик ключа и общий ключ', async () => {
    // Разбор экранов 10.11.2026: строкой под полосой пояснение стояло на каждом заходе.
    await openOverview([], { body: ON_KEY });
    await screen.findByRole('progressbar', { name: 'Выбрано на ключе Ahrefs' });
    expect(screen.queryByText(/соседней системой/)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: UNITS_HINT }));

    const said = await screen.findByRole('dialog', { name: UNITS_HINT });
    expect(said).toHaveTextContent('«Потрачено нами» — по нашему журналу расхода');
    expect(said).toHaveTextContent(
      '«На ключе осталось» — по счётчику самого ключа у Ahrefs, из его последнего ответа. Ключ общий с соседней системой',
    );
    expect(said).toHaveTextContent('Полоса — сколько там выбрано.');
    expect(within(said).getByRole('link', { name: 'расхода' })).toHaveAttribute('href', '/usage');
  });

  it('без права «Расход» пояснение то же, а ссылки нет: вести некуда', async () => {
    const permissions = ADMIN.permissions.filter((one) => one !== 'usage');
    await openOverview([], { body: ON_KEY }, { ...ADMIN, permissions });

    await userEvent.click(await screen.findByRole('button', { name: UNITS_HINT }));

    const said = await screen.findByRole('dialog', { name: UNITS_HINT });
    expect(said).toHaveTextContent('Ключ общий с соседней системой');
    expect(within(said).queryByRole('link')).toBeNull();
  });

  it('кап неизвестен — своей строкой, без остатка и полосы', async () => {
    await openOverview([], {
      body: { ...OVERVIEW, ahrefs_cap: null, ahrefs_binding: null, ahrefs_left: null },
    });

    expect(
      await screen.findByText('Кап неизвестен: остаток считать не от чего'),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Юниты Ahrefs — потрачено нами/)).toHaveTextContent(
      /с 21 октября: 40 000$/,
    );
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument();
    expect(screen.queryByText(/осталось/)).toBeNull();
  });

  it.each([
    // Поля упора появились 11.11.2026: сервер старше экрана их не шлёт.
    ['полей упора в ответе нет', OVERVIEW],
    ['упор назван словом, которого экран не знает', { ...ON_KEY, ahrefs_binding: 'ceiling' }],
  ])('%s — наш расход без остатка и полосы, а не «undefined осталось»', async (_, body) => {
    await openOverview([], { body });

    expect(await screen.findByText(/потрачено нами за цикл ключа/)).toBeInTheDocument();
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument();
    expect(screen.queryByText(/осталось/)).toBeNull();
    expect(screen.queryByText(/Кап неизвестен/)).toBeNull();
  });

  it('отказ сервера показан целиком, а не пустой главной', async () => {
    await openOverview([], {
      status: 503,
      body: { detail: 'База недоступна — повторите через минуту' },
    });

    expect(await screen.findByText('Сводка не загрузилась')).toBeInTheDocument();
    expect(screen.getByText('База недоступна — повторите через минуту')).toBeInTheDocument();
  });
});
