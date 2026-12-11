/**
 * Пороги: сравнение с действующими до сохранения и новая версия вместо правки.
 *
 * Проверяется то, ради чего экран такой: человек видит, чем новые пороги разойдутся
 * с действующими, до нажатия, а экран не обещает перемен в базе — сохранение прошлые
 * вердикты не переписывает (проверка прода 10.10.2026).
 */

import { act, screen, waitFor } from '@testing-library/react';
import { Profiler } from 'react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { AppRoutes } from '../App';
import { formatDateTime } from '../format';
import { ADMIN, OPERATOR, TOKEN_KEY } from '../test/fixtures';
import { renderWith } from '../test/render';
import { serve } from '../test/server';
import { ThresholdsPage } from './ThresholdsPage';

/** Адрес запроса из того, что отдали в `fetch`. */
function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}
/** Правило региона и срок метрик версии (сверка ТЗ 11.10.2026) — у ответа всегда. */
const RULES = { geo_top_n: 5, geo_min_share_percent: 20, metrics_ttl_days: 90 };

const CURRENT = {
  version: 2,
  created_by: 'ivan@site-sample.com',
  created_at: '2026-09-18T10:00:00+00:00',
  min_dr: 20,
  min_org_traffic: 500,
  min_refdomains: 100,
  min_keywords: 300,
  max_dr: 80,
  ...RULES,
};

const LIMITS = {
  min_dr: { min: 0, max: 90 },
  min_org_traffic: { min: 0, max: 10_000_000 },
  min_refdomains: { min: 0, max: 1_000_000 },
  min_keywords: { min: 0, max: 1_000_000 },
  max_dr: { min: 1, max: 100 },
};

const VIEW = {
  current: CURRENT,
  defaults: {
    min_dr: 20,
    min_org_traffic: 500,
    min_refdomains: 100,
    min_keywords: 300,
    max_dr: 80,
    ...RULES,
  },
  history: [CURRENT],
  limits: LIMITS,
  rule_limits: {
    geo_top_n: { min: 1, max: 5 },
    geo_min_share_percent: { min: 1, max: 100 },
    metrics_ttl_days: { min: 1, max: 365 },
  },
};

const CONSEQUENCES = {
  checked: 111,
  passing_now: 105,
  passing_after: 92,
  cut: 13,
  cut_with_price: 4,
  admitted: 0,
  undecided: 0,
  without_metrics: 6,
  suitable: 101,
};

async function openThresholds(routes: Record<string, unknown> = {}, view: unknown = VIEW) {
  localStorage.setItem(TOKEN_KEY, 'пропуск');
  const recorded = serve({
    'GET /api/auth/me': { body: ADMIN },
    'GET /api/settings/thresholds': { body: view },
    'POST /api/settings/preview': { body: CONSEQUENCES },
    ...(routes as Record<string, never>),
  });
  renderWith(<AppRoutes />, '/settings');
  await screen.findByRole('heading', { name: 'Пороги отбора' });
  return recorded;
}

/** Сдвинуть порог DR: сравнение показывается только у изменённых порогов. */
async function touchDr() {
  const user = userEvent.setup();
  const dr = screen.getByLabelText('DR не ниже');
  await user.clear(dr);
  await user.type(dr, '25');
}

describe('пороги', () => {
  it('нетронутые пороги не обещают перемен в базе', async () => {
    await openThresholds();

    expect(screen.getByText(/Пороги совпадают с действующими/)).toBeInTheDocument();
    expect(screen.queryByText('Отсекут сверх действующих')).not.toBeInTheDocument();
    expect(screen.queryByText(/база не изменится/)).not.toBeInTheDocument();
  });

  // Разведка 10.11.2026: карточка сравнения стояла всегда ради фразы «пороги совпадают».
  it('карточка сравнения — только с правкой, а до неё — тихая строка под «Сохранить»', async () => {
    await openThresholds();

    expect(
      screen.queryByRole('heading', { name: 'Эти пороги против действующих' }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText('Пороги совпадают с действующими — сохранять и сравнивать нечего.'),
    ).toBeInTheDocument();

    await touchDr();

    expect(
      await screen.findByRole('heading', { name: 'Эти пороги против действующих' }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Пороги совпадают с действующими/)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Вернуть действующие' }));

    expect(
      screen.queryByRole('heading', { name: 'Эти пороги против действующих' }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/Пороги совпадают с действующими/)).toBeInTheDocument();
  });

  it('сравнивает с действующими до сохранения и говорит, что посчитано', async () => {
    await openThresholds();
    await touchDr();

    expect(await screen.findByText('13')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Эти пороги против действующих' })).toBeVisible();
    expect(screen.getByText(/^По метрикам 111 доменов базы — тем же правилом/)).toBeInTheDocument();
    const tiles: [string, string][] = [
      ['Пропускают действующие', '105'],
      ['Пропустят эти', '92'],
      ['Отсекут сверх действующих', '13'],
      ['Пропустят сверх действующих', '0'],
    ];
    for (const [title, value] of tiles) {
      expect(screen.getByText(title).parentElement).toHaveTextContent(value);
    }
    expect(screen.getByText('из них с ценой: 4')).toBeInTheDocument();
    // Домены без метрик считаются отдельно: пороги их не судят.
    expect(screen.getByText(/Без метрик — ещё 6 доменов/)).toBeInTheDocument();
  });

  // Проверка прода 10.10.2026: карточка «Что станет с базой» обещала «Выпадет из базы»
  // и «Вернётся в базу», а сохранение вердиктов в базе не переписывает.
  it('не обещает того, чего сохранение не сделает', async () => {
    await openThresholds();
    await touchDr();
    await screen.findByText('13');

    for (const promise of [/Что станет с базой/, /Выпадет из базы/, /Вернётся в базу/]) {
      expect(screen.queryByText(promise)).not.toBeInTheDocument();
    }
    expect(
      screen.getByText(
        /Вердикты в базе сохранение не переписывает: новые пороги судят следующие замеры\.$/,
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [1, 'Эти пороги пустили бы дальше ещё 1 домен, но остальных метрик у него нет'],
    [12, 'Эти пороги пустили бы дальше ещё 12 доменов, но остальных метрик у них нет'],
  ])(
    'отсеянные раньше остальных метрик (%i) — не «пропустят», а «решит замер»',
    async (count, said) => {
      await openThresholds({
        'POST /api/settings/preview': { body: { ...CONSEQUENCES, undecided: count } },
      });
      await touchDr();

      expect(
        await screen.findByText(new RegExp(`^${said} — пройдут ли, решит новый замер\\.$`)),
      ).toBeInTheDocument();
    },
  );

  // Проверка прода 10.10.2026: «Прошли пороги» на «Обзоре» и «Подходит сейчас» на «Порогах»
  // расходились — пересчёт ставил домены без метрик отдельно. Число вердикта в базе — то же,
  // что на «Обзоре», а чем оно не совпадает с плитками пересчёта, сказано словами.
  it.each([
    [101, 'С вердиктом «подходит» в базе — 101 домен: это «Прошли пороги» на «Обзоре».'],
    [121, 'С вердиктом «подходит» в базе — 121 домен: это «Прошли пороги» на «Обзоре».'],
    [3, 'С вердиктом «подходит» в базе — 3 домена: это «Прошли пороги» на «Обзоре».'],
  ])('вердикт в базе (%i) — числом «Обзора» и словами, чем он не пересчёт', async (count, said) => {
    await openThresholds({
      'POST /api/settings/preview': { body: { ...CONSEQUENCES, suitable: count } },
    });
    await touchDr();

    const line = await screen.findByText(new RegExp(`^${said}`));
    expect(line).toHaveTextContent(
      'Тот вердикт ставит замер — порогами своего прогона и регионом, а у заведённых руками — человек; плитки выше пересчитывают одни пороги.',
    );
  });

  it('отказ сервера на сравнении — словами, а не «появится»', async () => {
    await openThresholds({
      'POST /api/settings/preview': { status: 503, body: { detail: 'База недоступна' } },
    });
    await touchDr();

    expect(await screen.findByText('Сравнение не посчиталось')).toBeInTheDocument();
    expect(screen.getByText('База недоступна')).toBeInTheDocument();
  });

  // Проверка прода 10.10.2026: «Ещё 1 доменов без метрик» — число не согласовано со словом.
  it.each([
    [1, 'Без метрик — ещё 1 домен: пороги его не судят.'],
    [3, 'Без метрик — ещё 3 домена: пороги их не судят.'],
    [11, 'Без метрик — ещё 11 доменов: пороги их не судят.'],
    [21, 'Без метрик — ещё 21 домен: пороги их не судят.'],
  ])('без метрик %i — слово согласовано с числом', async (count, said) => {
    await openThresholds({
      'POST /api/settings/preview': { body: { ...CONSEQUENCES, without_metrics: count } },
    });
    await touchDr();

    expect(await screen.findByText(new RegExp(`^${said}`))).toBeInTheDocument();
  });

  it('предупреждает, если эти пороги отсекут домены с полученной ценой', async () => {
    await openThresholds();
    await touchDr();

    expect(
      await screen.findByText('Эти пороги отсекут домены с полученной ценой'),
    ).toBeInTheDocument();
  });

  it('пока пороги не тронуты, сохранять нечего', async () => {
    await openThresholds();

    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeDisabled();
  });

  it('сохранение заводит новую версию', async () => {
    const recorded = await openThresholds({
      'POST /api/settings/thresholds': { body: { ...CURRENT, version: 3, min_dr: 25 } },
    });
    const user = userEvent.setup();

    const dr = screen.getByLabelText('DR не ниже');
    await user.clear(dr);
    await user.type(dr, '25');
    await user.click(screen.getByRole('button', { name: /Сохранить новой версией/ }));

    await waitFor(() => {
      expect(screen.getByText(/сохранены как версия 3/)).toBeInTheDocument();
    });
    const saved = recorded.calls.find(
      (call) => call.path === '/api/settings/thresholds' && call.method === 'POST',
    );
    expect((saved?.body as { min_dr: number }).min_dr).toBe(25);
  });

  it('отказ сервера на чтении — причина словами, а не вечная загрузка', async () => {
    // До 28.09.2026 проверка отказа стояла после ожидания черновика, а
    // черновик ждал ответа, которого не будет: значок крутился вечно.
    localStorage.setItem(TOKEN_KEY, 'пропуск');
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/settings/thresholds': { status: 503, body: { detail: 'База недоступна' } },
    });
    renderWith(<AppRoutes />, '/settings');

    expect(await screen.findByText('Пороги не загрузились')).toBeInTheDocument();
    expect(screen.getByText('База недоступна')).toBeInTheDocument();
    expect(screen.queryByLabelText('Загружаем пороги')).not.toBeInTheDocument();
  });

  it('без права на пороги правка закрыта, а история видна', async () => {
    localStorage.setItem(TOKEN_KEY, 'пропуск');
    serve({
      'GET /api/auth/me': { body: { ...OPERATOR, permissions: ['donors', 'view'] } },
      'GET /api/settings/thresholds': { body: VIEW },
    });
    renderWith(<AppRoutes />, '/settings');

    expect(await screen.findByText('Править пороги не разрешено')).toBeInTheDocument();
    expect(screen.getByLabelText('DR не ниже')).toBeDisabled();
    expect(screen.getByText('№2')).toBeInTheDocument();
  });
});

describe('учётка без доноров', () => {
  it('без обоих этапов аутрича — отказ словами и ни одного запроса порогов и весов', async () => {
    localStorage.setItem(TOKEN_KEY, 'пропуск');
    const recorded = serve({
      'GET /api/auth/me': { body: { ...OPERATOR, permissions: ['sales', 'settings', 'view'] } },
    });
    renderWith(<ThresholdsPage />);

    expect(await screen.findByText('Раздел недоступен')).toBeInTheDocument();
    expect(recorded.calls.some((call) => call.path.startsWith('/api/settings'))).toBe(false);
  });
});

describe('пересчёт сравнения', () => {
  it('не прячет прежние числа за значком загрузки: блок стоит приглушённым до ответа', async () => {
    let answers = 0;
    let release = () => {};
    await openThresholds({
      'POST /api/settings/preview': () => {
        answers += 1;
        return { body: CONSEQUENCES };
      },
    });
    await touchDr();
    expect(await screen.findByText('13')).toBeInTheDocument();

    const answered = vi.mocked(globalThis.fetch).getMockImplementation()!;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) => {
      if (urlOf(input).endsWith('/settings/preview')) await gate;
      return answered(input, init);
    });
    const user = userEvent.setup();
    // 25 → 26: порог в границах. До 28.09.2026 тест дописывал «0» и получал
    // DR 250 — экран отправлял его на сервер, хотя граница DR — 90.
    await user.type(screen.getByLabelText('DR не ниже'), '{backspace}6');

    await waitFor(() => expect(screen.getByText('13').closest('[data-stale]')).not.toBeNull());
    expect(screen.queryByLabelText('Сравниваем с действующими')).not.toBeInTheDocument();

    release();
    await waitFor(() => expect(document.querySelector('[data-stale]')).toBeNull());
    expect(answers).toBeGreaterThanOrEqual(2);
  });
});

describe('границы порогов', () => {
  // Замечание 28.09.2026: «поставь валидацию на поля на допустимые значения
  // и добавь значки подсказок, какие значения допустимы».

  /** Переждать паузу набора (400 мс), после которой черновик уходит на
   *  предпросмотр: «не ушёл» проверяется после неё, а не до. */
  const pastDebounce = () =>
    act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 500));
    });

  /** Запросы предпросмотра, ушедшие на сервер, — телами. */
  const previews = (recorded: { calls: { path: string; body: unknown }[] }) =>
    recorded.calls
      .filter((call) => call.path === '/api/settings/preview')
      .map((call) => call.body as Record<string, number>);

  it('порог за границей — отказ под полем, сохранять нечего, на сервер не уходит', async () => {
    const recorded = await openThresholds();
    const user = userEvent.setup();

    const dr = screen.getByLabelText('DR не ниже');
    await user.clear(dr);
    await user.type(dr, '95');

    expect(await screen.findByText('Допустимо от 0 до 90')).toBeInTheDocument();
    expect(dr).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeDisabled();
    // Блок сравнения не показывает прежний ответ как ответ на новый порог.
    expect(screen.getByText(/Поле «DR не ниже» не годится/)).toBeInTheDocument();
    await pastDebounce();
    expect(previews(recorded).some((body) => body.min_dr === 95)).toBe(false);
  });

  // Проверка прода 10.10.2026: «abc» в поле — под полем верно «Только целое число от 0
  // до 90», а в карточке «Порог вне допустимых границ» — другая причина, и неверная.
  // Карточка называет поле и отсылает к отказу под ним, а своей причины не выдумывает.
  it.each([
    ['abc', 'Только целое число от 0 до 90'],
    ['2.5', 'Только целое число от 0 до 90'],
    ['95', 'Допустимо от 0 до 90'],
    ['', 'Впишите число'],
  ])('«%s» в поле — карточка не спорит с отказом под полем', async (typed, refusal) => {
    await openThresholds();
    const user = userEvent.setup();

    const dr = screen.getByLabelText('DR не ниже');
    await user.clear(dr);
    if (typed !== '') await user.type(dr, typed);

    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(
      screen.getByText(
        'Поле «DR не ниже» не годится: что не так, сказано под ним. Поправьте его — и здесь появится сравнение с действующими.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/вне допустимых границ/)).not.toBeInTheDocument();
  });

  it('карточка называет поле с отказом, а не всегда DR', async () => {
    await openThresholds();
    const user = userEvent.setup();

    const keywords = screen.getByLabelText('Ключей в органике');
    await user.clear(keywords);
    await user.type(keywords, '1,5');

    expect(await screen.findByText(/Поле «Ключей в органике» не годится/)).toBeInTheDocument();
  });

  // Проверка QA 10.10.2026: числовое поле молча выбрасывало точку, запятую, минус и
  // буквы — «2.5» и «2,5» становились 25, «1e3» — 13, «-5» — 5, и такой порог уходил
  // в предпросмотр и в сохранение.
  it.each([
    ['2.5', 'Только целое число от 0 до 90'],
    ['2,5', 'Только целое число от 0 до 90'],
    ['1e3', 'Только целое число от 0 до 90'],
    ['-5', 'Допустимо от 0 до 90'],
  ])('«%s» стоит в поле как набрано, под ним — отказ', async (typed, refusal) => {
    const recorded = await openThresholds();
    const user = userEvent.setup();

    const dr = screen.getByLabelText('DR не ниже');
    await user.clear(dr);
    await user.type(dr, typed);

    expect(dr).toHaveValue(typed);
    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(dr).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeDisabled();
    await pastDebounce();
    expect(previews(recorded).some((body) => body.min_dr !== CURRENT.min_dr)).toBe(false);
  });

  it('стёртое поле — не ноль: просит число и не сохраняется', async () => {
    const recorded = await openThresholds();
    const user = userEvent.setup();

    await user.clear(screen.getByLabelText('Органический трафик'));

    expect(await screen.findByText('Впишите число')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeDisabled();
    await pastDebounce();
    expect(previews(recorded).some((body) => body.min_org_traffic === 0)).toBe(false);
  });

  it('поправили — отказ ушёл, сравнение посчитано, сохранение открыто', async () => {
    const recorded = await openThresholds();
    const user = userEvent.setup();

    const dr = screen.getByLabelText('DR не ниже');
    await user.clear(dr);
    await user.type(dr, '95');
    await screen.findByText('Допустимо от 0 до 90');
    await user.type(dr, '{backspace}{backspace}45');

    await waitFor(() => expect(screen.queryByText('Допустимо от 0 до 90')).toBeNull());
    expect(await screen.findByText('13')).toBeInTheDocument();
    expect(previews(recorded).at(-1)?.min_dr).toBe(45);
    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeEnabled();
  });

  it('границы — у значка подсказки, числами по-русски', async () => {
    await openThresholds();
    const user = userEvent.setup();

    await user.hover(
      screen.getByRole('button', { name: 'Допустимые значения: Органический трафик' }),
    );

    expect(
      await screen.findByText(/Допустимо: целое число от 0 до 10\s000\s000/),
    ).toBeInTheDocument();
  });

  it('границы берутся из ответа сервера, а не живут в экране', async () => {
    await openThresholds({}, { ...VIEW, limits: { ...LIMITS, min_dr: { min: 10, max: 50 } } });
    const user = userEvent.setup();

    const dr = screen.getByLabelText('DR не ниже');
    await user.clear(dr);
    await user.type(dr, '60');

    expect(await screen.findByText('Допустимо от 10 до 50')).toBeInTheDocument();
  });

  it('имя поля — его подпись, без слов значка подсказки', async () => {
    await openThresholds();

    // Кнопка подсказки стоит в подписи; подпись поэтому не `<label>`, и имя
    // полю дано словами подписи — иначе программа чтения с экрана читала бы
    // «DR не ниже Допустимые значения: DR не ниже».
    expect(screen.getByRole('textbox', { name: 'DR не ниже' })).toBeInTheDocument();
  });
});

describe('экран в покое', () => {
  it('сам себя не перерисовывает', async () => {
    // Черновик собирался заново на каждой отрисовке, а пауза набора
    // перезапускает таймер на каждый новый объект: экран перерисовывал
    // сам себя каждые 400 мс, пока открыт (найдено чтением кода 28.09.2026).
    localStorage.setItem(TOKEN_KEY, 'пропуск');
    serve({
      'GET /api/auth/me': { body: ADMIN },
      'GET /api/settings/thresholds': { body: VIEW },
    });
    let renders = 0;
    renderWith(
      <Profiler id="пороги" onRender={() => (renders += 1)}>
        <AppRoutes />
      </Profiler>,
      '/settings',
    );
    await screen.findByRole('heading', { name: 'Пороги отбора' });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 600));
    });

    const settled = renders;
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 1300));
    });

    expect(renders).toBe(settled);
  });
});

describe('правило региона и срок метрик — частью версии', () => {
  async function retype(label: string, value: string) {
    const user = userEvent.setup();
    const field = screen.getByLabelText(label);
    await user.clear(field);
    await user.type(field, value);
  }

  it('правят и сохраняют той же кнопкой, сравнение порогов не дёргают', async () => {
    const recorded = await openThresholds({
      'POST /api/settings/thresholds': { body: { ...CURRENT, version: 3, geo_top_n: 4 } },
    });

    await retype('Страна в топе', '4');
    await retype('Или доля, %', '25');
    await userEvent.setup().click(screen.getByRole('button', { name: /Сохранить новой версией/ }));

    await waitFor(() => {
      expect(screen.getByText(/сохранены как версия 3/)).toBeInTheDocument();
    });
    const saved = recorded.calls.find(
      (call) => call.path === '/api/settings/thresholds' && call.method === 'POST',
    );
    expect(saved?.body).toMatchObject({
      min_dr: 20,
      geo_top_n: 4,
      geo_min_share_percent: 25,
      metrics_ttl_days: 90,
    });
    expect(recorded.calls.some((call) => call.path === '/api/settings/preview')).toBe(false);
  });

  it('несогласованное правило — отказ словами до нажатия, сохранять нечего', async () => {
    await openThresholds();

    await retype('Или доля, %', '10');

    expect(
      await screen.findByText(
        'При топ-5 и пороге доли 10% страна с достаточной долей может не попасть в ответ. ' +
          'Нужна доля не ниже 20%.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeDisabled();
  });

  it('топ шире пяти — отказ под полем: Ahrefs спрашиваем о пяти странах', async () => {
    await openThresholds();

    await retype('Страна в топе', '7');

    expect(await screen.findByText('Допустимо от 1 до 5')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Сохранить новой версией/ })).toBeDisabled();
  });

  it('история показывает правило каждой версии', async () => {
    await openThresholds();

    expect(screen.getByText('топ-5 или 20% · 90 дн.')).toBeInTheDocument();
  });
});

describe('история версий', () => {
  /** Шесть версий, новые первыми: №7 действует, у старых автор неизвестен. */
  const HISTORY = [7, 6, 5, 4, 3, 2].map((version) => ({
    ...CURRENT,
    version,
    created_by: version > 4 ? 'ivan@site-sample.com' : null,
  }));
  const LONG = { ...VIEW, current: HISTORY[0], history: HISTORY };

  /** Номера версий в строках таблицы — по порядку, из первой ячейки. */
  const versions = () =>
    screen
      .getAllByRole('row')
      .map((row) => /^№(\d+)/.exec(row.querySelector('td')?.textContent ?? '')?.[1])
      .filter((number) => number !== undefined);

  // Разведка 10.11.2026: каждая версия добавляла строку, а свернуть историю было нельзя.
  it('на виду — действующая и ещё три, остальные — «Показать ещё N», «Свернуть» — та же кнопка', async () => {
    await openThresholds({}, LONG);
    const more = screen.getByRole('button', { name: /^Показать ещё/ });

    expect(versions()).toEqual(['7', '6', '5', '4']);
    expect(more.textContent).toBe('Показать ещё\u00a02');
    expect(more).toHaveAttribute('aria-expanded', 'false');

    await userEvent.click(more);

    expect(versions()).toEqual(['7', '6', '5', '4', '3', '2']);
    expect(more).toHaveTextContent('Свернуть');
    expect(more).toHaveAttribute('aria-expanded', 'true');
    expect(document.getElementById(more.getAttribute('aria-controls') ?? '')).toHaveTextContent(
      '№3',
    );

    await userEvent.click(more);

    expect(versions()).toEqual(['7', '6', '5', '4']);
  });

  it('версий не больше четырёх — кнопки нет', async () => {
    await openThresholds();

    expect(screen.queryByRole('button', { name: /^Показать ещё/ })).not.toBeInTheDocument();
  });

  // Разведка 10.11.2026: адрес с датой одной строкой не входил в колонку и резался краем.
  it('кто и когда — адрес по швам, время — своей строкой; без автора — только время', async () => {
    await openThresholds({}, LONG);
    const [, newest, , , oldest] = screen.getAllByRole('row');
    const who = newest!.lastElementChild!;

    expect(who.querySelectorAll('p')).toHaveLength(2);
    expect(who.querySelector('p')?.innerHTML).toContain('ivan@<wbr>site-sample<wbr>.com');
    expect(who.querySelectorAll('p')[1]).toHaveTextContent(formatDateTime(CURRENT.created_at));
    expect(oldest!.lastElementChild!.querySelectorAll('p')).toHaveLength(1);
  });
});
