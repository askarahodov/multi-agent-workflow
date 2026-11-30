/** Project-scoped read-only IAM catalog; never an authorization boundary. */
import { useEffect, useState } from 'react';
import { ProblemDetailsError } from '../../api/client';
import type { ApiAdapter, CursorPage, IamEnvironment, IamRepository } from '../../api/types';
import { Button, Card } from '../../components';

type Kind = 'repository' | 'environment';
type Item = IamRepository | IamEnvironment;
type Result =
  | { status: 'ready'; page: CursorPage<Item> }
  | { status: 'unavailable' | 'denied' | 'error' };
interface Snapshot {
  api: ApiAdapter;
  projectId: string;
  after: string | undefined;
  revision: number;
  result: Result;
}

function CatalogPage({ api, projectId, kind }: { api: ApiAdapter; projectId: string; kind: Kind }) {
  const [after, setAfter] = useState<string | undefined>();
  const [revision, setRevision] = useState(0);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const available = kind === 'repository' ? !!api.listIamRepositories : !!api.listIamEnvironments;
  useEffect(() => {
    let active = true;
    const publish = (result: Result) => {
      if (active) setSnapshot({ api, projectId, after, revision, result });
    };
    async function load() {
      try {
        const params = { projectId, after, limit: 50 };
        const page = kind === 'repository'
          ? await api.listIamRepositories?.(params)
          : await api.listIamEnvironments?.(params);
        if (!page) {
          publish({ status: 'unavailable' });
          return;
        }
        // Reject inconsistent responses rather than render another project's data.
        if (!Array.isArray(page.items) || page.items.some((item) => item.project_id !== projectId)
            || (page.next_cursor != null && (typeof page.next_cursor !== 'string'
              || page.next_cursor === after || !page.items.length))) {
          publish({ status: 'error' });
          return;
        }
        publish({ status: 'ready', page });
      } catch (error) {
        const status = error instanceof ProblemDetailsError ? error.status : 0;
        publish({ status: status === 401 || status === 403 ? 'denied'
          : status === 404 ? 'unavailable' : 'error' });
      }
    }
    void load();
    return () => { active = false; };
  }, [api, projectId, kind, after, revision]);

  // A stale promise or previous selection must not flash data before effect cleanup.
  const result = snapshot?.api === api && snapshot.projectId === projectId
    && snapshot.after === after && snapshot.revision === revision ? snapshot.result : null;
  const refresh = () => { setAfter(undefined); setRevision((value) => value + 1); };
  return (
    <Card title={kind === 'repository' ? 'Репозитории IAM' : 'Окружения IAM'}>
      {!available || result?.status === 'unavailable' ? (
        <p>Каталог IAM недоступен в текущем режиме.</p>
      ) : !result ? (
        <p role="status">Загрузка каталога…</p>
      ) : result.status === 'denied' ? (
        <p role="alert">Доступ к каталогу запрещён.</p>
      ) : result.status === 'error' ? (
        <p role="alert">Не удалось загрузить каталог.</p>
      ) : result.status === 'ready' ? (
        <>
          {result.page.items.length === 0 ? <p>Нет записей в каталоге.</p> : (
            <ul>
              {result.page.items.map((item) => (
                <li key={item.id}>
                  {'provider' in item ? (
                    <><strong>{item.provider} / {item.instance}</strong> · {item.external_id}</>
                  ) : <strong>{item.name}</strong>}
                  {' · '}{item.id}
                </li>
              ))}
            </ul>
          )}
          {result.page.next_cursor ? (
            <Button onClick={() => setAfter(result.page.next_cursor ?? undefined)}>Следующая страница</Button>
          ) : null}
        </>
      ) : null}
      {available ? <Button onClick={refresh}>Обновить каталог</Button> : null}
    </Card>
  );
}

export default function ProjectIamCatalog({ api, projectId }: { api: ApiAdapter; projectId: string }) {
  return (
    <section aria-label="Каталог IAM проекта" style={{ display: 'grid', gap: 'var(--space-3)', marginBlockStart: 'var(--space-4)' }}>
      <p>Только чтение. Наличие записи не даёт разрешения на запуск или развёртывание.</p>
      <CatalogPage key={projectId + ':repository'} api={api} projectId={projectId} kind="repository" />
      <CatalogPage key={projectId + ':environment'} api={api} projectId={projectId} kind="environment" />
    </section>
  );
}
