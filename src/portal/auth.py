import base64
import hashlib
import os
import re
import secrets
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from .state import now

SIGN_IN_SECONDS = 300


def secret(name):
    file = os.getenv(name + "_FILE")
    try:
        return (Path(file).read_text() if file else os.getenv(name, "")).strip()
    except (OSError, UnicodeError):
        return ""


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=2, maxmem=64 * 1024**2)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Input):
    username: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    password: str = Field(min_length=12, max_length=256)


class Bootstrap(Login):
    secret: str = Field(max_length=512)


def equal(actual, expected):
    return secrets.compare_digest(actual.encode(), expected.encode())


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current(request: Request):
    auth = request.app.state.auth
    with auth.state.connect() as db:
        row = db.execute(
            "SELECT * FROM sessions WHERE id=? AND expires>?", (digest(request.cookies.get("portal", "")), now())
        ).fetchone()
    if row and (
        (row["source"] == "local" and auth.local)
        or (auth.issuer and row["source"] == auth.source and auth.role(row["username"]) == row["role"])
    ):
        return row


def require(request: Request):
    user = current(request)
    if not user:
        raise HTTPException(401, "Sign in first")
    if request.method != "GET" and not equal(request.headers.get("X-CSRF-Token", ""), user["csrf"]):
        raise HTTPException(403, "Refresh your session")
    return user


def admin(user=Depends(require)):
    if user["role"] != "admin":
        raise HTTPException(403, "Administrator required")
    return user


class Auth:
    def __init__(self, state):
        self.state = state
        self.origin = os.getenv("PORTAL_ORIGIN", "").rstrip("/")
        self.secure = self.origin.startswith("https://")
        if self.origin:
            parsed = urlsplit(self.origin)
            if (
                not parsed.hostname
                or parsed.username
                or parsed.query
                or parsed.fragment
                or parsed.path
                or not (self.secure or parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"})
            ):
                raise RuntimeError("Use an HTTPS PORTAL_ORIGIN or loopback HTTP")
        self.local = os.getenv("PORTAL_AUTH", "local") == "local"
        self.issuer = os.getenv("OIDC_ISSUER", "")
        self.client = os.getenv("OIDC_CLIENT_ID", "")
        self.domain = os.getenv("OIDC_GOOGLE_WORKSPACE_DOMAIN", "").strip().lower()
        self.admins = {item.strip().lower() for item in os.getenv("OIDC_ADMIN_EMAILS", "").split(",") if item.strip()}
        self.source = self.issuer
        if self.domain:
            if self.issuer != "https://accounts.google.com":
                raise RuntimeError("Workspace requires OIDC_ISSUER=https://accounts.google.com")
            if not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in self.domain.split(".")
            ):
                raise RuntimeError("Invalid OIDC_GOOGLE_WORKSPACE_DOMAIN")
            if any(not self.workspace_email(email) for email in self.admins):
                raise RuntimeError("Check OIDC_ADMIN_EMAILS against the Workspace domain")
            self.source = f"workspace:{self.domain}:{self.client}"
        elif self.admins:
            raise RuntimeError("OIDC_ADMIN_EMAILS requires OIDC_GOOGLE_WORKSPACE_DOMAIN")
        # Sign-in state lives in a cookie signed with this key, so a restart ends sign-ins in progress.
        self.key = secrets.token_bytes(32)
        # States whose code was, or is being, exchanged. Only a successful exchange stays until expiry.
        self.used = {}
        self.discovery = (0, None)
        self.lock = Lock()
        if self.issuer:
            if not (
                self.issuer.startswith("https://")
                and self.client
                and self.origin
                and (self.secure or urlsplit(self.origin).hostname in {"localhost", "127.0.0.1", "::1"})
            ):
                raise RuntimeError("Configure HTTPS OIDC_ISSUER, OIDC_CLIENT_ID and secure PORTAL_ORIGIN")
        elif not self.local:
            raise RuntimeError("OIDC_ISSUER required when local login is disabled")
        self.initial = ""
        if self.unconfigured():
            self.initial = secret("PORTAL_BOOTSTRAP_SECRET")
            if not self.initial:
                if os.getenv("PORTAL_BOOTSTRAP_SECRET_FILE"):
                    raise RuntimeError("Check PORTAL_BOOTSTRAP_SECRET_FILE")
                if not state.bootstrap.exists():
                    with open(state.bootstrap, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
                        file.write(secrets.token_urlsafe(32) + "\n")
                self.initial = state.bootstrap.read_text().strip()
            if len(self.initial) < 16:
                raise RuntimeError("Use at least 16 characters for PORTAL_BOOTSTRAP_SECRET")

    def workspace_email(self, email):
        return (
            isinstance(email, str)
            and email.isascii()
            and re.fullmatch(r"[^@\s]+@" + re.escape(self.domain), email.lower()) is not None
        )

    def role(self, subject):
        if self.domain:
            if self.workspace_email(subject):
                return "admin" if subject in self.admins else "reader"
            return None
        for role in ("admin", "reader"):
            if subject in os.getenv(f"OIDC_{role.upper()}_SUBJECTS", "").split(",") and subject:
                return role

    def unconfigured(self):
        with self.state.connect() as db:
            return self.local and not db.execute("SELECT 1 FROM users").fetchone()

    def session(self, user):
        return dict(
            username=user["username"] if user else None,
            role=user["role"] if user else None,
            csrf=user["csrf"] if user else None,
            bootstrap=self.unconfigured(),
            oidc=bool(self.issuer),
            local=self.local,
        )

    def issue(self, response, username, role, source):
        token = secrets.token_urlsafe()
        csrf = secrets.token_urlsafe()
        with self.state.connect() as db:
            db.execute("DELETE FROM sessions WHERE expires<=?", (now(),))
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                (digest(token), username, role, csrf, now() + 28800, source),
            )
        response.set_cookie("portal", token, httponly=True, secure=self.secure, samesite="lax", max_age=28800)
        return self.session(dict(username=username, role=role, csrf=csrf))

    def register(self, app):
        @app.get("/api/session")
        def session(request: Request):
            return self.session(current(request))

        @app.post("/api/bootstrap")
        def bootstrap(body: Bootstrap, response: Response):
            with self.lock:
                if not self.unconfigured():
                    raise HTTPException(409, "Local setup unavailable")
                if not equal(body.secret, self.initial):
                    raise HTTPException(403, "Invalid setup secret")
                salt = os.urandom(16)
                with self.state.connect() as db:
                    db.execute(
                        "INSERT INTO users VALUES(?,?,?,?)",
                        (body.username, salt, password_hash(body.password, salt), "admin"),
                    )
                self.initial = ""
                self.state.bootstrap.unlink(missing_ok=True)
            return self.issue(response, body.username, "admin", "local")

        @app.post("/api/login")
        def login(body: Login, response: Response):
            with self.state.connect() as db:
                row = db.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
            with self.lock:
                hashed = password_hash(body.password, row["salt"] if row else os.urandom(16))
            if not self.local or not row or not secrets.compare_digest(hashed, row["digest"]):
                raise HTTPException(401, "Invalid credentials")
            return self.issue(response, body.username, row["role"], "local")

        @app.post("/api/logout")
        def logout(response: Response, user=Depends(require)):
            with self.state.connect() as db:
                db.execute("DELETE FROM sessions WHERE id=?", (user["id"],))
            response.delete_cookie("portal")
            return self.session(None)

        app.get("/auth/login")(self.start)
        app.get("/auth/callback")(self.callback)

    def discover(self):
        expires, meta = self.discovery
        if monotonic() < expires:
            return meta
        try:
            result = httpx.get(self.issuer.rstrip("/") + "/.well-known/openid-configuration", timeout=10)
            meta = result.raise_for_status().json()
            if meta["issuer"] != self.issuer or any(
                not meta[key].startswith("https://") for key in ("authorization_endpoint", "token_endpoint", "jwks_uri")
            ):
                raise ValueError
        except Exception:
            raise HTTPException(502, "Check OIDC discovery") from None
        self.discovery = (monotonic() + SIGN_IN_SECONDS, meta)
        return meta

    def start(self):
        if not self.issuer:
            raise HTTPException(404, "OIDC disabled")
        meta = self.discover()
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe()
        nonce = secrets.token_urlsafe()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = urlencode(
            dict(
                client_id=self.client,
                scope="openid email" if self.domain else "openid",
                response_type="code",
                redirect_uri=self.origin + "/auth/callback",
                nonce=nonce,
                state=state,
                code_challenge=challenge,
                code_challenge_method="S256",
            )
        )
        response = RedirectResponse(meta["authorization_endpoint"] + "?" + query, 303)
        flow = dict(state=state, nonce=nonce, verifier=verifier, exp=now() + SIGN_IN_SECONDS)
        response.set_cookie(
            "oidc",
            jwt.encode(flow, self.key, algorithm="HS256"),
            httponly=True,
            secure=self.secure,
            samesite="lax",
            max_age=SIGN_IN_SECONDS,
        )
        return response

    def callback(self, request: Request, state: str = "", code: str = ""):
        try:
            response = self.complete(request, state, code)
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, exc.status_code)
        response.delete_cookie("oidc")
        return response

    def complete(self, request, state, code):
        denied = HTTPException(403, "OIDC sign-in denied")
        try:
            flow = jwt.decode(
                request.cookies.get("oidc", ""),
                self.key,
                algorithms=["HS256"],
                options={"require": ["exp", "state", "nonce", "verifier"]},
            )
        except jwt.InvalidTokenError:
            raise denied from None
        if not code or not equal(flow["state"], state):
            raise denied
        meta, nonce, verifier = self.discover(), flow["nonce"], flow["verifier"]
        with self.lock:
            self.used = {key: expires for key, expires in self.used.items() if expires > now()}
            if state in self.used:
                raise denied
            self.used[state] = flow["exp"]
        try:
            data = dict(
                client_id=self.client,
                grant_type="authorization_code",
                code=code,
                redirect_uri=self.origin + "/auth/callback",
                code_verifier=verifier,
            )
            if credential := secret("OIDC_CLIENT_SECRET"):
                data["client_secret"] = credential
            token = httpx.post(meta["token_endpoint"], data=data, timeout=10).raise_for_status().json()["id_token"]
        except Exception:
            # Nothing was issued, so no record is needed.
            with self.lock:
                self.used.pop(state, None)
            raise denied from None
        try:
            keys = httpx.get(meta["jwks_uri"], timeout=10).raise_for_status().json()["keys"]
            kid = jwt.get_unverified_header(token)["kid"]
            (key,) = [k for k in keys if k.get("kid") == kid and k.get("use", "sig") == "sig" and k["kty"] == "RSA"]
            claims = jwt.decode(
                token,
                jwt.PyJWK.from_dict(key, algorithm="RS256").key,
                algorithms=["RS256"],
                audience=self.client,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "sub", "nonce"]},
            )
            username = claims["sub"]
            if self.domain:
                hosted_domain = claims.get("hd")
                if (
                    claims.get("email_verified") is not True
                    or not isinstance(hosted_domain, str)
                    or not hosted_domain.isascii()
                    or hosted_domain.lower() != self.domain
                ):
                    raise ValueError
                if not self.workspace_email(claims.get("email")):
                    raise ValueError
                username = claims["email"].lower()
            role = self.role(username)
            if (
                not role
                or claims["nonce"] != nonce
                or claims.get("azp", self.client) != self.client
                or isinstance(claims["aud"], list)
                and len(claims["aud"]) > 1
                and "azp" not in claims
            ):
                raise ValueError
        except Exception:
            raise denied from None
        response = RedirectResponse("/", 303)
        self.issue(response, username, role, self.source)
        return response
