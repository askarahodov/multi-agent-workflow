"""Operator-only additive IAM migration; never called by HTTP or an agent.

Run against a maintenance database. Revocation is removal of a membership
or identity in the next complete snapshot. Ownership bindings cannot be moved
or removed here. The transaction records an audit row, no raw API key accepted.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import re
import sys

from sqlalchemy import delete, select, text
from sqlalchemy.exc import SQLAlchemyError
from .db import build_engine, build_session_factory, acquire_schema_lock
from .models import IamOrganization, IamTeam, IamProjectBinding, IamIdentity, IamMembership, IamPolicyAudit, Project
from .project_iam import SCOPE_ROLES

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,35}")
HEX = re.compile(r"[a-f0-9]{64}")


def exact(obj, keys):
    if type(obj) is not dict or set(obj) != set(keys):
        raise ValueError("invalid IAM snapshot fields")


def identifier(value):
    if type(value) is not str or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid IAM identifier")
    return value


def name(value):
    if type(value) is not str or not 1 <= len(value) <= 255 or any(ord(c) < 32 for c in value):
        raise ValueError("invalid IAM name")
    return value


def unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate IAM JSON key")
        out[key] = value
    return out


def parse_snapshot(document):
    exact(document, ("schema_version", "organizations", "teams", "projects", "identities", "memberships"))
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("unsupported IAM snapshot version")
    fields = {
        "organizations": ("id", "name"), "teams": ("id", "organization_id", "name"),
        "projects": ("project_id", "team_id"), "identities": ("id", "key_sha256", "kind", "active"),
        "memberships": ("identity_id", "scope_kind", "scope_id", "role"),
    }
    for key, columns in fields.items():
        rows = document[key]
        if type(rows) is not list or len(rows) > 10000:
            raise ValueError("invalid IAM collection size")
        for row in rows:
            exact(row, columns)
    orgs = {identifier(r["id"]): name(r["name"]) for r in document["organizations"]}
    teams = {identifier(r["id"]): (identifier(r["organization_id"]), name(r["name"])) for r in document["teams"]}
    projects = {identifier(r["project_id"]): identifier(r["team_id"]) for r in document["projects"]}
    identities = {}
    for row in document["identities"]:
        ident = identifier(row["id"])
        if (type(row["key_sha256"]) is not str or not HEX.fullmatch(row["key_sha256"])
                or row["kind"] not in ("human", "service", "agent") or type(row["active"]) is not bool):
            raise ValueError("invalid IAM identity")
        identities[ident] = row
    if (len(orgs) != len(document["organizations"]) or len(teams) != len(document["teams"])
            or len(projects) != len(document["projects"]) or len(identities) != len(document["identities"])
            or len({r["key_sha256"] for r in identities.values()}) != len(identities)):
        raise ValueError("duplicate IAM identity or scope")
    if any(org not in orgs for org, _ in teams.values()) or any(team not in teams for team in projects.values()):
        raise ValueError("orphaned IAM scope")
    seen, by_identity = set(), {}
    scope_ids = {"platform": {"platform"}, "organization": orgs, "team": teams, "project": projects}
    for row in document["memberships"]:
        ident, scope, target, role = (identifier(row[k]) for k in ("identity_id", "scope_kind", "scope_id", "role"))
        if (ident not in identities or scope not in scope_ids or target not in scope_ids[scope]
                or role not in SCOPE_ROLES[scope] or (ident, scope, target) in seen):
            raise ValueError("invalid or duplicate IAM membership")
        seen.add((ident, scope, target))
        by_identity.setdefault(ident, []).append(row)
    for ident, identity in identities.items():
        grants = by_identity.get(ident, [])
        if identity["kind"] == "human":
            if any(g["role"] in ("service", "agent") for g in grants):
                raise ValueError("human cannot hold service grant")
        elif len(grants) != 1 or grants[0]["scope_kind"] != "project" or grants[0]["role"] != identity["kind"]:
            raise ValueError("nonhuman identity must have exactly one project grant")
    if not any(identities[g["identity_id"]]["active"] and g["role"] == "platform-admin"
               for g in document["memberships"]):
        raise ValueError("snapshot needs an active explicit platform administrator")
    return document


async def apply_snapshot(engine, document, operator):
    document = parse_snapshot(document)
    if type(operator) is not str or not 1 <= len(operator) <= 128 or any(ord(c) < 32 for c in operator):
        raise ValueError("invalid operator audit label")
    sf = build_session_factory(engine)
    async with sf() as session:
        try:
            conn = await session.connection()
            if conn.dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            else:
                await acquire_schema_lock(conn)
            existing_projects = set((await session.scalars(select(Project.id))).all())
            wanted_projects = {r["project_id"]: r["team_id"] for r in document["projects"]}
            if not set(wanted_projects) <= existing_projects:
                raise ValueError("snapshot references unknown project")
            old_bindings = {r.project_id: r.team_id for r in (await session.scalars(select(IamProjectBinding))).all()}
            old_teams = {r.id: r.organization_id for r in (await session.scalars(select(IamTeam))).all()}
            old_orgs = {r.id for r in (await session.scalars(select(IamOrganization))).all()}
            old_identities = {r.id: (r.key_sha256, r.kind) for r in (await session.scalars(select(IamIdentity))).all()}
            new_orgs = {r["id"] for r in document["organizations"]}
            new_teams = {r["id"]: r["organization_id"] for r in document["teams"]}
            if (not old_orgs <= new_orgs or any(new_teams.get(k) != v for k, v in old_teams.items())
                    or any(wanted_projects.get(k) != v for k, v in old_bindings.items())):
                raise ValueError("existing ownership cannot be moved or removed")
            for row in document["identities"]:
                if row["id"] in old_identities and old_identities[row["id"]] != (row["key_sha256"], row["kind"]):
                    raise ValueError("identity replacement requires new ID")
            for row in document["organizations"]:
                obj = await session.get(IamOrganization, row["id"])
                if obj is None:
                    session.add(IamOrganization(**row))
                else:
                    obj.name = row["name"]
            await session.flush()
            for row in document["teams"]:
                obj = await session.get(IamTeam, row["id"])
                if obj is None:
                    session.add(IamTeam(**row))
                else:
                    obj.name = row["name"]
            await session.flush()
            for row in document["projects"]:
                if row["project_id"] not in old_bindings:
                    session.add(IamProjectBinding(**row))
            await session.flush()
            await session.execute(delete(IamMembership))
            # Retain revoked identities, no ID/key reuse.
            for obj in (await session.scalars(select(IamIdentity))).all():
                obj.active = 0
            for row in document["identities"]:
                obj = await session.get(IamIdentity, row["id"])
                if obj is None:
                    session.add(IamIdentity(**{**row, "active": int(row["active"])}))
                else:
                    obj.active = int(row["active"])
            await session.flush()
            session.add_all(IamMembership(**row) for row in document["memberships"])
            payload = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            result = {"projects": len(wanted_projects), "active_identities": sum(r["active"] for r in document["identities"]),
                      "memberships": len(document["memberships"])}
            session.add(IamPolicyAudit(operator=operator, policy_sha256=hashlib.sha256(payload.encode()).hexdigest(),
                                       summary=result))
            await session.commit()
            return result
        except Exception:
            await session.rollback()
            raise


async def run(args):
    with args.snapshot.open("rb") as handle:
        raw = handle.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("IAM snapshot too large")
    doc = parse_snapshot(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs))
    if not args.apply:
        print(json.dumps({"mode": "syntax-only", "database_verified": False,
                          "projects": len(doc["projects"]), "memberships": len(doc["memberships"])}))
        return 0
    engine = build_engine(args.database_url)
    try:
        result = await apply_snapshot(engine, doc, args.operator)
        print(json.dumps({"mode": "applied", **result}))
        return 0
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(run(args))
    except (ValueError, TypeError, OSError, SQLAlchemyError):
        print("IAM snapshot invalid or database unavailable; no policy applied", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
