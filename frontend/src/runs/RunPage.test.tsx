/**
 * Экран прогона: кнопка, которая не нажимается без сметы.
 *
 * Это единственный экран, где человек тратит деньги, и проверяется здесь
 * ровно то, ради чего он такой: нельзя запустить, не увидев цену, и нельзя
 * запустить, если цена не помещается в остаток.
 */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import { countryTitle } from '../api/labels';
import { notify } from '../notices';
import { FITS, history, openRun } from '../test/runFixtures';

const QUEUED = {
  id: 7,
  status: 'queued',
  country: 'us',
  keywords: 2,
  estimated_units: null,
  actual_units: null,
  estimate_error: null,
  stats: null,
  started_at: '2026-09-21T10:00:00Z',
  alive_at: '2026-09-21T10:00:00Z',
  hosts: null,
  reviewed: 0,
  disagreements: 0,
  queue: {},
  reason: null,
};

/** Причина, как её отдаёт сервер: без имени класса — его убирает сервер,
 *  и из записей до 25.09.2026 тоже. */
const STOP_REASON =
  'остановлен разбором: задача упала: Прогон обойдётся в 4000 юнитов, доступно 3000. ' +
  'Новых доменов 50 из 60; сократите список ключей или поднимите кап., продолжений 2 из 2, ' +
  'молчание 1000 с';

const STOPPED = {
  ...QUEUED,
  id: 6,
  status: 'stopped',
  estimated_units: 300,
  actual_units: 120,
  estimate_error: -0.6,
  hosts: 42,
  stats: { причина: 'сырой текст из базы — экран его не показывает' },
  reason: STOP_REASON,
};

/** Прогоны с номерами от `from` вниз — законченные, без причин. */
function finished(from: number, count: number) {
  return Array.from({ length: count }, (_, index) => ({
    ...QUEUED,
    id: from - index,
    status: 'done',
  }));
}

/** Поле тем: у Mantine `TagsInput` подпись носят два поля — видимое
 *  и скрытое, — и поиск по подписи находит оба. Берём то, в которое
 *  человек печатает. */
async function topicsField(): Promise<HTMLElement> {
  const fields = await screen.findAllByLabelText('Про что');
  const visible = fields.find((node) => node.getAttribute('data-type') === 'visible');
  if (visible === undefined) {
    // Падаем вслух: молчаливый выбор «первого попавшегося» однажды
    // подсунет скрытое поле, и тест станет зелёным про другое.
    throw new Error(`Видимое поле тем не найдено, полей с такой подписью: ${fields.length}`);
  }
  return visible;
}

const POOL = {
  keywords: ['best betting sites south africa', 'top bookmakers sa'],
  languages: ['English'],
  asked: 9,
  received: 6,
  rejected: 0,
  near_duplicates: 1,
  refusals: [],
  tokens: 1313,
  model: 'gpt-5',
};

describe('сборка ключей моделью', () => {
  it('фразы падают в то же поле, а не уходят в прогон', async () => {
    // Ключи по требованиям приносит оператор, и поле остаётся главным:
    // собранное он видит и правит до сметы.
    const recorded = await openRun({
      'GET /api/keywords/presets': { body: ['guides', 'media', 'reviews', 'wide'] },
      'GET /api/keywords/languages?country=us': { body: ['English'] },
      'POST /api/keywords': { body: POOL },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    await user.type(await topicsField(), 'ставки{enter}');
    await user.click(screen.getByRole('button', { name: 'Собрать' }));

    await waitFor(() =>
      expect(screen.getByLabelText('Ключевые слова')).toHaveValue(
        'best betting sites south africa\ntop bookmakers sa',
      ),
    );
    // Сборка ничего платного не трогает: ни сметы, ни запуска.
    expect(recorded.calls.some((call) => call.path === '/api/runs/estimate')).toBe(false);
    expect(screen.getByRole('button', { name: /Запустить/ })).toBeDisabled();
  });

  it('темы доезжают списком, а языки экран не шлёт — их выводит рынок', async () => {
    const recorded = await openRun({
      'GET /api/keywords/presets': { body: ['reviews', 'wide'] },
      'GET /api/keywords/languages?country=us': { body: ['English', 'French'] },
      'POST /api/keywords': { body: POOL },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    await user.type(await topicsField(), 'ставки{enter}кроссовки{enter}');
    await user.click(screen.getByRole('button', { name: 'Собрать' }));

    await waitFor(() =>
      expect(recorded.calls.some((call) => call.path === '/api/keywords')).toBe(true),
    );
    const call = recorded.calls.find((item) => item.path === '/api/keywords');
    expect(call?.body).toMatchObject({ topics: ['ставки', 'кроссовки'], country: 'us' });
    // Язык экран не выбирает и не шлёт: его задаёт рынок.
    expect(call?.body).not.toHaveProperty('language');
    // И показывает до сборки, на чём соберётся, — на двух языках пул дороже вдвое.
    // Словами экрана, а не так, как язык называет сервер для модели.
    expect(screen.getByText('Языки рынка: английский, французский')).toBeInTheDocument();
    expect(screen.queryByText(/English/)).not.toBeInTheDocument();
  });

  it('неполный пул из-за отказов модели назван вслух', async () => {
    // Пул, собранный наполовину из-за отказов, внешне неотличим от пула,
    // который модель честно не набрала.
    await openRun({
      'GET /api/keywords/presets': { body: ['reviews'] },
      'GET /api/keywords/languages?country=us': { body: ['English'] },
      'POST /api/keywords': {
        body: { ...POOL, refusals: ['модель, отказ (чинить): HTTP 401: ключ не принят'] },
      },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    await user.click(screen.getByRole('button', { name: 'Собрать' }));

    expect(await screen.findByText(/отказала 1 раз/)).toBeInTheDocument();
  });
});

describe('прогон', () => {
  it('без сметы запускать нечего', async () => {
    await openRun();

    expect(screen.getByRole('button', { name: /Запустить/ })).toBeDisabled();
  });

  it('смета показывает, во что обойдётся, и открывает запуск', async () => {
    const recorded = await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));

    expect(await screen.findByText('до 177')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Запустить/ })).toBeEnabled();
    // Смета — отдельный запрос, который ничего не тратит.
    expect(recorded.calls.some((call) => call.path === '/api/runs/estimate')).toBe(true);
  });

  it('свой потолок уходит на сервер вместе с ключами', async () => {
    const recorded = await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.type(screen.getByLabelText('Потолок юнитов'), '5000');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));

    await screen.findByText('до 177');
    const sent = recorded.calls.find((call) => call.path === '/api/runs/estimate');
    expect(sent?.body).toMatchObject({ cap: 5000 });
  });

  it('смета устаревает вместе со списком ключей', async () => {
    await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));
    await screen.findByText('до 177');

    await user.type(screen.getByLabelText('Ключевые слова'), '\nтретий ключ');

    expect(await screen.findByText('Смета устарела')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Запустить/ })).toBeDisabled();
  });

  it('удачная смета снимает свой прежний отказ, а чужие уведомления не трогает', async () => {
    // Проверка прода 10.10.2026: красный «Смета не посчиталась» висел рядом с новой
    // сметой и закрывал её текст — красные сами не гаснут, а удача их не снимала.
    let asked = 0;
    await openRun({
      'POST /api/runs/estimate': () =>
        (asked += 1) === 1
          ? { status: 503, body: { detail: 'Не удалось узнать остаток юнитов у Ahrefs' } }
          : { body: FITS },
    });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));
    expect(await screen.findByText('Смета не посчиталась')).toBeInTheDocument();
    act(() => {
      notify({ title: 'Письмо не ушло', message: 'отказ другого экрана', color: 'red' });
    });
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));

    expect(await screen.findByText('до 177')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Смета не посчиталась')).toBeNull());
    expect(screen.getByText('Письмо не ушло')).toBeInTheDocument();
  });

  it('прогон в очереди виден до первой траты', async () => {
    await openRun({ 'GET /api/runs?page=1': history([QUEUED]) });

    expect(await screen.findByText('в очереди')).toBeInTheDocument();
    // Смета и домены появятся позже — но сам прогон на экране уже есть.
    expect(screen.getByText('№7')).toBeInTheDocument();
  });

  it('очередь без воркера — это не работающий сервис', async () => {
    await openRun({ 'GET /api/runs?page=1': history([QUEUED], { workers: 0 }) });

    expect(await screen.findByText('Задачу некому взять')).toBeInTheDocument();
    // Словами человека: что не работает и кто запускает, — без команд для терминала
    // (проверка QA 10.10.2026: экран велел набрать `python -m backend.workers.reaper`).
    expect(screen.getByText(/служба, которая выполняет прогоны, сейчас не запущена/)).toBeVisible();
    expect(screen.getByText(/Сообщите администратору/)).toBeVisible();
    expect(screen.queryByText(/python -m/)).not.toBeInTheDocument();
  });

  it('пока воркер жив, про него ничего не говорят', async () => {
    await openRun({ 'GET /api/runs?page=1': history([QUEUED]) });
    await screen.findByText('в очереди');

    expect(screen.queryByText('Задачу некому взять')).not.toBeInTheDocument();
  });

  it('у остановленного прогона причина — за «!», целиком и по нажатию', async () => {
    // Замечание 25.09.2026: причина в три-пять строк раздувала колонку
    // состояния. В ячейке — значок, текст целиком — в поповере.
    await openRun({ 'GET /api/runs?page=1': history([STOPPED]) });
    const user = userEvent.setup();

    const hint = await screen.findByRole('button', { name: 'Почему остановлен' });
    expect(screen.getByText('42')).toBeInTheDocument();
    expect(screen.queryByText(/Прогон обойдётся/)).not.toBeInTheDocument();

    await user.click(hint);

    const told = await screen.findByRole('dialog', { name: 'Почему остановлен' });
    // «Остановлен» уже сказано заголовком — текст начинается с того, кто
    // и почему остановил, а не с повтора (аудит 25.09.2026).
    expect(told).toHaveTextContent(
      'Закрыт разбором зависших прогонов: ' + STOP_REASON.slice('остановлен разбором: '.length),
    );
    expect(told.textContent).not.toMatch(/остановлен разбором/);
    // Сырой текст из базы экран не берёт: причину готовит сервер.
    expect(screen.queryByText(/сырой текст/)).not.toBeInTheDocument();
  });

  it('«!» есть только там, где есть причина, — не спрятан, а не отрисован', async () => {
    await openRun({ 'GET /api/runs?page=1': history([STOPPED, { ...QUEUED, id: 5 }]) });

    await screen.findByText('№5');
    expect(screen.getAllByRole('button', { name: 'Почему остановлен', hidden: true })).toHaveLength(
      1,
    );
    expect(screen.queryAllByRole('button', { name: 'Что случилось', hidden: true })).toHaveLength(
      0,
    );
  });

  it('прерывавшийся, но продолженный прогон спрашивает «что случилось»', async () => {
    // Остановленный — отказ: «почему остановлен». Продолженный после сбоя —
    // не отказ, а повод посмотреть: имя и цвет у значка другие.
    const resumed = {
      ...QUEUED,
      id: 8,
      status: 'done',
      reason: 'продолжен после сбоя (1 раз): задача упала: техническая ошибка (ReadTimeout)',
    };
    await openRun({ 'GET /api/runs?page=1': history([resumed]) });
    const user = userEvent.setup();

    await user.click(await screen.findByRole('button', { name: 'Что случилось' }));

    expect(await screen.findByRole('dialog', { name: 'Что случилось' })).toHaveTextContent(
      'техническая ошибка (ReadTimeout)',
    );
  });

  it('Esc закрывает причину и возвращает фокус на «!»', async () => {
    await openRun({ 'GET /api/runs?page=1': history([STOPPED]) });
    const user = userEvent.setup();
    const hint = await screen.findByRole('button', { name: 'Почему остановлен' });

    await user.click(hint);
    await screen.findByRole('dialog', { name: 'Почему остановлен' });
    await user.keyboard('{Escape}');

    await waitFor(() => expect(hint).toHaveAttribute('aria-expanded', 'false'));
    expect(hint).toHaveFocus();
  });

  it('колонка «Вход» говорит словом, ключи это или конкуренты', async () => {
    const byKeys = { ...QUEUED, id: 7, status: 'done', keywords: 2 };
    const byRivals = {
      ...QUEUED,
      id: 8,
      status: 'done',
      keywords: 0,
      competitors: ['rival.example'],
    };
    await openRun({ 'GET /api/runs?page=1': history([byKeys, byRivals]) });

    expect(await screen.findByText('Вход')).toBeInTheDocument();
    expect(screen.getByText('ключа')).toBeInTheDocument();
    expect(screen.getByText('конкурент').closest('[title]')).toHaveAttribute(
      'title',
      'rival.example',
    );
  });

  it('исключённые доменом стоят рядом с числом доменов, а не вместо него', async () => {
    const gated = {
      ...STOPPED,
      id: 5,
      status: 'done',
      stats: { excluded: 12, excluded_by_reason: { 'в стоп-листе': 12 } },
      reason: null,
    };
    await openRun({ 'GET /api/runs?page=1': history([gated]) });

    expect(await screen.findByText('42')).toBeInTheDocument();
    expect(screen.getByText('исключено 12')).toBeInTheDocument();
  });

  it('запуск кладёт задачу в очередь, а не ждёт прогона', async () => {
    const recorded = await openRun({
      'POST /api/runs/estimate': { body: FITS },
      'POST /api/runs': {
        body: { run_id: 7, job_id: 'abc-123', note: 'Прогон встал в очередь.' },
      },
    });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));
    await screen.findByText('до 177');
    await user.click(screen.getByRole('button', { name: /Запустить/ }));

    await waitFor(() => {
      expect(screen.getByText('Прогон в очереди')).toBeInTheDocument();
    });
    // По пути мало: историю прогонов читает GET по тому же адресу.
    const launch = recorded.calls.find(
      (call) => call.path === '/api/runs' && call.method === 'POST',
    );
    expect(launch?.body).toEqual({
      keywords: ['ремонт', 'дизайн'],
      country: 'us',
      depth_pages: 1,
      serp_mode: 'live',
    });
  });

  it('показывает, как часто человек разошёлся с судьёй', async () => {
    // Доля расхождений — единственная проверка судьи, как расхождение
    // сметы и факта — проверка сметы. Считается при чтении: решают после.
    const judged = {
      ...STOPPED,
      id: 9,
      status: 'done',
      stats: { judge: { mode: 'shadow', would_cut: 26 } },
      reviewed: 4,
      disagreements: 1,
    };
    await openRun({ 'GET /api/runs?page=1': history([judged, QUEUED]) });

    expect(await screen.findByText('отрезал бы 26')).toBeInTheDocument();
    expect(screen.getByText(/расходится 1 из 4/)).toBeInTheDocument();
    // У выключенного судьи нуля нет — «выключен» и «никого не нашёл» разные новости.
    expect(screen.getByText('выключен')).toBeInTheDocument();
    expect(screen.getByText('человек не смотрел')).toBeInTheDocument();
    // Модель отвечала — метки о молчании нет.
    expect(screen.queryByText(/модель не ответила/)).not.toBeInTheDocument();
  });

  it('говорит, что модель не ответила судье, а не «отрезал бы 0»', async () => {
    // Один из прогонов, 24.09.2026: ключа модели на сервере не было, а таблица
    // показывала «отрезал бы 0» — как у судьи, который никого не нашёл.
    const silent = {
      ...STOPPED,
      id: 21,
      status: 'done',
      stats: {
        judge: {
          mode: 'shadow',
          would_cut: 0,
          unanswered: 44,
          unanswered_reason: 'модель, запрос (чинить): LLM_API_KEY не задан',
        },
      },
    };
    await openRun({ 'GET /api/runs?page=1': history([silent]) });

    const badge = await screen.findByText('модель не ответила: 44');
    expect(badge.closest('[title]')).toHaveAttribute(
      'title',
      'модель, запрос (чинить): LLM_API_KEY не задан',
    );
  });

  it('«судить нечем» и «модель не ответила» — каждый своей строкой, не в ряд с «расходится»', async () => {
    // Разведка 10.11.2026: в ряд — ~255 px в колонке ~190, второй заходил на «Рассмотрение».
    const blind = {
      ...QUEUED,
      id: 41,
      status: 'done',
      stats: { judge: { mode: 'shadow', would_cut: 7, no_text: 12, unanswered: 2 } },
      reviewed: 9,
    };
    await openRun({ 'GET /api/runs?page=1': history([blind]) });

    const agreed = (await screen.findByText(/расходится 0 из 9/)).closest('.mantine-Badge-root');
    for (const label of ['судить нечем: 12', 'модель не ответила: 2']) {
      // Значок — в своём блоке внутри ячейки, а не строчным соседом другого значка.
      const line = screen.getByText(label).closest('.mantine-Badge-root')!.parentElement!;
      expect(line.closest('td'), label).toContainElement(agreed as HTMLElement);
      expect(line, label).not.toContainElement(agreed as HTMLElement);
    }
  });

  it('ключи, выдачу по которым провайдер не отдал, — меткой, а не «ничего не нашлось»', async () => {
    // Выдача оплачена, а не пришла: провайдер не успел. Без метки прогон
    // выглядел прогоном по неудачным ключам.
    const short = {
      ...STOPPED,
      id: 30,
      status: 'done',
      keywords: 10,
      stats: { keywords_lost: ['ключ один', 'ключ два'], keywords_without_results: ['пусто'] },
      reason: null,
    };
    await openRun({ 'GET /api/runs?page=1': history([short, QUEUED]) });

    expect(await screen.findByText('без выдачи: 2 из 10')).toBeInTheDocument();
    // У прогона без потерь метки нет.
    expect(screen.getAllByText(/без выдачи/)).toHaveLength(1);
  });
});

describe('история прогонов по страницам', () => {
  // Замечание 25.09.2026: «пагинация, максимум 10 прогонов на странице».
  // Страницу считает сервер; экран спрашивает номер и показывает ответ.
  const PAGER = 'Страницы истории прогонов';

  it('десять прогонов — одна страница, и переключателя нет вовсе', async () => {
    await openRun({ 'GET /api/runs?page=1': history(finished(10, 10)) });

    await screen.findByText('№10');
    expect(screen.queryByRole('navigation', { name: PAGER, hidden: true })).not.toBeInTheDocument();
  });

  it('больше десяти — переключатель, и вторая страница спрашивается у сервера', async () => {
    const recorded = await openRun({
      'GET /api/runs?page=1': history(finished(12, 10), { total: 12 }),
      'GET /api/runs?page=2': history(finished(2, 2), { total: 12, page: 2 }),
    });
    const user = userEvent.setup();

    const pager = await screen.findByRole('navigation', { name: PAGER });
    await user.click(within(pager).getByRole('button', { name: 'Страница 2' }));

    expect(await screen.findByText('№1')).toBeInTheDocument();
    expect(screen.queryByText('№12')).not.toBeInTheDocument();
    expect(recorded.calls.some((call) => call.path === '/api/runs?page=2')).toBe(true);
    // Экран не режет список сам: на странице ровно то, что прислал сервер.
    expect(screen.getAllByRole('row')).toHaveLength(1 + 2);
  });

  it('номер страницы — в адресе: вторая по ссылке открывается второй', async () => {
    const recorded = await openRun(
      { 'GET /api/runs?page=2': history(finished(2, 2), { total: 12, page: 2 }) },
      '/run?page=2',
    );

    expect(await screen.findByText('№2')).toBeInTheDocument();
    expect(recorded.calls.some((call) => call.path === '/api/runs?page=1')).toBe(false);
    const pager = screen.getByRole('navigation', { name: PAGER });
    expect(within(pager).getByRole('button', { name: 'Страница 2' })).toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  it('страница за концом уводит на последнюю, а не показывает «прогонов нет»', async () => {
    const recorded = await openRun(
      {
        'GET /api/runs?page=5': history([], { total: 12, page: 5 }),
        'GET /api/runs?page=2': history(finished(2, 2), { total: 12, page: 2 }),
      },
      '/run?page=5',
    );

    expect(await screen.findByText('№2')).toBeInTheDocument();
    expect(recorded.calls.map((call) => call.path)).toContain('/api/runs?page=2');
    expect(screen.queryByText(/Прогонов ещё не было/)).not.toBeInTheDocument();
  });

  it('негодный номер в адресе — первая страница, а не отказ сервера', async () => {
    const recorded = await openRun({}, '/run?page=abc');

    expect(await screen.findByText(/Прогонов ещё не было/)).toBeInTheDocument();
    expect(recorded.calls.some((call) => call.path === '/api/runs?page=1')).toBe(true);
  });

  it('после запуска со второй страницы новый прогон виден на первой', async () => {
    const recorded = await openRun(
      {
        'GET /api/runs?page=2': history(finished(2, 2), { total: 12, page: 2 }),
        'GET /api/runs?page=1': history(finished(13, 10), { total: 13 }),
        'POST /api/runs/estimate': { body: FITS },
        'POST /api/runs': { body: { run_id: 13, job_id: 'abc', note: 'Прогон встал в очередь.' } },
      },
      '/run?page=2',
    );
    const user = userEvent.setup();
    await screen.findByText('№2');

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));
    await screen.findByText('до 177');
    await user.click(screen.getByRole('button', { name: /Запустить/ }));

    expect(await screen.findByText('№13')).toBeInTheDocument();
    const launched = recorded.calls.findIndex(
      (call) => call.method === 'POST' && call.path === '/api/runs',
    );
    expect(recorded.calls.slice(launched).map((call) => call.path)).toContain('/api/runs?page=1');
  });
});

/** Имя «i» у заголовка «Рассмотрение»: почему в строках больше, чем у «Прогона» в меню. */
const SHARED_HINT = 'Почему в строках больше, чем в меню';

describe('рассмотрение прогона', () => {
  it('прогон с очередью ведёт к рассмотрению и говорит, сколько ждёт решения', async () => {
    const queued = { ...QUEUED, id: 18, status: 'done', queue: { pending: 394, accepted: 3 } };
    await openRun({ 'GET /api/runs?page=1': history([queued]) });

    const link = await screen.findByRole('link', { name: 'Рассмотреть 394' });
    expect(link).toHaveAttribute('href', '/runs/18/review');
    expect(screen.getByText('принято 3 · отклонено 0')).toBeInTheDocument();
  });

  it('прогон до очереди так и называется, а не показывает нули', async () => {
    await openRun({ 'GET /api/runs?page=1': history([QUEUED]) });

    expect(await screen.findByText('очереди нет')).toBeInTheDocument();
  });

  it('домены в нескольких очередях — почему строки дают больше числа меню', async () => {
    // Проверка прода 10.10.2026: у «Прогона» в меню число меньше суммы «Рассмотреть» в строках:
    // часть доменов ждёт в обеих очередях, меню считает домен один раз.
    const newer = { ...QUEUED, id: 27, status: 'done', queue: { pending: 50 } };
    const older = { ...QUEUED, id: 25, status: 'done', queue: { pending: 40 } };
    await openRun({
      'GET /api/runs?page=1': history([newer, older], { review_waiting: 80, review_shared: 10 }),
    });
    const user = userEvent.setup();

    await screen.findByRole('link', { name: 'Рассмотреть 50' });
    // В «i» у заголовка «Рассмотрение», а не абзацем под таблицей (разведка 10.11.2026).
    expect(screen.queryByText(/в очередях нескольких прогонов/)).toBeNull();
    const head = screen.getByRole('columnheader', { name: /^Рассмотрение/ });
    await user.click(within(head).getByRole('button', { name: SHARED_HINT }));

    const said = await screen.findByRole('dialog', { name: SHARED_HINT });
    expect(said).toHaveTextContent(
      'Решения ждут 80 доменов — это число у «Прогона» в меню. 10 из них стоят в очередях ' +
        'нескольких прогонов: в строках такой домен посчитан в каждой своей очереди, ' +
        'в меню — один раз.',
    );
  });

  it('общих доменов нет — и «i» о них нет', async () => {
    const queued = { ...QUEUED, id: 18, status: 'done', queue: { pending: 394 } };
    await openRun({
      'GET /api/runs?page=1': history([queued], { review_waiting: 394, review_shared: 0 }),
    });

    await screen.findByRole('link', { name: 'Рассмотреть 394' });
    expect(screen.queryByRole('button', { name: SHARED_HINT })).toBeNull();
  });
});

const PROVEN = [
  {
    keyword: 'saas blog write for us',
    found: 40,
    queued: 12,
    accepted: 5,
    rejected: 3,
    pending: 4,
    runs: 2,
  },
  {
    keyword: 'martech guest post',
    found: 22,
    queued: 6,
    accepted: 2,
    rejected: 1,
    pending: 3,
    runs: 1,
  },
];

describe('ключи, дававшие доноров', () => {
  it('видны у поля ключей и добавляются одной кнопкой', async () => {
    await openRun({ 'GET /api/keywords/yield?country=us': { body: PROVEN } });
    const user = userEvent.setup();

    expect(await screen.findByText(/Ключи, дававшие принятых доноров/)).toBeInTheDocument();
    expect(screen.getByText('saas blog write for us · принято 5')).toBeInTheDocument();

    await user.type(screen.getByLabelText('Ключевые слова'), 'martech guest post');
    await user.click(screen.getByRole('button', { name: 'Добавить в список — 1' }));

    // Свой список оператора остаётся его списком: дописано только недостающее.
    expect(screen.getByLabelText('Ключевые слова')).toHaveValue(
      'martech guest post\nsaas blog write for us',
    );
  });

  it('длинный ключ на телефоне переносится в значке, а не режется многоточием', async () => {
    // Проверка прода 10.10.2026 (390 px): «garden tips submit a guest post · пр…».
    // Раскладку jsdom не считает — проверяется договор с правилом в `glass.css`: значки
    // этого ряда переносят текст внутри себя (замер в браузере — в описании правила).
    await openRun({ 'GET /api/keywords/yield?country=us': { body: PROVEN } });

    const chip = await screen.findByText('saas blog write for us · принято 5');
    expect(chip.closest('.provenKeywords')).not.toBeNull();
    // Путь — от корня фронта: тесты идут из него (`npm test`, CI — так же).
    const glass = readFileSync(resolve(process.cwd(), 'src/styles/glass.css'), 'utf8');
    expect(glass).toMatch(/\.provenKeywords \.mantine-Badge-label \{[^}]*white-space: normal;/);
  });

  it('когда таких ключей нет, блока нет вовсе', async () => {
    await openRun();

    await screen.findByLabelText('Ключевые слова');
    expect(screen.queryByText(/Ключи, дававшие принятых доноров/)).not.toBeInTheDocument();
  });
});

/** Пункты того выпадающего списка, в котором есть пункт `known`. Пункты всех
 *  списков экрана лежат в документе сразу (в jsdom они `display: none`),
 *  и общий поиск по роли смешал бы страны с глубиной. */
async function optionsNear(known: string): Promise<(string | null)[]> {
  const option = await screen.findByRole('option', { name: known, hidden: true });
  const list = option.closest('[role="listbox"]');
  if (!(list instanceof HTMLElement)) throw new Error(`у пункта «${known}» нет списка`);
  return within(list)
    .getAllByRole('option', { hidden: true })
    .map((one) => one.textContent);
}

describe('глубина выдачи', () => {
  // Замечание 25.09.2026: «Глубина, страниц» (1–5) стала выпадающим списком
  // «Глубина выдачи» на 10, 20, 30, 50 и 100 результатов, по умолчанию 10.
  // На сервер глубина уходит страницами по десять — так её считает смета.
  // Выпадающий список Mantine в jsdom остаётся `display: none` — раскладки
  // здесь нет, и без `hidden` его пункты не видны запросу. Клик настоящий.
  async function pickDepth(user: ReturnType<typeof userEvent.setup>, title: string) {
    await user.click(screen.getByRole('textbox', { name: 'Глубина выдачи' }));
    await user.click(await screen.findByRole('option', { name: title, hidden: true }));
  }

  // Аудит экранов 09.10.2026, второй круг: страну и глубину меняют редко, а
  // выбирали заново на каждом прогоне — форма открывается на прошлом выборе.
  it('страна и глубина — прошлый выбор этого браузера', async () => {
    localStorage.setItem('outreach.run.last-choice', JSON.stringify({ country: 'de', depth: 30 }));
    await openRun({ 'GET /api/keywords/yield?country=de': { body: [] } });

    expect(screen.getByRole('textbox', { name: 'Глубина выдачи' })).toHaveValue('30 результатов');
    // Список стран приходит с сервера: до него у выбора нет подписи.
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Страна выдачи' })).toHaveValue(
        countryTitle('de'),
      ),
    );
  });

  it('выбор глубины запоминается; негодное в памяти — прежнее умолчание', async () => {
    localStorage.setItem(
      'outreach.run.last-choice',
      JSON.stringify({ country: 'Germany', depth: 7 }),
    );
    await openRun();
    const user = userEvent.setup();
    expect(screen.getByRole('textbox', { name: 'Глубина выдачи' })).toHaveValue('10 результатов');
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Страна выдачи' })).toHaveValue(
        countryTitle('us'),
      ),
    );

    await pickDepth(user, '50 результатов');

    expect(JSON.parse(localStorage.getItem('outreach.run.last-choice') ?? '{}')).toMatchObject({
      depth: 50,
    });
  });

  it('по умолчанию 10 результатов, и в списке ровно пять глубин', async () => {
    await openRun();
    const user = userEvent.setup();

    const field = screen.getByRole('textbox', { name: 'Глубина выдачи' });
    expect(field).toHaveValue('10 результатов');
    await user.click(field);

    expect(await optionsNear('10 результатов')).toEqual([
      '10 результатов',
      '20 результатов',
      '30 результатов',
      '50 результатов',
      '100 результатов',
    ]);
  });

  it('сто результатов уходят на сервер десятью страницами — и в смету, и в запуск', async () => {
    const deep = { ...FITS, depth_pages: 10, expected_results: 200 };
    const recorded = await openRun({
      'POST /api/runs/estimate': { body: deep },
      'POST /api/runs': { body: { run_id: 7, job_id: 'abc', note: 'Прогон встал в очередь.' } },
    });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await pickDepth(user, '100 результатов');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));

    // Подпись сметы — теми же словами, что поле.
    expect(await screen.findByText('2 ключа × 100 результатов')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Запустить/ }));

    await waitFor(() =>
      expect(recorded.calls.filter((call) => call.method === 'POST')).toHaveLength(2),
    );
    const sent = recorded.calls.filter((call) => call.method === 'POST').map((call) => call.body);
    expect(sent).toEqual([
      { keywords: ['ремонт', 'дизайн'], country: 'us', depth_pages: 10, serp_mode: 'live' },
      { keywords: ['ремонт', 'дизайн'], country: 'us', depth_pages: 10, serp_mode: 'live' },
    ]);
  });

  it('режим выдачи: по умолчанию быстрый, дешёвый уходит и в смету, и в запуск', async () => {
    // Слово владельца 14.10.2026: «в первую очередь скорость, по умолчанию быстрый».
    const slow = { ...FITS, serp_mode: 'standard', serp_wait_s: 300 };
    const recorded = await openRun({
      'POST /api/runs/estimate': { body: slow },
      'POST /api/runs': { body: { run_id: 7, job_id: 'abc', note: 'Прогон встал в очередь.' } },
    });
    const user = userEvent.setup();

    const field = screen.getByRole('textbox', { name: 'Режим выдачи' });
    expect(field).toHaveValue('Быстро — секунды');
    await user.click(field);
    await user.click(await screen.findByRole('option', { name: 'Дешевле — около 5 минут' }));
    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));

    expect(await screen.findByText(/Выдача придёт около 5 минут/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Запустить/ }));
    await waitFor(() =>
      expect(recorded.calls.filter((call) => call.method === 'POST')).toHaveLength(2),
    );
    const sent = recorded.calls.filter((call) => call.method === 'POST').map((call) => call.body);
    expect(sent.map((body) => (body as { serp_mode?: string }).serp_mode)).toEqual([
      'standard',
      'standard',
    ]);
  });

  it('смена глубины после сметы — смета устарела, запуск закрыт', async () => {
    // На ста результатах выдача вдесятеро дороже: обещать цену топ-10 нельзя.
    await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));
    await screen.findByText('до 177');
    await pickDepth(user, '50 результатов');

    expect(await screen.findByText('Смета устарела')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Запустить/ })).toBeDisabled();
  });

  it('отказ сервера за пределом глубины виден его словами', async () => {
    const refusal =
      'Глубина выдачи — от 10 до 100 результатов на ключ, то есть от 1 до 10 страниц по 10; пришло 20.';
    await openRun({
      'POST /api/runs/estimate': {
        status: 422,
        body: { detail: [{ type: 'depth_out_of_range', msg: refusal }] },
      },
    });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));

    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(screen.getByText('Смета не посчиталась')).toBeInTheDocument();
  });
});

describe('режим сборки моделью', () => {
  const MODEL = {
    'GET /api/keywords/presets': { body: ['guest', 'guides', 'media', 'reviews', 'wide'] },
    'GET /api/keywords/languages?country=us': { body: ['English'] },
  };

  it('наборы углов — словами, по умолчанию широкий охват, а на сервер уходит код', async () => {
    const recorded = await openRun({ ...MODEL, 'POST /api/keywords': { body: POOL } });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    const preset = await screen.findByRole('textbox', { name: 'Набор углов' });
    expect(preset).toHaveValue('широкий охват');
    await user.click(preset);
    // Ни одного кода: аудит 25.09.2026 нашёл здесь wide/guest/guides/media/reviews.
    expect(await optionsNear('широкий охват')).toEqual([
      'гостевые посты',
      'инструкции и правила',
      'новости и издания',
      'обзоры и подборки',
      'широкий охват',
    ]);
    await user.click(screen.getByRole('option', { name: 'гостевые посты', hidden: true }));
    await user.click(screen.getByRole('button', { name: 'Собрать' }));

    await waitFor(() =>
      expect(recorded.calls.some((call) => call.path === '/api/keywords')).toBe(true),
    );
    const call = recorded.calls.find((item) => item.path === '/api/keywords');
    expect(call?.body).toMatchObject({ preset: 'guest' });
    expect(screen.getByText('Язык рынка: английский')).toBeInTheDocument();
  });

  it('незнакомый набор назван общими словами с кодом, а не голым кодом', async () => {
    await openRun({ ...MODEL, 'GET /api/keywords/presets': { body: ['wide', 'podcasts'] } });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    await user.click(await screen.findByRole('textbox', { name: 'Набор углов' }));

    expect(
      await screen.findByRole('option', { name: 'другой набор (podcasts)', hidden: true }),
    ).toBeInTheDocument();
  });

  it('свои ключи — поля сборки не отрисованы вовсе, а не спрятаны', async () => {
    // jsdom считает спрятанное невидимым, и тест на `hidden` был бы зелёным
    // при полях, стоящих на экране (урок 21.09.2026). Проверяется документ.
    await openRun(MODEL);
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    expect(await screen.findByRole('textbox', { name: 'Набор углов' })).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'Свои ключи' }));

    await waitFor(() => expect(document.querySelector('[data-unfold]')).not.toBeInTheDocument());
    expect(screen.queryByLabelText('Набор углов', { selector: 'input' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Что делает сборка' })).toBeNull();
  });

  it('что делает сборка — в «i» у кнопки «Собрать», а не абзацем над секцией', async () => {
    // Разведка 10.11.2026: 26 слов над полями; платного сборка не тратит — трату называет смета.
    await openRun(MODEL);
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    const build = await screen.findByRole('button', { name: 'Собрать' });
    expect(screen.queryByText(/Сборка ничего платного не тратит/)).toBeNull();
    const hint = screen.getByRole('button', { name: 'Что делает сборка' });
    // «i» — рядом с кнопкой, одной группой: на телефоне не уезжает строкой ниже.
    expect(build.parentElement).toContainElement(hint);
    await user.click(hint);

    expect(await screen.findByRole('dialog', { name: 'Что делает сборка' })).toHaveTextContent(
      /^Сборка ничего платного не тратит — только модель\..+последним рубежом перед тратой\.$/,
    );
  });
});

describe('числа в полях прогона', () => {
  // Проверка QA 10.10.2026: «1.5» в «Потолке юнитов» давало 5 — поле стиралось на точке.
  it('потолок «1.5» стоит в поле как набран: отказ словами, смета закрыта', async () => {
    const recorded = await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.type(screen.getByLabelText('Потолок юнитов'), '1.5');

    expect(screen.getByLabelText('Потолок юнитов')).toHaveValue('1.5');
    expect(screen.getByLabelText('Потолок юнитов')).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText(/^Только целое число от 1 до 1\s000\s000$/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Посчитать смету' })).toBeDisabled();
    expect(recorded.calls.some((call) => call.path === '/api/runs/estimate')).toBe(false);
  });

  it('потолок без верха не бывает: двадцать девяток — отказ словами, смета закрыта', async () => {
    // Проверка прода 10.10.2026: 99999999999999999999 уходило в смету и возвращалось «1e20».
    const recorded = await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт');
    await user.type(screen.getByLabelText('Потолок юнитов'), '99999999999999999999');

    expect(screen.getByLabelText('Потолок юнитов')).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText(/^Допустимо от 1 до 1\s000\s000$/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Посчитать смету' })).toBeDisabled();
    expect(recorded.calls.some((call) => call.path === '/api/runs/estimate')).toBe(false);
  });

  it('потолок с отказом закрывает и запуск по смете, посчитанной без потолка', async () => {
    // Потолок с отказом в тело не попадает: смета без потолка осталась бы свежей, и
    // запуск ушёл бы на весь остаток по капу, а в поле стояло бы «1.5».
    await openRun({ 'POST /api/runs/estimate': { body: FITS } });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText('Ключевые слова'), 'ремонт\nдизайн');
    await user.click(screen.getByRole('button', { name: 'Посчитать смету' }));
    await screen.findByText('до 177');
    await user.type(screen.getByLabelText('Потолок юнитов'), '1.5');

    expect(screen.getByRole('button', { name: /Запустить/ })).toBeDisabled();
  });

  it('«Сколько ключей» не склеивает «1.5» и не собирает с ним', async () => {
    await openRun({
      'GET /api/keywords/presets': { body: ['wide'] },
      'GET /api/keywords/languages?country=us': { body: ['English'] },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole('radio', { name: 'Собрать моделью' }));
    const count = await screen.findByLabelText('Сколько ключей');
    await user.clear(count);
    await user.type(count, '1.5');

    expect(count).toHaveValue('1.5');
    expect(screen.getByText('Только целое число от 1 до 100')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Собрать' })).toBeDisabled();
  });
});

describe('задачу некому взять', () => {
  it('предупреждение видно и со второй страницы истории', async () => {
    // Прогон в очереди — на первой странице, а смотрят вторую. До 25.09.2026
    // экран искал его только среди своих строк и молчал.
    await openRun(
      {
        'GET /api/runs?page=2': history(finished(2, 2), {
          total: 12,
          page: 2,
          workers: 0,
          queued: 1,
        }),
      },
      '/run?page=2',
    );

    expect(await screen.findByText('Задачу некому взять')).toBeInTheDocument();
  });
});
