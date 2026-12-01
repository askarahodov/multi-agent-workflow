"""Disposable loopback-only browser IAM fixture for GitHub Actions (#323)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from orchestration_server.db import build_engine, build_session_factory, create_all
from orchestration_server.iam_provision import apply_snapshot
from orchestration_server.models import Project
from orchestration_server.oidc import identity_marker, subject_digest
from orchestration_server.project_iam import digest

ISSUER = "https://127.0.0.1:18443/realms/maw-ci"
ORIGIN = "https://127.0.0.1:18444"
USERS = {
    "alice": "11111111-1111-4111-8111-111111111111",
    "bob": "22222222-2222-4222-8222-222222222222",
}


def root():
    if os.environ.get("CI") != "true" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Disposable GitHub Actions fixture only")
    path = Path(os.environ["MAW_IAM_TEST_DIR"]).resolve()
    if not path.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve()) or not path.name.startswith("maw-iam-"):
        raise RuntimeError("Invalid fixture directory")
    if os.environ["ORCH_DATABASE_URL"] != f"sqlite+aiosqlite:///{path / 'iam.db'}":
        raise RuntimeError("Fixture database must be isolated SQLite")
    return path


async def prepare(path):
    users = [
        {"id": subject, "username": name, "enabled": True, "emailVerified": True,
         "firstName": name, "lastName": "CI", "email": name + "@example.invalid",
         "credentials": [{"type": "password", "value": os.environ["MAW_IAM_" + name.upper() + "_PASSWORD"],
                          "temporary": False}], "requiredActions": []}
        for name, subject in USERS.items()
    ]
    realm = {
        "realm": "maw-ci", "enabled": True, "sslRequired": "all", "accessTokenLifespan": 300,
        "registrationAllowed": False, "loginWithEmailAllowed": True, "users": users,
        "clients": [{
            "clientId": "maw-browser", "enabled": True, "protocol": "openid-connect",
            "publicClient": True, "standardFlowEnabled": True, "directAccessGrantsEnabled": False,
            "implicitFlowEnabled": False, "serviceAccountsEnabled": False,
            "redirectUris": [ORIGIN + "/"], "webOrigins": [ORIGIN],
            "attributes": {"pkce.code.challenge.method": "S256", "exclude.issuer.from.auth.response": "false"},
            "protocolMappers": [{
                "name": "orchestration-audience", "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": {"included.custom.audience": "maw-orchestration",
                           "access.token.claim": "true", "id.token.claim": "false"},
            }],
        }],
    }
    (path / "realm.json").write_text(json.dumps(realm))
    identities = [{"id": "root", "key_sha256": digest(os.environ["ADMIN_API_KEYS"]),
                   "kind": "human", "active": True}]
    bindings, projects, memberships, repositories, environments = [], [], [], [], []
    memberships.append({"identity_id": "root", "scope_kind": "platform", "scope_id": "platform", "role": "platform-admin"})
    for name, subject in USERS.items():
        project = "project-" + name
        projects.append({"project_id": project, "team_id": "team-" + name})
        identities.append({"id": name, "key_sha256": identity_marker(subject_digest(ISSUER, subject)),
                           "kind": "human", "active": True})
        bindings.append({"identity_id": name, "issuer": ISSUER, "subject": subject})
        memberships.append({"identity_id": name, "scope_kind": "project", "scope_id": project, "role": "engineer"})
        repositories.append({"id": "repo-" + name, "project_id": project, "provider": "github",
                             "instance": "ci", "external_id": "fixture-" + name})
        environments.append({"id": "env-" + name, "project_id": project, "name": "dev-" + name})
    snapshot = {
        "schema_version": 3,
        "organizations": [{"id": "org-" + name, "name": name} for name in USERS],
        "teams": [{"id": "team-" + name, "organization_id": "org-" + name, "name": name} for name in USERS],
        "projects": projects, "identities": identities, "memberships": memberships,
        "oidc_bindings": bindings, "repositories": repositories, "environments": environments,
    }
    engine = build_engine(os.environ["ORCH_DATABASE_URL"])
    try:
        await create_all(engine)
        async with build_session_factory(engine)() as session:
            session.add_all(Project(id=p["project_id"], name=p["project_id"]) for p in projects)
            await session.commit()
        await apply_snapshot(engine, snapshot, "ci-fixture")
        (path / "snapshot.json").write_text(json.dumps(snapshot))
    finally:
        await engine.dispose()


async def revoke(path):
    snapshot = json.loads((path / "snapshot.json").read_text())
    snapshot["memberships"] = [row for row in snapshot["memberships"] if row["identity_id"] != "alice"]
    engine = build_engine(os.environ["ORCH_DATABASE_URL"])
    try:
        await apply_snapshot(engine, snapshot, "ci-revocation")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    path = root()
    if sys.argv[1:] == ["prepare"]:
        asyncio.run(prepare(path))
    elif sys.argv[1:] == ["revoke-alice"]:
        asyncio.run(revoke(path))
    else:
        raise SystemExit("Expected prepare or revoke-alice")
