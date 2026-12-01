/** Keycloak public-client authorization-code flow for API access only.
 * Identity and authorization are verified by the orchestration server.
 * No ID token claims are used, no refresh or access token is persisted.
 */
const TRANSACTION = 'maw:oidc:pkce:v1';
const MAX_AGE_MS = 300_000;
const NONCE = /^[A-Za-z0-9_-]{43}$/;
const failure = () => new Error('SSO authentication failed');

export interface SsoConfig {
  issuer: string;
  clientId: string;
  redirectUri: string;
}

export function readSsoConfig(issuer: unknown, clientId: unknown, page: URL): SsoConfig | null {
  if (issuer === undefined && clientId === undefined) return null;
  if (typeof issuer !== 'string' || typeof clientId !== 'string'
      || !/^[A-Za-z0-9._-]{1,128}$/.test(clientId)
      || page.protocol !== 'https:' || page.username || page.password) throw failure();
  const url = new URL(issuer);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash
      || issuer !== url.href || !/^\/realms\/[A-Za-z0-9._-]+$/.test(url.pathname)) throw failure();
  return { issuer, clientId, redirectUri: page.origin + page.pathname };
}

function base64url(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

interface Transaction extends SsoConfig {
  state: string;
  verifier: string;
  createdAt: number;
}

export async function beginLogin(config: SsoConfig, storage: Storage, crypt: Crypto,
                                 now = Date.now()): Promise<string> {
  const verifier = base64url(crypt.getRandomValues(new Uint8Array(32)));
  const state = base64url(crypt.getRandomValues(new Uint8Array(32)));
  const challenge = base64url(new Uint8Array(await crypt.subtle.digest(
    'SHA-256', new TextEncoder().encode(verifier))));
  const tx: Transaction = { ...config, verifier, state, createdAt: now };
  storage.setItem(TRANSACTION, JSON.stringify(tx));
  const url = new URL(config.issuer + '/protocol/openid-connect/auth');
  url.search = new URLSearchParams({
    response_type: 'code', client_id: config.clientId, redirect_uri: config.redirectUri,
    scope: 'openid', state, code_challenge: challenge, code_challenge_method: 'S256',
  }).toString();
  return url.href;
}

export function hasCallback(url: URL): boolean {
  return ['code', 'state', 'iss', 'error', 'session_state'].some((key) => url.searchParams.has(key))
    || url.hash !== '';
}

export interface ApiSession {
  expiresAt: number;
  token: () => string | undefined;
  clear: () => void;
}

export async function finishLogin(config: SsoConfig, callback: URL, storage: Storage,
                                  fetcher: typeof fetch, clock = Date.now): Promise<ApiSession> {
  // One-time transaction, consumed even on a failed or duplicate callback.
  const raw = storage.getItem(TRANSACTION);
  storage.removeItem(TRANSACTION);
  try {
    if (!raw || raw.length > 4096 || callback.origin + callback.pathname !== config.redirectUri
        || callback.hash || callback.searchParams.has('error')) throw failure();
    const tx = JSON.parse(raw) as Transaction;
    const one = (key: string) => {
      const values = callback.searchParams.getAll(key);
      if (values.length !== 1 || !values[0]) throw failure();
      return values[0];
    };
    const code = one('code');
    const started = clock();
    if (tx.issuer !== config.issuer || tx.clientId !== config.clientId
        || tx.redirectUri !== config.redirectUri || !NONCE.test(tx.state) || !NONCE.test(tx.verifier)
        || !Number.isSafeInteger(tx.createdAt) || started < tx.createdAt || started - tx.createdAt > MAX_AGE_MS
        || one('state') !== tx.state || one('iss') !== config.issuer
        || code.length > 4096 || !/^[A-Za-z0-9._~-]+$/.test(code)) throw failure();
    const response = await fetcher(config.issuer + '/protocol/openid-connect/token', {
      method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', Accept: 'application/json' },
      body: new URLSearchParams({ grant_type: 'authorization_code', client_id: config.clientId,
        redirect_uri: config.redirectUri, code, code_verifier: tx.verifier }),
    });
    if (!response.ok) throw failure();
    const result = await response.json() as { access_token?: unknown; token_type?: unknown; expires_in?: unknown };
    if (typeof result.access_token !== 'string' || result.access_token.length > 16_384
        || !/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(result.access_token)
        || typeof result.token_type !== 'string' || result.token_type.toLowerCase() !== 'bearer'
        || typeof result.expires_in !== 'number' || !Number.isSafeInteger(result.expires_in)
        || result.expires_in < 1 || result.expires_in > 900) throw failure();
    let access: string | undefined = result.access_token;
    const expiresAt = started + result.expires_in * 1000;
    if (clock() >= expiresAt) throw failure();
    return {
      expiresAt,
      token: () => clock() < expiresAt ? access : undefined,
      clear: () => { access = undefined; },
    };
  } catch {
    // Never expose token endpoint bodies, authorization codes or provider errors.
    throw failure();
  }
}
