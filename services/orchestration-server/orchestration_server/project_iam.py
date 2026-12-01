"""Fail-closed corporate project access for the orchestration API (#323).

Global API-key roles remain necessary, never sufficient in enforced mode.
Membership is read from the authoritative DB for every request and stream
reauthorization. Only explicitly implemented routes are tenant-accessible.
No OIDC assertion, deployment privilege, worker claim or QA approval is
created by these grants.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import re
import time

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from shared import auth_middleware as auth_policy
from shared.auth_middleware import AuthContext, Role
from .models import (
    IamIdentity, IamMembership, IamOrganization, IamProjectBinding, IamTeam, IamOidcBinding, IamRepository, IamEnvironment,
    Project, WorkflowDefinition, WorkflowRun, Task,
)

from .oidc import OidcContext, ticket_subject as oidc_ticket_subject

LOG = logging.getLogger(__name__)
EDIT_ROLES = frozenset({"org-admin", "team-lead", "engineer"})
SCOPE_ROLES = {
    "platform": frozenset({"platform-admin"}),
    "organization": frozenset({"org-admin"}),
    "team": frozenset({"team-lead", "engineer", "auditor"}),
    "project": frozenset({"team-lead", "engineer", "auditor", "service", "agent"}),
}
RUN_READ = re.compile(r"/workflows/runs/([^/]+)(?:/(?:tasks|release-approval))?")
TASK_READ = re.compile(r"/tasks/([^/]+)(?:/(?:attempts|git-evidence|qa-attestation))?")
DEFINITION_READ = re.compile(r"/workflows/definitions/([^/]+)(?:/versions)?")
STREAM = re.compile(r"/workflows/runs/([^/]+)/(events|stream-tickets)")
LISTS = frozenset({"/projects", "/workspaces", "/contracts", "/workflows/runs", "/workflows/definitions"})
CATALOG_READ = re.compile(r"/iam/(repositories|environments)(?:/([^/]+))?")
PUBLIC = frozenset({"/health", "/docs", "/openapi.json", "/redoc", "/docs/oauth2-redirect"})


def digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def ticket_subject(auth: AuthContext) -> str:
    if isinstance(auth, OidcContext):
        return oidc_ticket_subject(auth)
    if not auth.api_key:
        raise PermissionError("missing authenticated credential")
    return "iam-" + digest(auth.api_key)


def resolve_ticket_subject(principal: str) -> AuthContext | None:
    if not auth_policy.AUTH_ENABLED or not re.fullmatch(r"iam-[a-f0-9]{64}", principal):
        return None
    for key in auth_policy.READ_API_KEYS | auth_policy.WRITE_API_KEYS | auth_policy.ADMIN_API_KEYS:
        if "iam-" + digest(key) == principal:
            roles = auth_policy.resolve_api_key_roles(key)
            if Role.READ in roles:
                return AuthContext(api_key=key, roles=roles, subject=principal)
    return None


@dataclass(frozen=True)
class Access:
    identity_id: str
    platform: bool
    read_projects: frozenset[str]
    write_projects: frozenset[str]
    identity_kind: str = "human"

    @property
    def project_filter(self) -> frozenset[str] | None:
        return None if self.platform else self.read_projects


def denied() -> HTTPException:
    LOG.warning("project_iam access_denied")
    return HTTPException(403, "Project access denied", headers={"Cache-Control": "no-store"})


class ProjectIam:
    def __init__(self, session_factory, worker_policy=None):
        self._sf = session_factory
        self._worker_policy = worker_policy

    async def access(self, auth: AuthContext) -> Access:
        if not auth_policy.AUTH_ENABLED or Role.READ not in auth.roles:
            raise denied()
        oidc = isinstance(auth, OidcContext)
        if (oidc and time.time() >= auth.expires_at) or (not oidc and not auth.api_key):
            raise denied()
        try:
            async with self._sf() as session:
                if oidc:
                    stmt = (select(IamIdentity).join(IamOidcBinding,
                            IamOidcBinding.identity_id == IamIdentity.id)
                            .where(IamOidcBinding.subject_sha256 == auth.subject_sha256,
                                   IamIdentity.active == 1, IamIdentity.kind == "human"))
                else:
                    stmt = select(IamIdentity).where(
                        IamIdentity.key_sha256 == digest(auth.api_key), IamIdentity.active == 1,
                        ~select(IamOidcBinding.identity_id).where(
                            IamOidcBinding.identity_id == IamIdentity.id).exists()
                    )
                identity = await session.scalar(stmt)
                if identity is None or identity.kind not in {"human", "service", "agent"}:
                    raise denied()
                grants = list((await session.scalars(select(IamMembership).where(
                    IamMembership.identity_id == identity.id
                ))).all())
                if identity.kind != "human":
                    if (len(grants) != 1 or grants[0].scope_kind != "project"
                            or grants[0].role != identity.kind or Role.ADMIN in auth.roles):
                        raise denied()
                elif any(g.role in {"service", "agent"} for g in grants):
                    raise denied()
                if any(g.role not in SCOPE_ROLES.get(g.scope_kind, ()) for g in grants):
                    raise denied()
                platform = (not oidc and identity.kind == "human" and Role.ADMIN in auth.roles
                            and any(g.scope_kind == "platform" and g.scope_id == "platform"
                                    and g.role == "platform-admin" for g in grants))
                if platform:
                    return Access(identity.id, True, frozenset(), frozenset())
                # Ignore orphaned bindings, including old SQLite installations
                # where FK enforcement was not enabled.
                bindings = (await session.execute(
                    select(IamProjectBinding.project_id, IamTeam.id, IamOrganization.id)
                    .select_from(IamProjectBinding)
                    .join(Project, Project.id == IamProjectBinding.project_id)
                    .join(IamTeam, IamTeam.id == IamProjectBinding.team_id)
                    .join(IamOrganization, IamOrganization.id == IamTeam.organization_id)
                )).all()
                by_scope = {(g.scope_kind, g.scope_id): g.role for g in grants}
                read, write = set(), set()
                for project, team, org in bindings:
                    roles = {by_scope.get(("organization", org)), by_scope.get(("team", team)),
                             by_scope.get(("project", project))}
                    if roles - {None}:
                        read.add(project)
                        if Role.WRITE in auth.roles and roles & EDIT_ROLES:
                            write.add(project)
                if not read:
                    raise denied()
                return Access(identity.id, False, frozenset(read), frozenset(write), identity.kind)
        except SQLAlchemyError:
            LOG.error("project_iam authority_unavailable")
            raise HTTPException(503, "Project authority unavailable", headers={"Cache-Control": "no-store"}) from None

    @staticmethod
    def require_project(access: Access, project_id: str | None, *, write=False) -> None:
        if access.platform:
            return
        if not project_id or project_id not in (access.write_projects if write else access.read_projects):
            raise denied()

    async def object_project(self, kind: str, object_id: str) -> str | None:
        try:
            async with self._sf() as session:
                if kind == "run":
                    stmt = select(WorkflowRun.project_id).where(WorkflowRun.id == object_id)
                elif kind == "task":
                    stmt = (select(WorkflowRun.project_id)
                            .join(Task, Task.workflow_run_id == WorkflowRun.id)
                            .where(Task.id == object_id))
                elif kind == "definition":
                    stmt = select(WorkflowDefinition.project_id).where(WorkflowDefinition.id == object_id)
                else:
                    raise denied()
                return await session.scalar(stmt)
        except SQLAlchemyError:
            LOG.error("project_iam authority_unavailable")
            raise HTTPException(503, "Project authority unavailable", headers={"Cache-Control": "no-store"}) from None

    async def list_catalog(self, auth: AuthContext, kind: str, *, project_id: str | None,
                           after: str | None, limit: int):
        """Filter by current membership in SQL before applying an ID cursor."""
        model = {"repository": IamRepository, "environment": IamEnvironment}.get(kind)
        if model is None or type(limit) is not int or not 1 <= limit <= 200:
            raise denied()
        if after is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,35}", after):
            raise HTTPException(422, "Invalid catalog cursor")
        access = await self.access(auth)
        try:
            async with self._sf() as session:
                stmt = (select(model).join(IamProjectBinding,
                        model.project_id == IamProjectBinding.project_id)
                        .join(Project, Project.id == model.project_id))
                if not access.platform:
                    stmt = stmt.where(model.project_id.in_(access.read_projects))
                if project_id is not None:
                    stmt = stmt.where(model.project_id == project_id)
                if after is not None:
                    stmt = stmt.where(model.id > after)
                rows = list((await session.scalars(stmt.order_by(model.id).limit(limit + 1))).all())
                page = rows[:limit]
                return {"items": page, "next_cursor": page[-1].id if len(rows) > limit else None}
        except SQLAlchemyError:
            LOG.error("project_iam authority_unavailable")
            raise HTTPException(503, "Project authority unavailable", headers={"Cache-Control": "no-store"}) from None

    async def read_catalog(self, auth: AuthContext, kind: str, resource_id: str):
        """Resolve a catalog object only with current project membership.

        Shared read boundary for HTTP and future consumers; not an execution
        grant or authorization to obtain credentials.
        """
        model = {"repository": IamRepository, "environment": IamEnvironment}.get(kind)
        if model is None:
            raise denied()
        access = await self.access(auth)
        try:
            async with self._sf() as session:
                stmt = (select(model).join(IamProjectBinding,
                        model.project_id == IamProjectBinding.project_id)
                        .join(Project, Project.id == model.project_id)
                        .where(model.id == resource_id))
                if not access.platform:
                    stmt = stmt.where(model.project_id.in_(access.read_projects))
                obj = await session.scalar(stmt)
                if obj is None:
                    raise denied()
                return obj
        except SQLAlchemyError:
            LOG.error("project_iam authority_unavailable")
            raise HTTPException(503, "Project authority unavailable", headers={"Cache-Control": "no-store"}) from None

    async def can_read_run(self, auth: AuthContext, run_id: str) -> bool:
        try:
            access = await self.access(auth)
            project_id = await self.object_project("run", run_id)
            if project_id is None:
                return False
            self.require_project(access, project_id)
            return True
        except HTTPException as exc:
            if exc.status_code == 403:
                return False
            raise

    async def authorize_http(self, request, auth: AuthContext, path: str) -> Access | None:
        if request.method == "GET" and path in PUBLIC:
            return None
        stream = STREAM.fullmatch(path)
        # Exact SSE handler redeems the ticket and uses the same membership
        # resolver before yielding any event.
        if (request.method == "GET" and stream and stream[2] == "events"
                and auth.subject == "stream-ticket-pending"):
            return None
        if any(name.lower().replace("-", "_") == "api_key" for name in request.query_params):
            raise denied()
        access = await self.access(auth)
        if access.platform:
            return access
        if request.method == "GET":
            if path in LISTS or CATALOG_READ.fullmatch(path):
                return access
            for kind, pattern in (("run", RUN_READ), ("task", TASK_READ), ("definition", DEFINITION_READ)):
                match = pattern.fullmatch(path)
                if match:
                    self.require_project(access, await self.object_project(kind, match[1]))
                    return access
        if request.method == "POST" and stream and stream[2] == "stream-tickets":
            self.require_project(access, await self.object_project("run", stream[1]))
            return access
        # Only a configured agent identity may enter the opt-in worker
        # control plane. The mutation transaction rechecks ownership, exact
        # assignment and membership under the operator snapshot lock.
        worker = re.fullmatch(r"/tasks/([^/]+)/(?:claim|attempts/[^/]+/(?:lease/renew|submit|fail))", path)
        if (request.method == "POST" and worker and self._worker_policy is not None
                and access.identity_kind == "agent" and Role.WRITE in auth.roles
                and auth.api_key and self._worker_policy.has_key(digest(auth.api_key))):
            self.require_project(access, await self.object_project("task", worker[1]))
            return access
        # Safe design-time mutation only; handler checks validated body.
        # Unknown routes, worker claims, global agent/maintenance, launch
        # and publication deny until execution isolation is implemented.
        if request.method == "POST" and path == "/contracts" and access.write_projects:
            return access
        raise denied()
