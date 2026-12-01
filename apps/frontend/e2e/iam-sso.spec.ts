import { test, expect, type BrowserContext } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { resolve } from 'node:path';

const origin = 'https://127.0.0.1:18444';

async function login(context: BrowserContext, name: 'alice' | 'bob') {
  const page = await context.newPage();
  const projectsResponse = page.waitForResponse(response =>
    response.url() === origin + '/api/v1/projects' && response.request().method() === 'GET');
  await page.goto(origin);
  await page.getByRole('button', { name: 'Войти через Keycloak' }).click();
  await page.locator('#username').fill(name);
  const password = process.env['MAW_IAM_' + name.toUpperCase() + '_PASSWORD'];
  if (!password) throw new Error('Missing disposable test password');
  await page.locator('#password').fill(password);
  await page.locator('#kc-login').click();
  const response = await projectsResponse;
  expect(response.status()).toBe(200);
  const auth = (await response.request().allHeaders()).authorization;
  // Do not put bearer tokens or callback URLs in assertion diagnostics.
  expect(Boolean(auth?.startsWith('Bearer '))).toBe(true);
  await expect(page.getByRole('heading', { name: 'Портал проектов IAM' })).toBeVisible();
  expect(new URL(page.url()).search === '').toBe(true);
  await expect(page.locator('select option')).toHaveCount(2);
  await expect(page.locator('select option').nth(1)).toHaveText('project-' + name);
  await page.locator('select').selectOption('project-' + name);
  await expect(page.getByText('fixture-' + name, { exact: false })).toBeVisible();
  await expect(page.getByText('dev-' + name, { exact: true })).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem('maw:oidc:pkce:v1') === null)).toBe(true);
  expect(await page.evaluate(() => JSON.stringify(localStorage).includes('access_token'))).toBe(false);
  return { page, auth };
}

test('real Keycloak PKCE, signed API access, two tenants, live revocation and local sign-out', async ({ browser }) => {
  const aliceContext = await browser.newContext({ ignoreHTTPSErrors: true });
  const bobContext = await browser.newContext({ ignoreHTTPSErrors: true });
  try {
    const alice = await login(aliceContext, 'alice');
    const bob = await login(bobContext, 'bob');
    for (const [current, foreign] of [[alice, 'bob'], [bob, 'alice']] as const) {
      expect(await current.page.getByText('fixture-' + foreign, { exact: false }).count()).toBe(0);
      for (const path of ['/iam/repositories/repo-', '/iam/environments/env-']) {
        const response = await current.page.request.get(origin + '/api/v1' + path + foreign, {
          headers: { Authorization: current.auth },
        });
        expect(response.status()).toBe(403);
      }
      const mutation = await current.page.request.post(origin + '/api/v1/iam/repositories', {
        headers: { Authorization: current.auth }, data: {},
      });
      expect(mutation.status()).toBe(403);
    }
    // Real policy transaction; no mock routes or intercepted API responses.
    execFileSync('python', [resolve('../../scripts/iam_sso_ci.py'), 'revoke-alice'], { stdio: 'ignore' });
    await alice.page.getByRole('button', { name: 'Обновить каталог' }).first().click();
    await expect(alice.page.getByText('Доступ к каталогу запрещён.')).toBeVisible();
    await expect(alice.page.getByText('fixture-alice', { exact: false })).toHaveCount(0);
    await alice.page.getByRole('button', { name: 'Обновить проекты' }).click();
    await expect(alice.page.getByRole('button', { name: 'Войти через Keycloak' })).toBeVisible();
    await expect(bob.page.getByText('fixture-bob', { exact: false })).toBeVisible();
    await bob.page.getByRole('button', { name: 'Выйти из приложения' }).click();
    await expect(bob.page.getByRole('button', { name: 'Войти через Keycloak' })).toBeVisible();
    await expect(bob.page.getByText('fixture-bob', { exact: false })).toHaveCount(0);
  } finally {
    await aliceContext.close();
    await bobContext.close();
  }
});
