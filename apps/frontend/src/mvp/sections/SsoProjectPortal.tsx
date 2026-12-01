/** Bounded SSO portal: no global admin, provider, or execution UI. */
import { useEffect, useMemo, useState } from 'react';
import { createApiAdapter } from '../../api/client';
import type { ProjectResponse } from '../../api/types';
import { Button, Card } from '../../components';
import { beginLogin, type ApiSession, type SsoConfig } from '../../api/browserSso';
import ProjectIamCatalog from './ProjectIamCatalog';

export default function SsoProjectPortal({ config, initialSession, failed }: {
  config: SsoConfig; initialSession: ApiSession | null; failed: boolean;
}) {
  const [session, setSession] = useState(initialSession);
  const [error, setError] = useState(failed);
  const [busy, setBusy] = useState(false);
  const [projects, setProjects] = useState<ProjectResponse[] | null>(null);
  const [projectId, setProjectId] = useState('');
  const [revision, setRevision] = useState(0);
  const api = useMemo(() => createApiAdapter({ tokenProvider: () => session?.token() }), [session]);

  useEffect(() => {
    if (!session) return;
    const expire = () => {
      if (Date.now() >= session.expiresAt) {
        session.clear();
        setSession(null);
      }
    };
    const timer = window.setTimeout(expire, Math.max(0, session.expiresAt - Date.now()));
    window.addEventListener('focus', expire);
    document.addEventListener('visibilitychange', expire);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener('focus', expire);
      document.removeEventListener('visibilitychange', expire);
    };
  }, [session]);

  useEffect(() => {
    if (!session) return;
    let active = true;
    api.listProjects().then((items) => {
      if (active) setProjects(items);
    }, () => {
      if (active) {
        session.clear();
        setSession(null);
        setError(true);
      }
    });
    return () => { active = false; };
  }, [api, session, revision]);

  async function login() {
    setBusy(true);
    setError(false);
    try {
      window.location.assign(await beginLogin(config, sessionStorage, crypto));
    } catch {
      setError(true);
      setBusy(false);
    }
  }

  function logout() {
    session?.clear();
    setSession(null);
    setProjects(null);
    setProjectId('');
  }

  return (
    <main style={{ maxWidth: '960px', margin: 'var(--space-4) auto', padding: 'var(--space-4)' }}>
      <h1>Портал проектов IAM</h1>
      {!session ? (
        <Card title="Вход через SSO">
          {error ? <p role="alert">Не удалось войти или получить доступ к проектам.</p> : null}
          <Button disabled={busy} onClick={() => void login()}>Войти через Keycloak</Button>
        </Card>
      ) : (
        <>
          <Button onClick={logout}>Выйти из приложения</Button>
          <Card title="Доступные проекты">
            <Button onClick={() => { setProjectId(''); setProjects(null); setRevision((value) => value + 1); }}>
              Обновить проекты
            </Button>
            {!projects ? <p role="status">Загрузка проектов…</p> : !projects.length ? (
              <p>Нет доступных проектов.</p>
            ) : (
              <label>Проект
                <select value={projectId} onChange={(event) => setProjectId(event.target.value)}>
                  <option value="">Выберите проект</option>
                  {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
                </select>
              </label>
            )}
          </Card>
          {projectId && projects?.some((project) => project.id === projectId) ? (
            <ProjectIamCatalog key={projectId} api={api} projectId={projectId} />
          ) : null}
          <p>Только чтение. Выход завершает локальную сессию приложения, не сессию Keycloak.</p>
        </>
      )}
    </main>
  );
}
