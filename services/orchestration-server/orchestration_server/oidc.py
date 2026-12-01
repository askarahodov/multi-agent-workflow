"""Pinned offline OIDC access-token verification for project IAM.

No discovery, remote key fetching, login UI, token persistence or claims-based
privilege escalation. The operator distributes trusted public JWKS; rotate by
coordinated restart. Local membership remains the authorization authority.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from fastapi import Request
from starlette.responses import JSONResponse

from shared import auth_middleware as auth_policy
from shared.auth_middleware import AuthContext, AuthMiddleware, Role

MAX_TOKEN = 16_384
MAX_LIFETIME = 900
HEX = re.compile(r"[0-9a-f]{64}")
KID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
TICKET = re.compile(r"oidc-([0-9a-f]{64})-([0-9a-f]{64})-([0-9]{1,12})")


def strict_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def validate_issuer(issuer):
    if (type(issuer) is not str or len(issuer) > 1024
            or any(ord(c) < 33 or ord(c) == 127 for c in issuer)):
        raise ValueError("invalid pinned issuer")
    parsed = urlsplit(issuer)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or "?" in issuer or "#" in issuer):
        raise ValueError("OIDC issuer must be an HTTPS URL without userinfo/query/fragment")
    return issuer


def subject_digest(issuer, subject):
    validate_issuer(issuer)
    if (type(subject) is not str or not 1 <= len(subject) <= 255
            or any(ord(c) < 32 or ord(c) == 127 for c in subject)):
        raise ValueError("invalid OIDC subject")
    return sha(canonical(["oidc-subject-v1", issuer, subject]))


def identity_marker(subject_sha256):
    if type(subject_sha256) is not str or not HEX.fullmatch(subject_sha256):
        raise ValueError("invalid OIDC subject digest")
    # Required legacy unique column, NOT an API key digest that may authenticate.
    return sha("oidc-identity-v1:" + subject_sha256)


@dataclass(frozen=True)
class OidcContext(AuthContext):
    subject_sha256: str
    expires_at: int
    config_sha256: str


class OidcVerifier:
    def __init__(self, *, issuer, audience, jwks_file):
        import jwt
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

        self.issuer = validate_issuer(issuer)
        if (type(audience) is not str or not 1 <= len(audience) <= 255
                or any(ord(c) < 33 or ord(c) == 127 for c in audience)):
            raise ValueError("invalid pinned audience")
        self.audience = audience
        self._jwt = jwt
        with Path(jwks_file).open("rb") as handle:
            raw = handle.read(131_073)
        if len(raw) > 131_072:
            raise ValueError("OIDC JWKS too large")
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_pairs)
        if type(document) is not dict or set(document) != {"keys"}:
            raise ValueError("invalid pinned JWKS")
        entries = document["keys"]
        if type(entries) is not list or not 1 <= len(entries) <= 32:
            raise ValueError("invalid pinned JWKS key count")
        self.keys = {}
        for entry in entries:
            if type(entry) is not dict or type(entry.get("kid")) is not str or not KID.fullmatch(entry["kid"]):
                raise ValueError("invalid JWKS kid")
            kid = entry["kid"]
            if kid in self.keys:
                raise ValueError("duplicate JWKS kid")
            if (entry.get("kty") != "RSA" or entry.get("alg", "RS256") != "RS256"
                    or entry.get("use", "sig") != "sig"
                    or ("key_ops" in entry and entry["key_ops"] != ["verify"])
                    or any(field in entry for field in ("d", "p", "q", "dp", "dq", "qi", "oth"))
                    or not isinstance(entry.get("n"), str) or not isinstance(entry.get("e"), str)):
                raise ValueError("JWKS must contain only public RS256 verification keys")
            key = jwt.algorithms.RSAAlgorithm.from_jwk(canonical(entry))
            if not isinstance(key, RSAPublicKey) or not 2048 <= key.key_size <= 4096:
                raise ValueError("unsupported RSA verification key size")
            self.keys[kid] = key
        # A coordinated change of issuer, audience or keyset invalidates old
        # ticket bindings. No token, private key or raw subject in the store.
        self.config_sha256 = sha(canonical(["oidc-config-v1", issuer, audience, document]))

    def context(self, digest, exp):
        return OidcContext(api_key="", roles={Role.READ, Role.WRITE}, subject="oidc-" + digest,
                           subject_sha256=digest, expires_at=exp, config_sha256=self.config_sha256)

    def verify(self, token):
        if type(token) is not str or not 1 <= len(token) <= MAX_TOKEN:
            raise ValueError("invalid access token")
        parts = token.split(".")
        if len(parts) != 3 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
            raise ValueError("invalid access token")
        # Reject ambiguous/duplicate header and payload keys before using the
        # library's verified claims. Never choose a key URL supplied by a JWT.
        def decode(part):
            try:
                return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)),
                                  object_pairs_hook=strict_pairs)
            except RecursionError:
                raise ValueError("access token JSON nesting exceeds parser limit") from None
        header, payload = decode(parts[0]), decode(parts[1])
        if type(header) is not dict or type(payload) is not dict:
            raise ValueError("invalid access token")
        if (header.get("alg") != "RS256" or type(header.get("kid")) is not str
                or header["kid"] not in self.keys
                or any(k in header for k in ("jku", "jwk", "x5u", "x5c", "crit", "b64"))):
            raise ValueError("untrusted token header")
        # RFC 9068 access token or Keycloak access-token convention. Reject
        # generic ID tokens even if issuer/audience/signature otherwise match.
        if not (header.get("typ") in ("at+jwt", "application/at+jwt")
                or (header.get("typ") == "JWT" and payload.get("typ") == "Bearer")):
            raise ValueError("access token type required")
        for claim in ("iat", "exp", "nbf"):
            if claim in payload and type(payload[claim]) is not int:
                raise ValueError("invalid token time claim")
        claims = self._jwt.decode(
            token, self.keys[header["kid"]], algorithms=["RS256"],
            issuer=self.issuer, audience=self.audience,
            options={"require": ["iss", "aud", "sub", "iat", "exp"]},
            leeway=0,
        )
        if (type(claims["iat"]) is not int or type(claims["exp"]) is not int
                or not 0 < claims["exp"] - claims["iat"] <= MAX_LIFETIME
                or not claims["iat"] <= time.time() < claims["exp"]):
            raise ValueError("invalid access token lifetime")
        return self.context(subject_digest(self.issuer, claims["sub"]), claims["exp"])

    def resolve_ticket(self, principal):
        match = TICKET.fullmatch(principal)
        if not match or match[1] != self.config_sha256:
            return None
        expiry = int(match[3])
        if not time.time() < expiry <= time.time() + MAX_LIFETIME:
            return None
        return self.context(match[2], expiry)


def ticket_subject(auth):
    if not isinstance(auth, OidcContext) or time.time() >= auth.expires_at:
        raise PermissionError("expired OIDC authorization")
    return f"oidc-{auth.config_sha256}-{auth.subject_sha256}-{auth.expires_at}"


class OidcAuthMiddleware(AuthMiddleware):
    """Bearer is OIDC-only in this mode; existing keys use X-API-Key only."""
    def __init__(self, app, *, verifier):
        super().__init__(app)
        self.verifier = verifier

    async def dispatch(self, request: Request, call_next):
        authorization = request.headers.getlist("authorization")
        api_keys = request.headers.getlist(auth_policy.API_KEY_HEADER_NAME)
        query = request.query_params
        mixed = (len(authorization) > 1 or len(api_keys) > 1
                 or bool(authorization and api_keys)
                 or any(key.lower().replace("-", "_") in ("access_token", "id_token", "api_key")
                        for key in query.keys())
                 or bool(authorization and "stream_ticket" in query))
        def unauthorized():
            return JSONResponse(status_code=401, content={"detail": "Invalid authentication"},
                                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
        if mixed or not auth_policy.AUTH_ENABLED:
            return unauthorized()
        if not authorization:
            return await super().dispatch(request, call_next)
        header = authorization[0]
        if not header.startswith("Bearer "):
            return unauthorized()
        try:
            context = self.verifier.verify(header[7:])
        except (ValueError, TypeError, OverflowError, UnicodeError, self.verifier._jwt.PyJWTError):
            return unauthorized()
        request.state.auth = context
        return await call_next(request)
