"""Run the existing IAM/OIDC acceptance scenarios on disposable PostgreSQL.

No production URL is accepted. Each case owns a newly created database,
so destructive outage/rollback tests cannot affect other CI jobs or cases.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from orchestration_server.db import build_engine, build_session_factory
from orchestration_server.migrations import ensure_schema
from orchestration_server.models import Base, Project
import test_project_iam as iam_tests
import test_project_oidc as oidc_tests
from test_project_oidc import signing  # pytest fixture


@pytest.fixture
def postgres_url(monkeypatch):
    raw = os.environ.get("MAW_TEST_POSTGRES_URL")
    if not raw:
        pytest.skip("Set MAW_TEST_POSTGRES_URL for disposable PostgreSQL CI")
    admin = make_url(raw)
    if (admin.drivername != "postgresql+asyncpg"
            or admin.host not in ("127.0.0.1", "localhost")
            or admin.database != "orchestration_ci" or admin.username != "ci"
            or admin.query):
        pytest.fail("IAM integration tests require the local disposable CI PostgreSQL service")
    name = "maw_iam_" + uuid4().hex

    async def execute(statement):
        engine = create_async_engine(admin, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                await conn.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(execute(f'CREATE DATABASE "{name}"'))
    url = admin.set(database=name).render_as_string(hide_password=False)
    original = iam_tests.settings

    def settings(tmp_path, *, strict=False):
        return replace(original(tmp_path, strict=strict), database_url=url)

    monkeypatch.setattr(iam_tests, "settings", settings)
    monkeypatch.setattr(oidc_tests, "settings", settings)
    try:
        yield url
    finally:
        asyncio.run(execute(f'DROP DATABASE "{name}"'))


@pytest.mark.parametrize("scenario", [
    "test_two_project_api_aliases_lists_objects_mutations_and_service_identity",
    "test_stream_ticket_membership_revocation_and_legacy_denial",
    "test_migration_audit_atomicity_and_no_identity_rebinding",
    "test_database_outage_denies_not_fallback",
    "test_catalog_ownership_and_revocation",
    "test_catalog_http_scoped_lists_and_details",
    "test_native_worker_control_plane_membership_and_leases",
])
def test_postgres_iam_api(postgres_url, monkeypatch, tmp_path, scenario):
    getattr(iam_tests, scenario)(monkeypatch, tmp_path)


@pytest.mark.parametrize("scenario", [
    "test_oidc_full_api_scopes_tickets_and_revocation",
    "test_oidc_startup_and_binding_immutability",
])
def test_postgres_oidc_api(postgres_url, monkeypatch, tmp_path, signing, scenario):
    getattr(oidc_tests, scenario)(monkeypatch, tmp_path, signing)


def test_postgres_legacy_project_survives_additive_iam_upgrade(postgres_url):
    async def verify():
        engine = build_engine(postgres_url)
        try:
            legacy = [t for t in Base.metadata.sorted_tables if not t.name.startswith("iam_")]
            async with engine.begin() as conn:
                await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=legacy))
            sf = build_session_factory(engine)
            async with sf() as session:
                session.add(Project(id="legacy-project", name="legacy-preserved"))
                await session.commit()
            first = await ensure_schema(engine)
            expected = {t.name for t in Base.metadata.tables.values() if t.name.startswith("iam_")}
            assert expected
            assert set(first["created"]) == expected
            assert (await ensure_schema(engine))["created"] == []
            async with sf() as session:
                assert (await session.scalar(select(Project.name).where(
                    Project.id == "legacy-project"))) == "legacy-preserved"
        finally:
            await engine.dispose()
    asyncio.run(verify())
