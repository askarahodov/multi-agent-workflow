"""Real API and database isolation tests for opt-in project IAM."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from queue import Queue
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from sqlalchemy import select

from shared import auth_middleware as auth
from orchestration_server.api import build_app
from orchestration_server.config import Settings
from orchestration_server.db import build_engine, build_session_factory
from orchestration_server.models import IamPolicyAudit, IamIdentity, Project
from orchestration_server.project_iam import digest
from orchestration_server.iam_provision import apply_snapshot, parse_snapshot
from orchestration_server.migrations import ensure_schema

KEYS = {k: "test-only-" + k + "-" + "x" * 40 for k in ("root", "alice", "bob", "auditor", "service", "unbound", "admin-no-grant")}


def headers(k):
    return {"X-API-Key": KEYS[k]}


def enable(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "ADMIN_API_KEYS", {KEYS["root"], KEYS["admin-no-grant"]})
    monkeypatch.setattr(auth, "WRITE_API_KEYS", {KEYS["alice"], KEYS["bob"], KEYS["auditor"], KEYS["service"], KEYS["unbound"]})
    monkeypatch.setattr(auth, "READ_API_KEYS", set())


def settings(tmp_path, *, strict=False):
    return Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'iam.db'}",
                    recover_on_startup=False, stream_tickets_enabled=True,
                    stream_ticket_database=str(tmp_path / "iam-tickets.db"), project_iam_enabled=strict)


def snapshot(pa, pb):
    def identity(k, kind="human"):
        return {"id": k, "key_sha256": digest(KEYS[k]), "kind": kind, "active": True}
    def grant(k, scope, target, role):
        return {"identity_id": k, "scope_kind": scope, "scope_id": target, "role": role}
    return {"schema_version": 1,
            "organizations": [{"id": "org-a", "name": "A"}, {"id": "org-b", "name": "B"}],
            "teams": [{"id": "team-a", "organization_id": "org-a", "name": "A"},
                      {"id": "team-b", "organization_id": "org-b", "name": "B"}],
            "projects": [{"project_id": pa, "team_id": "team-a"}, {"project_id": pb, "team_id": "team-b"}],
            "identities": [identity("root"), identity("alice"), identity("bob"),
                           identity("auditor"), identity("service", "service")],
            "memberships": [grant("root", "platform", "platform", "platform-admin"),
                            grant("alice", "team", "team-a", "engineer"),
                            grant("bob", "organization", "org-b", "org-admin"),
                            grant("auditor", "project", pa, "auditor"),
                            grant("service", "project", pa, "service")]}


async def apply(url, document):
    engine = build_engine(url)
    try:
        return await apply_snapshot(engine, document, "test-operator")
    finally:
        await engine.dispose()


def seed(tmp_path):
    cfg = settings(tmp_path)
    with TestClient(build_app(cfg)) as c:
        projects = [c.post("/projects", headers=headers("root"), json={"name": "project-" + p}).json()["id"] for p in ("a", "b", "unassigned")]
        runs, tasks, contracts, definitions, workspaces = [], [], [], [], []
        for i, p in enumerate(projects):
            w = c.post("/workspaces", headers=headers("root"), json={"project_id": p, "name": "ws-" + str(i)})
            assert w.status_code == 201, w.text
            workspaces.append(w.json()["id"])
            co = c.post("/contracts", headers=headers("root"), json={"project_id": p, "name": "contract-" + str(i), "schema": {"type": "object"}})
            assert co.status_code == 201, co.text
            contracts.append(co.json()["id"])
            r = c.post("/workflows/runs", headers=headers("root"), json={"project_id": p, "workspace_id": w.json()["id"], "name": "run-" + str(i), "tasks": [{"title": "task", "contract_id": co.json()["id"]}]})
            assert r.status_code == 201, r.text
            runs.append(r.json()["id"])
            tasks.append(c.get(f"/workflows/runs/{runs[-1]}/tasks", headers=headers("root")).json()["items"][0]["id"])
            d = c.post("/workflows/definitions", headers=headers("root"), json={"project_id": p, "name": "definition-" + str(i), "definition": {}})
            assert d.status_code == 201, d.text
            definitions.append(d.json()["id"])
        assert c.post("/contracts", headers=headers("root"), json={"name": "global", "schema": {}}).status_code == 201
    doc = snapshot(*projects[:2])
    asyncio.run(apply(cfg.database_url, doc))
    return cfg, doc, projects, runs, tasks, contracts, definitions, workspaces


def test_strict_mode_requires_auth_and_tickets(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    with pytest.raises(ValueError, match="requires authentication"):
        build_app(settings(tmp_path, strict=True))
    enable(monkeypatch)
    cfg = replace(settings(tmp_path, strict=True), stream_tickets_enabled=False)
    with pytest.raises(ValueError, match="ticket-only"):
        build_app(cfg)


def test_two_project_api_aliases_lists_objects_mutations_and_service_identity(monkeypatch, tmp_path):
    enable(monkeypatch)
    _, _, projects, runs, tasks, contracts, definitions, workspaces = seed(tmp_path)
    with TestClient(build_app(settings(tmp_path, strict=True))) as c:
        for prefix in ("", "/api/v1"):
            for user, index in (("alice", 0), ("bob", 1), ("auditor", 0), ("service", 0)):
                h = headers(user)
                assert [p["id"] for p in c.get(prefix + "/projects", headers=h).json()] == [projects[index]]
                assert [p["id"] for p in c.get(prefix + "/workspaces", headers=h).json()] == [workspaces[index]]
                assert all(p["project_id"] == projects[index] for p in c.get(prefix + "/contracts", headers=h).json())
                page = c.get(prefix + "/workflows/runs?limit=1", headers=h).json()
                assert [r["id"] for r in page["items"]] == [runs[index]]
                assert page["next_cursor"] is None
                assert c.get(prefix + "/workflows/runs", headers=h, params={"project_id": projects[1-index]}).json()["items"] == []
                assert [d["id"] for d in c.get(prefix + "/workflows/definitions?limit=1", headers=h).json()["items"]] == [definitions[index]]
                for i in range(3):
                    expected = 200 if i == index else 403
                    for path in (f"/workflows/runs/{runs[i]}", f"/workflows/runs/{runs[i]}/tasks",
                                 f"/workflows/runs/{runs[i]}/release-approval", f"/tasks/{tasks[i]}",
                                 f"/tasks/{tasks[i]}/git-evidence", f"/tasks/{tasks[i]}/attempts",
                                 f"/tasks/{tasks[i]}/qa-attestation", f"/workflows/definitions/{definitions[i]}",
                                 f"/workflows/definitions/{definitions[i]}/versions"):
                        assert c.get(prefix + path, headers=h).status_code == expected, (user, path)
                assert c.get(prefix + "/workflows/runs/nonexistent", headers=h).status_code == 403
                assert c.get(prefix + "/agents", headers=h).status_code == 403
                assert c.get(prefix + "/workflows/ready-tasks", headers=h).status_code == 403
                assert c.post(prefix + f"/tasks/{tasks[index]}/claim", headers=h, json={"agent_id": "fake"}).status_code == 403
                assert c.post(prefix + "/workflows/runs", headers=h, json={"project_id": projects[index], "name": "deny launch", "tasks": [{"title": "x"}]}).status_code == 403
                assert c.post(prefix + "/contracts", headers=h, json={"project_id": projects[1-index], "name": "foreign", "schema": {}}).status_code == 403
                assert c.post(prefix + "/contracts", headers=h, json={"name": "global-denied", "schema": {}}).status_code == 403
                response = c.post(prefix + "/contracts", headers=h, json={"project_id": projects[index], "name": f"local-{user}-{prefix}", "schema": {}})
                assert response.status_code == (201 if user in ("alice", "bob") else 403), response.text
            assert c.get(prefix + "/projects", headers=headers("admin-no-grant")).status_code == 403
            assert c.get(prefix + "/projects", headers=headers("unbound")).status_code == 403
            assert c.get(prefix + "/projects", params={"api_key": KEYS["alice"]}).status_code == 403
            assert len(c.get(prefix + "/projects", headers=headers("root")).json()) == 3


def test_stream_ticket_membership_revocation_and_legacy_denial(monkeypatch, tmp_path):
    enable(monkeypatch)
    cfg, doc, projects, runs, *_ = seed(tmp_path)
    with TestClient(build_app(settings(tmp_path, strict=True))) as c:
        root = f"/api/v1/workflows/runs/{runs[0]}"
        foreign = f"/api/v1/workflows/runs/{runs[1]}"
        alice = headers("alice")
        def ticket(path, transport):
            return c.post(path + "/stream-tickets", headers=alice, json={"transport": transport})
        assert ticket(foreign, "sse").status_code == 403
        assert ticket(foreign, "websocket").status_code == 403
        token = ticket(root, "sse").json()["ticket"]
        assert c.get(foreign + "/events", params={"stream_ticket": token, "max_events": 1}).status_code == 403
        assert c.get(root + "/events", params={"stream_ticket": token, "max_events": 1}).status_code == 200
        assert c.get(root + "/events", params={"api_key": KEYS["alice"]}).status_code == 401
        unspent = ticket(root, "sse").json()["ticket"]
        ws_token = ticket(root, "websocket").json()["ticket"]
        with c.websocket_connect(root + f"/ws?stream_ticket={ws_token}&poll_interval=0.05") as ws:
            assert ws.receive_json()["type"] == "run_event"
            changed = copy.deepcopy(doc)
            changed["memberships"] = [g for g in changed["memberships"] if g["identity_id"] != "alice"]
            asyncio.run(apply(cfg.database_url, changed))
            result = Queue()
            def receive():
                try:
                    while True:
                        ws.receive_json()
                except BaseException as exc:
                    result.put(exc)
            Thread(target=receive, daemon=True).start()
            assert isinstance(result.get(timeout=15), WebSocketDisconnect)
        assert c.get(root + "/events", params={"stream_ticket": unspent, "max_events": 1}).status_code == 403
        assert c.get("/projects", headers=alice).status_code == 403
        assert c.get("/projects", headers=headers("bob")).status_code == 200


def test_migration_audit_atomicity_and_no_identity_rebinding(monkeypatch, tmp_path):
    enable(monkeypatch)
    cfg, doc, projects, *_ = seed(tmp_path)
    async def verify():
        engine = build_engine(cfg.database_url)
        try:
            report = await ensure_schema(engine)
            assert report["created"] == []
            sf = build_session_factory(engine)
            async with sf() as session:
                assert len((await session.scalars(select(Project))).all()) == 3
                assert len((await session.scalars(select(IamPolicyAudit))).all()) == 1
            invalid = copy.deepcopy(doc)
            invalid["projects"][0]["team_id"] = "team-b"
            with pytest.raises(ValueError, match="ownership"):
                await apply_snapshot(engine, invalid, "test-operator")
            invalid = copy.deepcopy(doc)
            invalid["identities"][1]["key_sha256"] = digest("rotated")
            with pytest.raises(ValueError, match="identity replacement"):
                await apply_snapshot(engine, invalid, "test-operator")
            revoked = copy.deepcopy(doc)
            revoked["identities"] = [i for i in revoked["identities"] if i["id"] != "alice"]
            revoked["memberships"] = [g for g in revoked["memberships"] if g["identity_id"] != "alice"]
            await apply_snapshot(engine, revoked, "test-operator")
            async with sf() as session:
                assert (await session.get(IamIdentity, "alice")).active == 0
                audits = (await session.scalars(select(IamPolicyAudit))).all()
                assert len(audits) == 2 and all(len(a.policy_sha256) == 64 for a in audits)
        finally:
            await engine.dispose()
    asyncio.run(verify())
    wrong = copy.deepcopy(doc)
    wrong["memberships"].append({"identity_id": "service", "scope_kind": "project", "scope_id": projects[1], "role": "service"})
    with pytest.raises(ValueError, match="exactly one"):
        parse_snapshot(wrong)


def test_database_outage_denies_not_fallback(monkeypatch, tmp_path):
    enable(monkeypatch)
    cfg, *_ = seed(tmp_path)
    with TestClient(build_app(settings(tmp_path, strict=True))) as c:
        async def break_authority():
            engine = build_engine(cfg.database_url)
            try:
                from sqlalchemy import text
                async with engine.begin() as conn:
                    await conn.execute(text("DROP TABLE iam_memberships"))
            finally:
                await engine.dispose()
        asyncio.run(break_authority())
        assert c.get("/projects", headers=headers("alice")).status_code == 503
        assert c.get("/projects", headers=headers("root")).status_code == 503


def test_catalog_ownership_and_revocation(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from shared.auth_middleware import AuthContext, Role
    from orchestration_server.project_iam import ProjectIam

    enable(monkeypatch)
    cfg, legacy, projects, *_ = seed(tmp_path)
    doc = copy.deepcopy(legacy)
    doc.update(schema_version=3, oidc_bindings=[],
               repositories=[
                   {"id": "repo-a", "project_id": projects[0], "provider": "github",
                    "instance": "corp", "external_id": "101"},
                   {"id": "repo-b", "project_id": projects[1], "provider": "github",
                    "instance": "corp", "external_id": "102"}],
               environments=[
                   {"id": "env-a", "project_id": projects[0], "name": "dev"},
                   {"id": "env-b", "project_id": projects[1], "name": "dev"}])

    async def verify():
        engine = build_engine(cfg.database_url)
        try:
            result = await apply_snapshot(engine, doc, "test-operator")
            assert result["repositories"] == result["environments"] == 2
            iam = ProjectIam(build_session_factory(engine))
            alice = AuthContext(api_key=KEYS["alice"], roles={Role.READ, Role.WRITE}, subject="alice")
            service = AuthContext(api_key=KEYS["service"], roles={Role.READ}, subject="service")
            for ctx in (alice, service):
                for kind, allowed, foreign in (("repository", "repo-a", "repo-b"),
                                               ("environment", "env-a", "env-b")):
                    assert (await iam.read_catalog(ctx, kind, allowed)).project_id == projects[0]
                    for denied_id in (foreign, "missing"):
                        with pytest.raises(HTTPException) as exc:
                            await iam.read_catalog(ctx, kind, denied_id)
                        assert exc.value.status_code == 403
            with pytest.raises(ValueError, match="requires snapshot v3"):
                await apply_snapshot(engine, legacy, "test-operator")
            for collection in ("repositories", "environments"):
                moved = copy.deepcopy(doc)
                moved[collection][0]["project_id"] = projects[1]
                if collection == "environments":
                    moved[collection][0]["name"] = "other"
                with pytest.raises(ValueError, match="ownership"):
                    await apply_snapshot(engine, moved, "test-operator")
                removed = copy.deepcopy(doc)
                removed[collection].pop(0)
                with pytest.raises(ValueError, match="ownership"):
                    await apply_snapshot(engine, removed, "test-operator")
                duplicate = copy.deepcopy(doc)
                duplicate[collection].append({**duplicate[collection][0], "id": "duplicate"})
                with pytest.raises(ValueError, match="duplicate"):
                    parse_snapshot(duplicate)
            invalid = copy.deepcopy(doc)
            invalid["repositories"][0]["external_id"] = "https://example.test/repo"
            with pytest.raises(ValueError, match="external identifier"):
                parse_snapshot(invalid)
            assert (await iam.read_catalog(alice, "repository", "repo-a")).project_id == projects[0]
            revoked = copy.deepcopy(doc)
            revoked["memberships"] = [g for g in revoked["memberships"] if g["identity_id"] != "alice"]
            await apply_snapshot(engine, revoked, "test-operator")
            for kind, rid in (("repository", "repo-a"), ("environment", "env-a")):
                with pytest.raises(HTTPException) as exc:
                    await iam.read_catalog(alice, kind, rid)
                assert exc.value.status_code == 403
        finally:
            await engine.dispose()
    asyncio.run(verify())


def test_catalog_http_scoped_lists_and_details(monkeypatch, tmp_path):
    enable(monkeypatch)
    cfg, doc, projects, *_ = seed(tmp_path)
    doc.update(schema_version=3, oidc_bindings=[], repositories=[], environments=[])
    for index, owner in enumerate((0, 1, 0)):
        doc["repositories"].append({"id": f"repo-{index}", "project_id": projects[owner],
                                    "provider": "github", "instance": "corp", "external_id": str(index)})
        doc["environments"].append({"id": f"env-{index}", "project_id": projects[owner],
                                    "name": f"env-{index}"})
    asyncio.run(apply(cfg.database_url, doc))
    with TestClient(build_app(cfg)) as legacy:
        assert legacy.get("/iam/repositories", headers=headers("root")).status_code == 404
    with TestClient(build_app(settings(tmp_path, strict=True))) as client:
        for prefix in ("", "/api/v1"):
            for collection, stem in (("repositories", "repo"), ("environments", "env")):
                url = prefix + "/iam/" + collection
                alice = headers("alice")
                for user in ("alice", "auditor", "service"):
                    response = client.get(url, headers=headers(user), params={"limit": 1})
                    assert response.status_code == 200, response.text
                    first = response.json()
                    assert [x["id"] for x in first["items"]] == [stem + "-0"]
                    assert first["next_cursor"] == stem + "-0"
                    second = client.get(url, headers=headers(user),
                                        params={"limit": 1, "after": first["next_cursor"]}).json()
                    assert [x["id"] for x in second["items"]] == [stem + "-2"]
                    assert second["next_cursor"] is None
                assert client.get(url, headers=alice, params={"project_id": projects[1]}).json()["items"] == []
                assert client.get(url, headers=alice, params={"after": "bad:cursor"}).status_code == 422
                assert client.get(url, headers=alice, params={"limit": 201}).status_code == 422
                assert client.get(url + "/" + stem + "-0", headers=alice).status_code == 200
                foreign = client.get(url + "/" + stem + "-1", headers=alice)
                missing = client.get(url + "/missing", headers=alice)
                assert foreign.status_code == missing.status_code == 403
                assert foreign.json() == missing.json()
                assert client.get(url, headers=headers("admin-no-grant")).status_code == 403
                assert len(client.get(url, headers=headers("root")).json()["items"]) == 3
                assert client.post(url, headers=alice, json={}).status_code == 403
        revoked = copy.deepcopy(doc)
        revoked["memberships"] = [g for g in revoked["memberships"] if g["identity_id"] != "alice"]
        asyncio.run(apply(cfg.database_url, revoked))
        assert client.get("/iam/repositories", headers=headers("alice")).status_code == 403
        assert client.get("/iam/environments/env-0", headers=headers("alice")).status_code == 403


def test_native_worker_control_plane_membership_and_leases(monkeypatch, tmp_path):
    import json
    from orchestration_server.models import Task, WorkflowRun
    from test_native_profile_binding import REFS, PIN

    enable(monkeypatch)
    cfg, doc, projects, runs, tasks, _, _, workspaces = seed(tmp_path)
    with TestClient(build_app(cfg)) as client:
        agent = client.post("/agents/register", headers=headers("root"), json={"name": "iam-worker"})
        assert agent.status_code == 201, agent.text
        agent_id = agent.json()["id"]
    async def pin():
        engine = build_engine(cfg.database_url)
        try:
            async with build_session_factory(engine)() as session:
                for i in (0, 1):
                    task = await session.get(Task, tasks[i])
                    task.node_id = "agent-1"
                    task.input_data = {"workflow_node_id": "agent-1",
                                       "workflow_agent_reference": {**REFS, "profile_revision": PIN}}
                    run = await session.get(WorkflowRun, runs[i])
                    run.input_data = {"_workflow_version_id": "77777777-7777-4777-8777-777777777777"}
                await session.commit()
        finally:
            await engine.dispose()
    asyncio.run(pin())
    doc["identities"].append({"id": "worker", "key_sha256": digest(KEYS["unbound"]),
                              "kind": "agent", "active": True})
    doc["memberships"].append({"identity_id": "worker", "scope_kind": "project",
                               "scope_id": projects[0], "role": "agent"})
    asyncio.run(apply(cfg.database_url, doc))
    policy = {"schema_version": 1, "workers": [{
        "agent_id": agent_id, "key_sha256": digest(KEYS["unbound"]),
        "profile": {**REFS, "profile_revision": PIN},
        "scopes": [{"project_id": projects[0], "workspace_id": workspaces[0],
                    "workflow_version_id": "77777777-7777-4777-8777-777777777777", "node_id": "agent-1"}],
    }]}
    path = tmp_path / "iam-assignment.json"
    path.write_text(json.dumps(policy))
    path.chmod(0o600)
    strict = replace(settings(tmp_path, strict=True), attempt_lease_enabled=True,
                     native_claim_policy_file=str(path))
    with pytest.raises(ValueError, match="requires IAM"):
        build_app(replace(strict, project_iam_enabled=False, iam_worker_control_enabled=True))
    with TestClient(build_app(strict)) as client:
        assert client.post(f"/tasks/{tasks[0]}/claim", headers=headers("unbound"),
                           json={"agent_id": agent_id}).status_code == 403
    strict = replace(strict, iam_worker_control_enabled=True)
    with TestClient(build_app(strict)) as client:
        for prefix in ("", "/api/v1"):
            for i, user in ((1, "unbound"), (0, "alice"), (0, "service"), (0, "root")):
                response = client.post(prefix + f"/tasks/{tasks[i]}/claim",
                                       headers=headers(user), json={"agent_id": agent_id})
                assert response.status_code == 403, response.text
        claim = client.post(f"/api/v1/tasks/{tasks[0]}/claim", headers=headers("unbound"),
                            json={"agent_id": agent_id})
        assert claim.status_code == 201, claim.text
        grant = claim.json()
        assert claim.headers["cache-control"] == "no-store"
        assert len(grant["lease_token"]) >= 40
        path = f"/tasks/{tasks[0]}/attempts/{grant['id']}"
        renewal = {"agent_id": agent_id, "lease_token": grant["lease_token"]}
        assert client.post(path + "/lease/renew", headers=headers("unbound"), json=renewal).status_code == 200
        assert client.post(path + "/lease/renew", headers=headers("unbound"),
                           json={**renewal, "lease_token": "x" * 43}).status_code == 409
        # No cross-project use, delegated lease use, or legacy block path.
        assert client.post(f"/tasks/{tasks[1]}/attempts/{grant['id']}/lease/renew",
                           headers=headers("unbound"), json=renewal).status_code == 403
        assert client.post(path + "/lease/renew", headers=headers("root"), json=renewal).status_code == 403
        assert client.post(f"/tasks/{tasks[0]}/block", headers=headers("unbound"),
                           params={"agent_id": agent_id}, json={"reason": "deny"}).status_code == 403
        revoked = copy.deepcopy(doc)
        revoked["memberships"] = [g for g in revoked["memberships"] if g["identity_id"] != "worker"]
        revoked["identities"] = [i for i in revoked["identities"] if i["id"] != "worker"]
        asyncio.run(apply(cfg.database_url, revoked))
        assert client.post(path + "/lease/renew", headers=headers("unbound"), json=renewal).status_code == 403
        for action, body in (("submit", {"output": {}}), ("fail", {"error": "deny"})):
            result = client.post(path + "/" + action,
                                 headers={**headers("unbound"), "X-Attempt-Lease": grant["lease_token"]},
                                 params={"agent_id": agent_id}, json=body)
            assert result.status_code == 403
        # Revocation must not consume a lease or mark the task complete.
        assert client.get(f"/tasks/{tasks[0]}", headers=headers("root")).json()["status"] == "in_progress"
