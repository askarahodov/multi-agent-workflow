"""Offline OIDC signature, scope, expiry and immutable-binding regressions."""
from __future__ import annotations

import asyncio
import base64
import copy
from dataclasses import replace
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from orchestration_server.api import build_app
from orchestration_server.oidc import OidcVerifier, identity_marker, subject_digest, ticket_subject
from orchestration_server.iam_provision import parse_snapshot
from orchestration_server.stream_tickets import StreamTicketStore, StreamTicketRateLimited
from test_project_iam import apply, enable, headers, seed, settings, KEYS

ISSUER = "https://idp.example.test/realms/maw"
AUDIENCE = "maw-orchestration"
SUBJECT = "human-oidc-alice"


@pytest.fixture
def signing(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    public.update({"kid": "test-key", "alg": "RS256", "use": "sig"})
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [public]}))
    return key, jwks


def token(key, *, overrides=None, header=None, alg="RS256"):
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "iat": now,
              "exp": now + 300, "typ": "Bearer",
              "realm_access": {"roles": ["platform-admin", "admin"]}}
    claims.update(overrides or {})
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": "test-key", **(header or {})})


def add_oidc(doc, project):
    result = copy.deepcopy(doc)
    result["schema_version"] = 2
    result["oidc_bindings"] = [{"identity_id": "oidc-alice", "issuer": ISSUER, "subject": SUBJECT}]
    result["identities"].append({"id": "oidc-alice", "kind": "human", "active": True,
                                 "key_sha256": identity_marker(subject_digest(ISSUER, SUBJECT))})
    result["memberships"].append({"identity_id": "oidc-alice", "scope_kind": "project",
                                  "scope_id": project, "role": "engineer"})
    return result


def test_oidc_full_api_scopes_tickets_and_revocation(monkeypatch, tmp_path, signing):
    enable(monkeypatch)
    cfg, doc, projects, runs, *_ = seed(tmp_path)
    key, jwks = signing
    doc = add_oidc(doc, projects[0])
    asyncio.run(apply(cfg.database_url, doc))
    strict = replace(settings(tmp_path, strict=True), oidc_issuer=ISSUER,
                     oidc_audience=AUDIENCE, oidc_jwks_file=str(jwks))
    signed = token(key)
    bearer = {"Authorization": "Bearer " + signed}
    with TestClient(build_app(strict)) as c:
        for prefix in ("", "/api/v1"):
            assert [x["id"] for x in c.get(prefix + "/projects", headers=bearer).json()] == [projects[0]]
            assert c.get(prefix + f"/workflows/runs/{runs[1]}", headers=bearer).status_code == 403
            assert c.get(prefix + "/agents", headers=bearer).status_code == 403
            assert c.post(prefix + "/admin/recover", headers=bearer).status_code == 403
            assert c.post(prefix + "/contracts", headers=bearer,
                          json={"name": "oidc-contract-" + prefix, "project_id": projects[0], "schema": {}}).status_code == 201
            assert c.post(prefix + "/contracts", headers=bearer,
                          json={"name": "foreign", "project_id": projects[1], "schema": {}}).status_code == 403
            assert c.get(prefix + "/projects", headers=headers("root")).status_code == 200
        assert c.get("/projects", headers={**bearer, **headers("root")}).status_code == 401
        assert c.get("/projects", headers={"Authorization": "Bearer " + KEYS["root"]}).status_code == 401
        assert c.get("/projects", params={"access_token": signed}).status_code == 401
        # Even if the known synthetic-marker preimage is installed as an
        # API key, it may not authenticate an OIDC-bound identity.
        preimage = "oidc-identity-v1:" + subject_digest(ISSUER, SUBJECT)
        monkeypatch.setattr("shared.auth_middleware.WRITE_API_KEYS", {KEYS["alice"], preimage})
        assert c.get("/projects", headers={"X-API-Key": preimage}).status_code == 403
        url = f"/api/v1/workflows/runs/{runs[0]}"
        issue = lambda: c.post(url + "/stream-tickets", headers=bearer, json={"transport": "sse"})
        response = issue()
        assert response.status_code == 200, response.text
        spent = response.json()["ticket"]
        assert c.get(url + "/events", params={"stream_ticket": spent, "max_events": 1}).status_code == 200
        unspent = issue().json()["ticket"]
        revoked = copy.deepcopy(doc)
        revoked["memberships"] = [g for g in revoked["memberships"] if g["identity_id"] != "oidc-alice"]
        asyncio.run(apply(cfg.database_url, revoked))
        assert c.get("/projects", headers=bearer).status_code == 403
        assert c.get(url + "/events", params={"stream_ticket": unspent, "max_events": 1}).status_code == 403


@pytest.mark.parametrize("changes,head", [
    ({"iss": "https://wrong.example.test"}, {}),
    ({"aud": "wrong"}, {}),
    ({"sub": ""}, {}),
    ({"exp": 1}, {}),
    ({"iat": 1}, {}),
    ({"exp": True}, {}),
    ({"typ": "ID"}, {}),
    ({}, {"kid": "untrusted"}),
    ({}, {"jku": "https://attacker.example.test/key"}),
    ({}, {"crit": ["unknown"]}),
])
def test_bad_token_claims_and_header_rejected(signing, changes, head):
    key, jwks = signing
    v = OidcVerifier(issuer=ISSUER, audience=AUDIENCE, jwks_file=jwks)
    with pytest.raises((ValueError, jwt.PyJWTError)):
        v.verify(token(key, overrides=changes, header=head))


def test_wrong_signature_alg_none_expiry_and_config_rotation(signing, monkeypatch):
    key, jwks = signing
    v = OidcVerifier(issuer=ISSUER, audience=AUDIENCE, jwks_file=jwks)
    wrong = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for invalid in (token(wrong), token("untrusted", alg="HS256"), token(None, alg="none")):
        with pytest.raises((ValueError, jwt.PyJWTError)):
            v.verify(invalid)
    ctx = v.verify(token(key))
    bound = ticket_subject(ctx)
    assert v.resolve_ticket(bound) == ctx
    rotated = OidcVerifier(issuer=ISSUER, audience="other", jwks_file=jwks)
    assert rotated.resolve_ticket(bound) is None
    monkeypatch.setattr("orchestration_server.oidc.time.time", lambda: ctx.expires_at + 1)
    assert v.resolve_ticket(bound) is None
    with pytest.raises(PermissionError):
        ticket_subject(ctx)


def test_oidc_startup_and_binding_immutability(monkeypatch, tmp_path, signing):
    enable(monkeypatch)
    key, jwks = signing
    with pytest.raises(ValueError, match="complete pinned"):
        build_app(replace(settings(tmp_path, strict=True), oidc_issuer=ISSUER))
    with pytest.raises(ValueError, match="requires project IAM"):
        build_app(replace(settings(tmp_path), oidc_issuer=ISSUER, oidc_audience=AUDIENCE, oidc_jwks_file=str(jwks)))
    cfg, legacy, projects, *_ = seed(tmp_path)
    doc = add_oidc(legacy, projects[0])
    asyncio.run(apply(cfg.database_url, doc))
    with pytest.raises(ValueError, match="requires snapshot v2"):
        asyncio.run(apply(cfg.database_url, legacy))
    invalid = copy.deepcopy(doc)
    invalid["memberships"].append({"identity_id": "oidc-alice", "scope_kind": "platform",
                                   "scope_id": "platform", "role": "platform-admin"})
    with pytest.raises(ValueError, match="OIDC identity"):
        parse_snapshot(invalid)
    invalid = copy.deepcopy(doc)
    invalid["oidc_bindings"][0]["subject"] = "someone-else"
    invalid["identities"][-1]["key_sha256"] = identity_marker(subject_digest(ISSUER, "someone-else"))
    with pytest.raises(ValueError, match="OIDC binding replacement"):
        asyncio.run(apply(cfg.database_url, invalid))


def test_oidc_ticket_rate_limit_cannot_be_reset_by_new_token_expiry(tmp_path):
    store = StreamTicketStore(str(tmp_path / "rate.db"))
    for i in range(60):
        store.issue(principal=f"expiry-{i}", run_id="run", transport="sse", rate_principal="stable-identity")
    with pytest.raises(StreamTicketRateLimited):
        store.issue(principal="new-expiry", run_id="run", transport="sse", rate_principal="stable-identity")


@pytest.mark.parametrize("segment", [0, 1])
def test_excessively_nested_jwt_json_returns_401(monkeypatch, tmp_path, signing, segment):
    enable(monkeypatch)
    key, jwks = signing
    strict = replace(settings(tmp_path, strict=True), oidc_issuer=ISSUER,
                     oidc_audience=AUDIENCE, oidc_jwks_file=str(jwks))
    parts = token(key).split(".")
    nested = b"[" * 4000 + b"0" + b"]" * 4000
    parts[segment] = base64.urlsafe_b64encode(nested).decode().rstrip("=")
    malformed = ".".join(parts)
    verifier = OidcVerifier(issuer=ISSUER, audience=AUDIENCE, jwks_file=jwks)
    with pytest.raises(ValueError):
        verifier.verify(malformed)
    with TestClient(build_app(strict)) as client:
        response = client.get("/projects", headers={"Authorization": "Bearer " + malformed})
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid authentication"}
