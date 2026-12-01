import { webcrypto } from 'node:crypto';
import { beforeEach, expect, it, vi } from 'vitest';
import { beginLogin, finishLogin, readSsoConfig } from './browserSso';

const issuer = 'https://idp.example.test/realms/maw';
const page = new URL('https://app.example.test/');
const config = readSsoConfig(issuer, 'maw-browser', page)!;
const clock = () => 1_000_000;
beforeEach(() => sessionStorage.clear());

async function flow() {
  const url = new URL(await beginLogin(config, sessionStorage, webcrypto as unknown as Crypto, clock()));
  const callback = new URL(config.redirectUri);
  callback.search = new URLSearchParams({
    code: 'code-1', state: url.searchParams.get('state')!, iss: issuer,
  }).toString();
  return { url, callback };
}
const token = 'aaa.bbb.ccc';
function transport() {
  return vi.fn<typeof fetch>(async () => new Response(JSON.stringify({
    access_token: token, token_type: 'Bearer', expires_in: 300, refresh_token: 'never-persist',
  }), { status: 200 }));
}

it('fails closed on partial, insecure, or ambiguous config', () => {
  expect(readSsoConfig(undefined, undefined, page)).toBeNull();
  for (const invalid of ['http://idp.example.test/realms/maw', issuer + '/', issuer + '?q=1']) {
    expect(() => readSsoConfig(invalid, 'maw-browser', page)).toThrow();
  }
  expect(() => readSsoConfig(issuer, undefined, page)).toThrow();
  expect(() => readSsoConfig(issuer, 'maw-browser', new URL('http://app.example.test/'))).toThrow();
});

it('uses one-time PKCE and pinned issuer, stores no access or refresh token', async () => {
  const { url, callback } = await flow();
  expect(url.origin).toBe('https://idp.example.test');
  expect(url.searchParams.get('code_challenge_method')).toBe('S256');
  expect(url.searchParams.get('response_type')).toBe('code');
  const fetcher = transport();
  const session = await finishLogin(config, callback, sessionStorage, fetcher, clock);
  const request = fetcher.mock.calls[0][1]!;
  const params = request.body as URLSearchParams;
  const verifier = params.get('code_verifier')!;
  const digest = await webcrypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  expect(url.searchParams.get('code_challenge')).toBe(Buffer.from(digest).toString('base64url'));
  expect(request.redirect).toBe('error');
  expect(fetcher.mock.calls[0][0]).toBe(issuer + '/protocol/openid-connect/token');
  expect(sessionStorage.length).toBe(0);
  expect(session.token()).toBe(token);
  session.clear();
  expect(session.token()).toBeUndefined();
  await expect(finishLogin(config, callback, sessionStorage, fetcher, clock)).rejects.toThrow();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it.each(['state', 'iss', 'duplicate', 'expired', 'fragment'])('rejects invalid %s without contacting IdP', async (kind) => {
  const { callback } = await flow();
  if (kind === 'state') callback.searchParams.set('state', 'wrong');
  if (kind === 'iss') callback.searchParams.set('iss', 'https://other.example.test');
  if (kind === 'duplicate') callback.searchParams.append('code', 'second');
  if (kind === 'fragment') callback.hash = '#access_token=secret';
  const fetcher = transport();
  await expect(finishLogin(config, callback, sessionStorage, fetcher,
    kind === 'expired' ? () => clock() + 300_001 : clock)).rejects.toThrow();
  expect(fetcher).not.toHaveBeenCalled();
  expect(sessionStorage.length).toBe(0);
});

it('expires in-memory token and rejects oversized lifetimes', async () => {
  let now = clock();
  const { callback } = await flow();
  const s = await finishLogin(config, callback, sessionStorage, transport(), () => now);
  now += 300_000;
  expect(s.token()).toBeUndefined();
  const next = await flow();
  const fetcher = vi.fn<typeof fetch>(async () => new Response(JSON.stringify({
    access_token: token, token_type: 'Bearer', expires_in: 901,
  })));
  await expect(finishLogin(config, next.callback, sessionStorage, fetcher, clock)).rejects.toThrow();
});
