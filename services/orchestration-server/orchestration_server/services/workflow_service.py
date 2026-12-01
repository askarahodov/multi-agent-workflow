"""WorkflowDefinition / WorkflowVersion CRUD service (design-time domain).

Owns all persistence for the workflow-definition domain (ADR-102: the
orchestration server is the source of truth for definitions and versions). The
service keeps the API layer thin and lets the behaviour be tested independently
of HTTP.

Pagination is cursor-based (ADR-101) via :mod:`services.cursor`: pages are
ordered by ``(created_at DESC, id DESC)`` and ``next_cursor`` encodes the last
row, so the client can request the following page with ``?after=...``.
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..errors import (
    ConflictError,
    DuplicateKeyError,
    NotFoundError,
    ValidationError,
)
from ..models import Project, WorkflowDefinition, WorkflowVersion, new_id
from .cursor import apply_keyset_predicate, fetch_one_more, split_page


class WorkflowService:
    """Persistence operations for workflow definitions and their versions."""

    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._sf = session_factory

    @staticmethod
    def _key_of_definition(row: WorkflowDefinition):
        return (row.created_at, row.id)

    @staticmethod
    def _key_of_version(row: WorkflowVersion):
        return (row.created_at, row.id)

    async def list_definitions(
        self, after: Optional[str] = None, limit: int = 50,
        project_ids: frozenset[str] | None = None,
    ) -> tuple[list[WorkflowDefinition], Optional[str]]:
        async with self._sf() as session:
            stmt = select(WorkflowDefinition)
            if project_ids is not None:
                stmt = stmt.where(WorkflowDefinition.project_id.in_(project_ids))
            stmt = apply_keyset_predicate(
                stmt, WorkflowDefinition.created_at, WorkflowDefinition.id, after
            )
            stmt = stmt.order_by(
                WorkflowDefinition.created_at.desc(), WorkflowDefinition.id.desc()
            )
            stmt = fetch_one_more(stmt, limit)
            rows = list((await session.scalars(stmt)).all())
            page, next_cursor = split_page(rows, limit, self._key_of_definition)
            # Detach so attribute access after session close is safe.
            for r in page:
                session.expunge(r)
            return page, next_cursor

    async def get_definition(self, definition_id: str) -> WorkflowDefinition:
        async with self._sf() as session:
            obj = await session.get(WorkflowDefinition, definition_id)
            if obj is None:
                raise NotFoundError(f"Workflow definition {definition_id} not found")
            return obj

    async def create_definition(
        self,
        name: str,
        definition: dict,
        description: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> WorkflowDefinition:
        if not isinstance(definition, dict):
            raise ValidationError("Workflow 'definition' must be a JSON object")
        async with self._sf() as session:
            if project_id is not None and await session.get(Project, project_id) is None:
                raise NotFoundError("Workflow project not found")
            existing = await session.scalar(
                select(WorkflowDefinition.id).where(WorkflowDefinition.name == name)
            )
            if existing is not None:
                raise DuplicateKeyError(f"A workflow definition named '{name}' already exists")
            obj = WorkflowDefinition(
                project_id=project_id,
                name=name,
                description=description,
                definition=definition,
                is_active=True,
                version=1,
            )
            session.add(obj)
            await session.commit()
            await session.refresh(obj)
            return obj

    async def update_definition(
        self,
        definition_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        definition: Optional[dict] = None,
        is_active: Optional[bool] = None,
        expected_version: Optional[int] = None,
    ) -> WorkflowDefinition:
        async with self._sf() as session:
            obj = await session.get(WorkflowDefinition, definition_id)
            if obj is None:
                raise NotFoundError(f"Workflow definition {definition_id} not found")
            if expected_version is not None and obj.version != expected_version:
                raise ConflictError("Workflow has changed: reload before saving")
            if name is not None and name != obj.name:
                clash = await session.scalar(
                    select(WorkflowDefinition.id).where(
                        WorkflowDefinition.name == name,
                        WorkflowDefinition.id != definition_id,
                    )
                )
                if clash is not None:
                    raise DuplicateKeyError(f"A workflow definition named '{name}' already exists")
                obj.name = name
            if description is not None:
                obj.description = description
            if definition is not None:
                if not isinstance(definition, dict):
                    raise ValidationError("Workflow 'definition' must be a JSON object")
                obj.definition = definition
            if is_active is not None:
                obj.is_active = is_active
            if expected_version is not None:
                # The earlier version check improves error clarity, but is
                # insufficient when two editors save the same revision.
                # Compare-and-swap on the UPDATE itself prevents a lost update.
                values = {
                    "name": obj.name,
                    "description": obj.description,
                    "definition": obj.definition,
                    "is_active": obj.is_active,
                    "version": WorkflowDefinition.version + 1,
                }
                # SQLAlchemy would otherwise autoflush pending attribute
                # changes before evaluating the CAS predicate.
                with session.no_autoflush:
                    changed = await session.execute(
                        update(WorkflowDefinition)
                        .where(
                            WorkflowDefinition.id == definition_id,
                            WorkflowDefinition.version == expected_version,
                        )
                        .values(**values)
                        .execution_options(synchronize_session=False)
                    )
                if changed.rowcount != 1:
                    await session.rollback()
                    raise ConflictError("Workflow has changed: reload before saving")
                # Avoid flushing the in-memory copy of the old revision over
                # the conditional update.
                session.expunge(obj)
            else:
                # Preserve the legacy, unversioned API contract.
                obj.version = obj.version + 1
            await session.commit()
            if expected_version is not None:
                obj = await session.get(WorkflowDefinition, definition_id)
            else:
                await session.refresh(obj)
            return obj

    async def list_versions(
        self, definition_id: str, after: Optional[str] = None, limit: int = 50
    ) -> tuple[list[WorkflowVersion], Optional[str]]:
        async with self._sf() as session:
            exists = await session.get(WorkflowDefinition, definition_id)
            if exists is None:
                raise NotFoundError(f"Workflow definition {definition_id} not found")
            stmt = select(WorkflowVersion).where(
                WorkflowVersion.workflow_definition_id == definition_id
            )
            stmt = apply_keyset_predicate(
                stmt, WorkflowVersion.created_at, WorkflowVersion.id, after
            )
            stmt = stmt.order_by(
                WorkflowVersion.created_at.desc(), WorkflowVersion.id.desc()
            )
            stmt = fetch_one_more(stmt, limit)
            rows = list((await session.scalars(stmt)).all())
            page, next_cursor = split_page(rows, limit, self._key_of_version)
            for r in page:
                session.expunge(r)
            return page, next_cursor

    async def create_version(
        self,
        definition_id: str,
        definition_snapshot: dict,
        changelog: Optional[str] = None,
        created_by: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> WorkflowVersion:
        if not isinstance(definition_snapshot, dict):
            raise ValidationError("'definition_snapshot' must be a JSON object")
        async with self._sf() as session:
            definition = await session.get(WorkflowDefinition, definition_id)
            if definition is None:
                raise NotFoundError(f"Workflow definition {definition_id} not found")
            if expected_version is not None:
                if definition.version != expected_version or definition.definition != definition_snapshot:
                    raise ConflictError("Published snapshot is stale or differs from saved draft")
                # The editor's strict publish path cannot create a knowingly
                # unexecutable version. Legacy archival snapshots remain readable.
                from ..published_graph import compile_published_graph
                compile_published_graph(definition_snapshot)
            # Reserve a particular draft revision for *this* publication. Two
            # concurrent publishers (or a draft save racing publication) may
            # both read the same version_number. Only one is allowed to move
            # the mutable definition's pointer, in the same transaction as
            # its immutable version row.
            observed_version = definition.version
            next_number = await session.scalar(
                select(func.max(WorkflowVersion.version_number)).where(
                    WorkflowVersion.workflow_definition_id == definition_id
                )
            )
            version = WorkflowVersion(
                id=new_id(),  # ORM column defaults are not assigned until flush.
                workflow_definition_id=definition_id,
                version_number=(next_number or 0) + 1,
                definition_snapshot=definition_snapshot,
                changelog=changelog,
                created_by=created_by,
            )
            # Do not change ORM attributes on the loaded definition: their
            # pending auto-flush could bypass the conditional UPDATE.
            with session.no_autoflush:
                reserved = await session.execute(
                    update(WorkflowDefinition)
                    .where(
                        WorkflowDefinition.id == definition_id,
                        WorkflowDefinition.version == observed_version,
                    )
                    .values(
                        definition=definition_snapshot,
                        current_version_id=version.id,
                        version=WorkflowDefinition.version + 1,
                    )
                    .execution_options(synchronize_session=False)
                )
            if reserved.rowcount != 1:
                await session.rollback()
                raise ConflictError("Workflow changed during publication: reload before publishing")
            session.add(version)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictError("Concurrent version creation conflict") from exc
            await session.refresh(version)
            return version

    async def get_published_version(self, definition_id: str, version_id: str) -> tuple[WorkflowDefinition, WorkflowVersion]:
        """Return immutable published data, never a mutable editor draft."""
        async with self._sf() as session:
            definition = await session.get(WorkflowDefinition, definition_id)
            if definition is None:
                raise NotFoundError("Workflow definition not found")
            if not definition.is_active:
                raise ConflictError("Inactive workflow cannot be launched")
            version = await session.get(WorkflowVersion, version_id)
            if version is None or version.workflow_definition_id != definition_id:
                raise NotFoundError("Published workflow version not found")
            return definition, version
