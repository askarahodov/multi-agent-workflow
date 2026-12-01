"""Opt-in IAM fence for native worker control-plane transactions (#323).

The same transaction lock used by operator IAM snapshot changes serializes
revocation with claim/lease/terminal writes. This is NOT a tool I/O fence,
workspace sandbox, secret broker, or authorization to deploy.
"""
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from fastapi import HTTPException

from .db import acquire_schema_lock
from .models import (
    Contract, IamIdentity, IamMembership, IamOidcBinding, IamOrganization,
    IamProjectBinding, IamTeam, Project, Task, TaskAttempt, WorkflowRun, Workspace,
)
from .native_claim_policy import is_pinned_task
from .project_iam import denied


async def require_worker_transaction(session, policy, principal, agent_id, *,
                                     task_id=None, attempt_id=None):
    """Call before reading/mutating attempt state; lock until transaction ends."""
    entry = next((row for row in policy.assignments
                  if row.key_sha256 == principal and row.agent_id == agent_id), None)
    if entry is None:
        raise denied()
    projects = {scope.project_id for scope in entry.scopes}
    if len(projects) != 1:
        raise denied()
    project_id = next(iter(projects))
    try:
        conn = await session.connection()
        if conn.dialect.name == "sqlite":
            await session.execute(text("BEGIN IMMEDIATE"))
        elif conn.dialect.name == "postgresql":
            await acquire_schema_lock(conn)
        else:
            raise denied()
        identity = await session.scalar(select(IamIdentity).where(
            IamIdentity.key_sha256 == principal, IamIdentity.kind == "agent",
            IamIdentity.active == 1,
            ~select(IamOidcBinding.identity_id).where(
                IamOidcBinding.identity_id == IamIdentity.id).exists(),
        ))
        if identity is None:
            raise denied()
        grants = (await session.scalars(select(IamMembership).where(
            IamMembership.identity_id == identity.id))).all()
        if (len(grants) != 1 or grants[0].scope_kind != "project"
                or grants[0].role != "agent" or grants[0].scope_id != project_id):
            raise denied()
        bound = await session.scalar(select(IamProjectBinding.project_id)
            .join(Project, Project.id == IamProjectBinding.project_id)
            .join(IamTeam, IamTeam.id == IamProjectBinding.team_id)
            .join(IamOrganization, IamOrganization.id == IamTeam.organization_id)
            .where(IamProjectBinding.project_id == project_id))
        if bound is None:
            raise denied()
        attempt = None
        if attempt_id is not None:
            attempt = await session.get(TaskAttempt, attempt_id)
            if (attempt is None or attempt.agent_id != agent_id
                    or (task_id is not None and task_id != attempt.task_id)):
                raise denied()
            task_id = attempt.task_id
        task = await session.get(Task, task_id) if task_id is not None else None
        if task is None or not is_pinned_task(task.input_data):
            raise denied()
        run = await session.get(WorkflowRun, task.workflow_run_id)
        if run is None or run.project_id != project_id:
            raise denied()
        contract = await session.get(Contract, task.contract_id) if task.contract_id else None
        if contract is None or contract.project_id != project_id:
            raise denied()
        if run.workspace_id is not None:
            workspace = await session.get(Workspace, run.workspace_id)
            if workspace is None or workspace.project_id != project_id:
                raise denied()
        if attempt is not None and (
            not is_pinned_task(attempt.input_data)
            or attempt.input_data["workflow_agent_reference"] != task.input_data["workflow_agent_reference"]
        ):
            raise denied()
        policy.require(task, run, agent_id, principal, leased=True)
    except SQLAlchemyError:
        raise HTTPException(503, "Worker authority unavailable", headers={"Cache-Control": "no-store"}) from None
