"""Read-only query helpers for the orchestration engine."""

from __future__ import annotations

from typing import List, Optional

from sqlalchemy import select

from sqlalchemy.ext.asyncio import async_sessionmaker

from .errors import NotFoundError, StateTransitionError

from .models import (
    Agent,
    Contract,
    Project,
    Task,
    TaskAttempt,
    TaskGitEvidence,
    TaskReconciliation,
    RunReleaseApproval,
    SagaEvent,
    WorkflowRun,
    Workspace,
)
from .services.cursor import apply_keyset_predicate, fetch_one_more, split_page


class OrchestrationQueries:
    """Thin read-only facade over the orchestration store."""

    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._sf = session_factory

    async def get_quarantined_attempts(self, task_id: str) -> tuple[Task, list[TaskAttempt]]:
        """Resolve scope ONLY from an actual quarantined task in the engine DB."""
        async with self._sf() as session:
            task = await session.get(Task, task_id)
            if task is None:
                raise NotFoundError("Task not found")
            if task.status != "blocked":
                raise StateTransitionError("Task is not a recovery quarantine")
            event = await session.scalar(
                select(SagaEvent.id).where(
                    SagaEvent.aggregate_type == "task",
                    SagaEvent.aggregate_id == task_id,
                    SagaEvent.event_type == "task.recovery_quarantined",
                ).limit(1)
            )
            if event is None:
                raise StateTransitionError("Task is not a recovery quarantine")
            attempts = (await session.scalars(
                select(TaskAttempt).where(
                    TaskAttempt.task_id == task_id,
                    TaskAttempt.status == "interrupted",
                ).order_by(TaskAttempt.attempt_number).limit(51)
            )).all()
            if not attempts or len(attempts) > 50:
                raise StateTransitionError("Recovery attempt count is invalid")
            return task, list(attempts)

    async def get_reconciliation(self, task_id: str) -> TaskReconciliation:
        async with self._sf() as session:
            record = await session.get(TaskReconciliation, task_id)
            if record is None:
                raise NotFoundError("Reconciliation not found")
            return record

    async def list_recovery_quarantine(
        self, limit: int = 100, run_id: Optional[str] = None,
    ) -> List[Task]:
        """Admin queue filtered before LIMIT, with no duplicate event rows."""
        if not 1 <= limit <= 200:
            raise ValueError("Invalid recovery queue limit")
        async with self._sf() as session:
            # EXISTS avoids multiple saga events consuming slots from LIMIT.
            quarantined = select(SagaEvent.id).where(
                SagaEvent.aggregate_type == "task",
                SagaEvent.aggregate_id == Task.id,
                SagaEvent.event_type == "task.recovery_quarantined",
            ).exists()
            statement = select(Task).where(Task.status == "blocked", quarantined)
            if run_id is not None:
                statement = statement.where(Task.workflow_run_id == run_id)
            tasks = await session.scalars(
                statement.order_by(Task.created_at, Task.id).limit(limit)
            )
            return list(tasks.all())

    async def get_project(self, project_id: str) -> Project:
        async with self._sf() as session:
            obj = await session.get(Project, project_id)
            if obj is None:
                raise NotFoundError(f"Project {project_id} not found")
            return obj

    async def get_run_release_approval(self, run_id: str, *, required: bool) -> dict:
        """Read-only verified release receipt; no operator credential in response."""
        async with self._sf() as session:
            run = await session.get(WorkflowRun, run_id)
            if run is None:
                raise NotFoundError("Workflow run not found")
            # Historical approvals remain durable, but disabling the release
            # gate must never publish a stale approval as current authority.
            # This invariant belongs on the API, not just in the browser UI.
            receipt = await session.get(RunReleaseApproval, run_id) if required else None
            return {
                "run_id": run.id,
                "required": required,
                "status": (
                    "not_configured" if not required
                    else "approved" if receipt is not None
                    else "pending"
                ),
                "approved_at": receipt.approved_at if receipt is not None else None,
            }

    async def get_run(self, run_id: str) -> WorkflowRun:
        async with self._sf() as session:
            obj = await session.get(WorkflowRun, run_id)
            if obj is None:
                raise NotFoundError(f"Run {run_id} not found")
            return obj

    async def get_contract(self, contract_id: str) -> Contract:
        async with self._sf() as session:
            obj = await session.get(Contract, contract_id)
            if obj is None:
                raise NotFoundError(f"Contract {contract_id} not found")
            return obj

    async def get_agent(self, agent_id: str) -> Agent:
        async with self._sf() as session:
            obj = await session.get(Agent, agent_id)
            if obj is None:
                raise NotFoundError(f"Agent {agent_id} not found")
            return obj

    async def get_git_evidence(self, task_id: str) -> list[TaskGitEvidence]:
        async with self._sf() as session:
            task = await session.get(Task, task_id)
            if task is None:
                raise NotFoundError("Task not found")
            result = await session.scalars(
                select(TaskGitEvidence)
                .where(TaskGitEvidence.task_id == task_id)
                .order_by(TaskGitEvidence.created_at.desc())
            )
            return list(result.all())

    async def get_task(self, task_id: str) -> Task:
        async with self._sf() as session:
            obj = await session.get(Task, task_id)
            if obj is None:
                raise NotFoundError(f"Task {task_id} not found")
            return obj

    async def list_projects(self, project_ids: frozenset[str] | None = None) -> List[Project]:
        async with self._sf() as session:
            stmt = select(Project).order_by(Project.created_at.desc())
            if project_ids is not None:
                stmt = stmt.where(Project.id.in_(project_ids))
            rows = await session.scalars(stmt)
            return list(rows.all())

    async def list_runs(
        self, project_id: Optional[str] = None, status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[WorkflowRun]:
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000):
            raise ValueError("Invalid run query limit")
        async with self._sf() as session:
            stmt = select(WorkflowRun)
            if project_id is not None:
                stmt = stmt.where(WorkflowRun.project_id == project_id)
            if status is not None:
                stmt = stmt.where(WorkflowRun.status == status)
            stmt = stmt.order_by(WorkflowRun.created_at.desc())
            if limit is not None:
                stmt = stmt.limit(limit)
            rows = await session.scalars(stmt)
            return list(rows.all())

    async def list_runs_page(
        self,
        after: Optional[str] = None,
        limit: int = 50,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        project_ids: frozenset[str] | None = None,
    ) -> tuple[list[WorkflowRun], Optional[str]]:
        """Cursor-paged variant of :meth:`list_runs` (ADR-101 CursorPage)."""
        async with self._sf() as session:
            stmt = select(WorkflowRun)
            if project_id is not None:
                stmt = stmt.where(WorkflowRun.project_id == project_id)
            if status is not None:
                stmt = stmt.where(WorkflowRun.status == status)
            if project_ids is not None:
                stmt = stmt.where(WorkflowRun.project_id.in_(project_ids))
            stmt = apply_keyset_predicate(
                stmt, WorkflowRun.created_at, WorkflowRun.id, after
            )
            stmt = stmt.order_by(
                WorkflowRun.created_at.desc(), WorkflowRun.id.desc()
            )
            stmt = fetch_one_more(stmt, limit)
            rows = list((await session.scalars(stmt)).all())
            page, next_cursor = split_page(
                rows, limit, lambda r: (r.created_at, r.id)
            )
            for r in page:
                session.expunge(r)
            return page, next_cursor

    async def list_workspaces(self, project_id: Optional[str] = None,
                              project_ids: frozenset[str] | None = None) -> List[Workspace]:
        async with self._sf() as session:
            stmt = select(Workspace)
            if project_id is not None:
                stmt = stmt.where(Workspace.project_id == project_id)
            if project_ids is not None:
                stmt = stmt.where(Workspace.project_id.in_(project_ids))
            stmt = stmt.order_by(Workspace.created_at.desc())
            rows = await session.scalars(stmt)
            return list(rows.all())

    async def list_contracts(self, project_ids: frozenset[str] | None = None) -> List[Contract]:
        async with self._sf() as session:
            stmt = select(Contract).order_by(Contract.created_at.desc())
            if project_ids is not None:
                stmt = stmt.where(Contract.project_id.in_(project_ids))
            rows = await session.scalars(stmt)
            return list(rows.all())

    async def list_agents(self) -> List[Agent]:
        async with self._sf() as session:
            stmt = select(Agent).order_by(Agent.created_at.desc())
            rows = await session.scalars(stmt)
            return list(rows.all())

    async def list_tasks(self, run_id: str, limit: Optional[int] = None) -> List[Task]:
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000):
            raise ValueError("Invalid task query limit")
        async with self._sf() as session:
            stmt = select(Task)
            stmt = stmt.where(Task.workflow_run_id == run_id)
            stmt = stmt.order_by(Task.priority.desc(), Task.created_at)
            if limit is not None:
                stmt = stmt.limit(limit)
            rows = await session.scalars(stmt)
            return list(rows.all())

    async def list_tasks_page(
        self, run_id: str, after: Optional[str] = None, limit: int = 50
    ) -> tuple[list[Task], Optional[str]]:
        """Cursor-paged variant of :meth:`list_tasks` (ADR-101 CursorPage)."""
        async with self._sf() as session:
            stmt = select(Task).where(Task.workflow_run_id == run_id)
            stmt = apply_keyset_predicate(stmt, Task.created_at, Task.id, after)
            stmt = stmt.order_by(Task.created_at.desc(), Task.id.desc())
            stmt = fetch_one_more(stmt, limit)
            rows = list((await session.scalars(stmt)).all())
            page, next_cursor = split_page(rows, limit, lambda t: (t.created_at, t.id))
            for r in page:
                session.expunge(r)
            return page, next_cursor

    async def list_attempts(self, task_id: str) -> List[TaskAttempt]:
        async with self._sf() as session:
            stmt = select(TaskAttempt)
            stmt = stmt.where(TaskAttempt.task_id == task_id)
            stmt = stmt.order_by(TaskAttempt.attempt_number)
            rows = await session.scalars(stmt)
            return list(rows.all())