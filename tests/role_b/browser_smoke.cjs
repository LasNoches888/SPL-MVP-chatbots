const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.SPL_PLAYWRIGHT_MODULE || '../../work/browser/node_modules/playwright-core');

async function main() {
  const [, , endpoint, pending, resolved] = process.argv;
  assert.match(endpoint, /^https:\/\/localhost:\d+$/);
  const review = endpoint + '/desk/reviews/' + pending;
  const password = fs.readFileSync(0, 'utf8');
  const executablePath = process.env.SPL_CHROMIUM;
  const browser = await chromium.launch(executablePath ? { executablePath } : { channel: 'msedge' });
  const directory = path.join('work', 'browser');
  fs.mkdirSync(directory, { recursive: true });
  try {
    const page = await browser.newPage({ ignoreHTTPSErrors: true, viewport: { width: 1280, height: 720 } });
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    assert.equal((await page.goto(review)).status(), 401);
    assert(!(await page.locator('body').innerText()).includes(pending));
    await page.goto(endpoint + '/login');
    await page.getByLabel('Учётная запись').fill('operator');
    await page.getByLabel('Пароль').fill(password);
    await page.getByRole('button', { name: 'Войти' }).click();
    await page.getByText('ACK получен: 1 / 1', { exact: true }).waitFor();
    assert.equal(await page.locator('.panorama a.metric').count(), 3);
    await page.locator('.nearest a[href*="' + pending + '"]').waitFor();
    assert.equal(await page.locator('.trend-data li').count(), 96);
    await page.getByRole('link', { name: '7 дней' }).click();
    await page.locator('.period a[href="?hours=168"][aria-current]').waitFor();
    assert.equal(await page.locator('.trend-data li').count(), 168);
    await page.locator('.metric.review').click();
    assert.equal(await page.locator('select[name=hours]').inputValue(), '168');
    assert.equal(await page.locator('select[name=action]').inputValue(), 'REVIEW');
    await page.locator('[data-language]').click();
    await page.locator('html[lang=en]').waitFor();
    assert.equal(await page.locator('html').getAttribute('lang'), 'en');
    assert.equal(await page.locator('select[name=action]').inputValue(), 'REVIEW');
    await page.locator('[data-language]').click();
    await page.locator('html[lang=ru]').waitFor();
    await page.getByRole('link', { name: 'Ручные проверки', exact: true }).click();
    await page.locator('.queue-items a[href*="' + pending + '"]').click();
    await page.getByRole('heading', { name: 'Проверка входа' }).waitFor();
    await page.getByText('Не получен', { exact: true }).waitFor();
    const reject = page.getByRole('button', { name: 'Отклонить', exact: true });
    const retry = page.getByRole('button', { name: 'На повторную проверку' });
    assert(await reject.isDisabled() && await retry.isDisabled());
    await page.getByLabel('Основание команды').selectOption('VERIFIED');
    assert(await reject.isDisabled() && await retry.isDisabled());
    const confirmation = page.getByRole('checkbox', { name: 'Подтверждаю, что рассмотрел операцию' });
    await confirmation.check();
    assert(await reject.isEnabled() && await retry.isEnabled());
    await confirmation.press('Tab');
    assert(await reject.evaluate(element => element === document.activeElement));
    await page.keyboard.press('Tab');
    assert(await retry.evaluate(element => element === document.activeElement));
    assert(await retry.evaluate(element => element.matches(':focus-visible')));
    await page.evaluate(() => window.scrollTo(0, 0));
    const commandBox = await retry.boundingBox();
    assert(commandBox.y + commandBox.height <= 720, 'Review commands must fit at 1280×720 without scrolling');
    assert.equal(await page.locator('html').evaluate(node => getComputedStyle(node).colorScheme), 'dark');
    await page.screenshot({ path: path.join(directory, 'review-dark.png') });
    const theme = page.getByRole('button', { name: 'Светлая тема' });
    await theme.click();
    assert.equal(await theme.getAttribute('aria-pressed'), 'true');
    await page.screenshot({ path: path.join(directory, 'review-light.png') });
    await page.setViewportSize({ width: 390, height: 844 });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.screenshot({ path: path.join(directory, 'review-mobile.png'), fullPage: true });

    await page.locator('[name=version]').evaluate(input => { input.value = '2'; });
    const conflict = page.waitForResponse(response => response.request().method() === 'POST' && response.url() === endpoint + '/desk/reviews');
    await retry.click();
    assert.equal((await conflict).status(), 409);
    assert.match(await page.getByRole('alert').innerText(), /Команда не сохранена/);
    assert(await retry.isDisabled());
    await page.getByLabel('Основание команды').selectOption('RISK');
    await page.getByRole('checkbox').check();
    await reject.click();
    await page.getByText('Команды для этого состояния недоступны.').waitFor();
    await page.goto(endpoint + '/desk/reviews/' + resolved);
    await page.getByText('Получен', { exact: true }).waitFor();

    for (const section of ['Обзор', 'События', 'Состояние', 'Профиль']) {
      await page.getByRole('link', { name: section, exact: true }).click();
      await page.getByRole('heading', { name: section, exact: true }).waitFor();
      assert.equal(await theme.getAttribute('aria-pressed'), 'true');
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    }
    await page.getByRole('link', { name: 'События', exact: true }).click();
    await page.locator('select[name="action"]').selectOption('ALLOW');
    await page.getByRole('button', { name: 'Применить фильтр' }).click();
    await page.getByRole('cell', { name: 'SUCCEEDED', exact: true }).first().waitFor();
    await page.getByRole('button', { name: 'Выйти' }).click();
    await page.getByRole('heading', { name: 'Вход', exact: true }).waitFor();
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
