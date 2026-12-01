import React from 'react';
import ReactDOM from 'react-dom/client';

import App from './App';
import SsoProjectPortal from './mvp/sections/SsoProjectPortal';
import { finishLogin, hasCallback, readSsoConfig, type ApiSession } from './api/browserSso';
import { I18nProvider } from './i18n';
import { ToastProvider } from './components';
// Design tokens + global baseline (ADR-110 §3.1) are loaded once here.
import './styles/tokens.css';
import './styles/global.css';

const root = ReactDOM.createRoot(document.getElementById('root')!);

// Bootstrap once, outside StrictMode, so a one-time authorization code
// cannot be redeemed twice. Legacy mode is unchanged when not configured.
async function bootstrap() {
  const page = new URL(window.location.href);
  try {
    const config = readSsoConfig(import.meta.env.VITE_IAM_SSO_ISSUER,
      import.meta.env.VITE_IAM_SSO_CLIENT_ID, page);
    if (!config) {
      root.render(<React.StrictMode><App /></React.StrictMode>);
      return;
    }
    let initialSession: ApiSession | null = null;
    let failed = false;
    if (hasCallback(page)) {
      // Remove callback credentials before exchange or rendering any app UI.
      window.history.replaceState(null, '', config.redirectUri);
      try {
        initialSession = await finishLogin(config, page, sessionStorage, window.fetch.bind(window));
      } catch {
        failed = true;
      }
    }
    root.render(<React.StrictMode><I18nProvider><ToastProvider>
      <SsoProjectPortal config={config} initialSession={initialSession} failed={failed} />
    </ToastProvider></I18nProvider></React.StrictMode>);
  } catch {
    root.render(<main role="alert">Конфигурация SSO недействительна. Обратитесь к администратору.</main>);
  }
}
void bootstrap();
