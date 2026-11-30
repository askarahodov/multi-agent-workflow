import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { HttpAdapter, MockAdapter, ProblemDetailsError } from '../../api/client';
import type { CursorPage, IamRepository } from '../../api/types';
import ProjectIamCatalog from './ProjectIamCatalog';

afterEach(cleanup);

const repo = (id: string, project_id: string): IamRepository => ({
  id, project_id, provider: 'github', instance: 'corp', external_id: id + '-external',
});
const page = (items: IamRepository[], next_cursor: string | null = null): CursorPage<IamRepository> =>
  ({ items, next_cursor });

it('does not fabricate catalog data in offline mode', () => {
  render(<ProjectIamCatalog api={new MockAdapter()} projectId="a" />);
  expect(screen.getAllByText('Каталог IAM недоступен в текущем режиме.')).toHaveLength(2);
});

it('paginates through server scopes and clears data on revocation', async () => {
  const api = new HttpAdapter({ baseUrl: '/api/v1' });
  const list = vi.spyOn(api, 'listIamRepositories')
    .mockResolvedValueOnce(page([repo('first', 'a')], 'first'))
    .mockResolvedValueOnce(page([repo('second', 'a')]))
    .mockRejectedValueOnce(new ProblemDetailsError({ status: 403, detail: 'private error text' }));
  vi.spyOn(api, 'listIamEnvironments').mockResolvedValue({ items: [], next_cursor: null });
  render(<ProjectIamCatalog api={api} projectId="a" />);
  expect(await screen.findByText(/first-external/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Следующая страница' }));
  expect(await screen.findByText(/second-external/)).toBeInTheDocument();
  expect(screen.queryByText(/first-external/)).not.toBeInTheDocument();
  expect(list).toHaveBeenNthCalledWith(2, { projectId: 'a', after: 'first', limit: 50 });
  fireEvent.click(screen.getAllByRole('button', { name: 'Обновить каталог' })[0]);
  expect(await screen.findByText('Доступ к каталогу запрещён.')).toBeInTheDocument();
  expect(screen.queryByText(/second-external|private error text/)).not.toBeInTheDocument();
});

it('ignores late responses after a project switch and rejects foreign records', async () => {
  const api = new HttpAdapter({ baseUrl: '/api/v1' });
  let resolve!: (value: CursorPage<IamRepository>) => void;
  vi.spyOn(api, 'listIamRepositories')
    .mockReturnValueOnce(new Promise((done) => { resolve = done; }))
    .mockResolvedValueOnce(page([repo('foreign', 'a')]));
  vi.spyOn(api, 'listIamEnvironments').mockResolvedValue({ items: [], next_cursor: null });
  const { rerender } = render(<ProjectIamCatalog api={api} projectId="a" />);
  rerender(<ProjectIamCatalog api={api} projectId="b" />);
  expect(await screen.findByText('Не удалось загрузить каталог.')).toBeInTheDocument();
  await act(async () => { resolve(page([repo('late', 'a')])); });
  const region = screen.getByRole('region', { name: 'Каталог IAM проекта' });
  expect(within(region).queryByText(/foreign-external|late-external/)).not.toBeInTheDocument();
});
