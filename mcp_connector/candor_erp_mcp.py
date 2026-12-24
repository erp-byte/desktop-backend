#!/usr/bin/env python3
"""Candor ERP connector for Claude: one remote MCP server for every ERP module.

    Claude  --HTTPS + OAuth-->  this connector  --HTTP + the user's ERP login-->  ERP backend

* It talks to the ERP's own HTTP API. It never opens the database and holds no
  database password.
* Each person signs in on this connector's login page with their own ERP phone
  number and password. Claude then acts as that ERP user, so the ERP's roles,
  warehouse scope and audit trail apply unchanged. Passwords are passed to the
  ERP and never stored here.
* The endpoint list is read live from the ERP's /openapi.json, so every module
  is covered and a new ERP endpoint appears here without a code change.
* Read-only unless MCP_ALLOW_WRITES=true. Users, roles, permissions, webhooks
  and file uploads are never reachable through the connector.

Settings (environment variables, or a .env file next to this file)
------------------------------------------------------------------
  ERP_API_URL           required  ERP backend base URL, e.g. http://127.0.0.1:8000
  MCP_PUBLIC_URL        required  this connector's public address, e.g. https://mcp.example.com
                                  (its own host name, no path; HTTPS on port 443)
  MCP_HOST              127.0.0.1 address to listen on (keep it behind nginx)
  MCP_PORT              8765
  MCP_ALLOW_WRITES      false     true lets Claude call POST/PUT/PATCH/DELETE endpoints
  MCP_STATE_DB          ./connector_state.sqlite3   sign-in state (keep it private)
  MCP_MAX_RESULT_CHARS  40000     size cap of one tool result
  MCP_ALLOWED_REDIRECTS https://claude.ai/api/mcp/auth_callback   comma-separated
  ERP_TIMEOUT_SECONDS   60

Run
---
  pip install -r requirements.txt        (Python 3.11 or newer)
  python candor_erp_mcp.py --check       (checks the settings and the ERP link)
  python candor_erp_mcp.py

Put nginx with a TLS certificate in front and pass everything through:

  server {
      server_name mcp.example.com;       # listen 443 ssl; certificate via certbot
      location / {
          proxy_pass http://127.0.0.1:8765;
          proxy_set_header Host $host;
          proxy_set_header X-Real-IP $remote_addr;
          proxy_set_header X-Forwarded-Proto $scheme;
          proxy_read_timeout 300s;
      }
  }

Run one process only (no --workers): sign-in state and locks live in it.

Add it to Claude: Customize -> Connectors -> Add custom connector, URL
https://mcp.example.com/mcp, sign-in method OAuth (automatic registration).
"""

import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, quote, urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

logger = logging.getLogger("candor_erp_mcp")

SERVER_NAME = "candor_erp_mcp"
SCOPE = "erp"
MCP_PATH = "/mcp"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

ACCESS_TOKEN_TTL = 3600  # connector token Claude holds; refreshed by Claude
REFRESH_TOKEN_TTL = 30 * 86400  # upper bound; the ERP session (8 h idle) ends it sooner
REFRESH_GRACE = 60  # a rotated refresh token still works this long, for a retried request
LOGIN_TTL = 600  # time allowed on the login page
AUTH_CODE_TTL = 300
LOGIN_ATTEMPTS_PER_PAGE = 5
LOGIN_FAILURES_PER_IP = 20  # per LOGIN_IP_WINDOW seconds
LOGIN_IP_WINDOW = 300
MAX_PENDING_LOGINS = 2000
MAX_CLIENTS = 2000
CATALOG_TTL = 900  # seconds before /openapi.json is read again
ACCESS_SKEW = 30  # refresh the ERP token this long before it expires

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

# Never reachable through the connector, whatever the user's ERP role.
BLOCKED_PREFIXES: tuple[tuple[str, str], ...] = (
    ("/api/v1/auth", "sign-in, users, roles and permissions are managed in the ERP itself"),
    ("/api/v1/webhooks", "webhook administration is not available through the connector"),
    ("/api/v1/ws", "live-update sockets are not available through the connector"),
    ("/internal", "internal endpoint"),
)
BLOCKED_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("email-action", "approval links are for the emailed approver only"),
)
ALWAYS_ALLOWED = {("GET", "/api/v1/auth/me")}


# ───────────────────────────── settings ─────────────────────────────


def load_env_file(path: Path) -> None:
    """Read KEY=VALUE lines into os.environ. A value already set in the environment wins."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


@dataclass(frozen=True)
class Config:
    erp_api_url: str
    public_url: str
    host: str
    port: int
    allow_writes: bool
    state_db: Path
    max_result_chars: int
    erp_timeout: float
    allowed_redirects: tuple[str, ...]

    @property
    def resource_url(self) -> str:
        return self.public_url + MCP_PATH

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_url).netloc

    @classmethod
    def from_env(cls) -> "Config":
        def need(name: str) -> str:
            value = os.environ.get(name, "").strip().rstrip("/")
            if not value:
                raise SystemExit(f"{name} is not set. See the settings list at the top of {Path(__file__).name}.")
            return value

        erp = need("ERP_API_URL")
        if urlsplit(erp).scheme not in ("http", "https"):
            raise SystemExit("ERP_API_URL must start with http:// or https://")

        public = need("MCP_PUBLIC_URL")
        parts = urlsplit(public)
        if parts.path or parts.query or parts.fragment:
            raise SystemExit("MCP_PUBLIC_URL must be just scheme and host, e.g. https://mcp.example.com")
        if parts.scheme != "https" and parts.hostname not in LOOPBACK_HOSTS:
            raise SystemExit("MCP_PUBLIC_URL must be https:// (plain http is accepted for localhost only)")

        redirects = os.environ.get("MCP_ALLOWED_REDIRECTS", CLAUDE_CALLBACK)
        default_db = Path(__file__).with_name("connector_state.sqlite3")
        return cls(
            erp_api_url=erp,
            public_url=public,
            host=os.environ.get("MCP_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=int(os.environ.get("MCP_PORT", "8765")),
            allow_writes=os.environ.get("MCP_ALLOW_WRITES", "false").strip().lower() in ("1", "true", "yes", "on"),
            state_db=Path(os.environ.get("MCP_STATE_DB", "").strip() or default_db),
            max_result_chars=max(4000, int(os.environ.get("MCP_MAX_RESULT_CHARS", "40000"))),
            erp_timeout=float(os.environ.get("ERP_TIMEOUT_SECONDS", "60")),
            allowed_redirects=tuple(u.strip() for u in redirects.split(",") if u.strip()),
        )


def redirect_allowed(uri: str, allowed: tuple[str, ...]) -> bool:
    """Only Claude's callback, plus loopback for desktop tools such as Claude Code.

    Client registration is open to anyone, so without this a stranger could register
    their own site as the place the sign-in result is sent to.
    """
    parts = urlsplit(uri)
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return True
    return uri in allowed


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ───────────────────────────── sign-in state (SQLite) ─────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_client (
    client_id  TEXT PRIMARY KEY,
    data       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS erp_session (
    session_id         TEXT PRIMARY KEY,
    user_id            TEXT,
    phone              TEXT,
    full_name          TEXT,
    access_token       TEXT NOT NULL,
    access_expires_at  INTEGER NOT NULL,
    refresh_token      TEXT NOT NULL,
    refresh_expires_at INTEGER NOT NULL,
    created_at         INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_token (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    session_id TEXT NOT NULL,
    client_id  TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_token_session ON oauth_token (session_id);
"""


class Store:
    """Registered Claude clients, connector tokens (hashed) and each user's ERP session.

    Every call is a sub-millisecond local query made from the event loop, so plain
    sqlite3 is used without a thread pool.
    """

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        try:
            os.chmod(path, 0o600)  # ERP session tokens live here
        except OSError:
            pass

    # clients
    def get_client(self, client_id: str) -> str | None:
        row = self.db.execute("SELECT data FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone()
        return row["data"] if row else None

    def save_client(self, client_id: str, data: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO oauth_client (client_id, data, created_at) VALUES (?, ?, ?)",
            (client_id, data, int(time.time())),
        )
        count = self.db.execute("SELECT COUNT(*) FROM oauth_client").fetchone()[0]
        if count > MAX_CLIENTS:  # registration is open; drop the oldest clients nobody signed in with
            self.db.execute(
                """DELETE FROM oauth_client WHERE client_id IN (
                       SELECT client_id FROM oauth_client
                        WHERE client_id NOT IN (SELECT client_id FROM oauth_token)
                        ORDER BY created_at LIMIT ?)""",
                (count - MAX_CLIENTS // 2,),
            )

    # ERP sessions
    def create_session(self, session_id: str, login: dict[str, Any]) -> None:
        now = int(time.time())
        user = login.get("user") or {}
        self.db.execute(
            "INSERT INTO erp_session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                str(user.get("user_id") or ""),
                user.get("phone"),
                user.get("full_name"),
                login["access_token"],
                now + int(login["expires_in"]),
                login["refresh_token"],
                now + int(login["refresh_expires_in"]),
                now,
            ),
        )

    def get_session(self, session_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM erp_session WHERE session_id = ?", (session_id,)).fetchone()

    def update_session_tokens(self, session_id: str, tokens: dict[str, Any]) -> None:
        now = int(time.time())
        self.db.execute(
            """UPDATE erp_session SET access_token = ?, access_expires_at = ?,
                      refresh_token = ?, refresh_expires_at = ? WHERE session_id = ?""",
            (
                tokens["access_token"],
                now + int(tokens["expires_in"]),
                tokens["refresh_token"],
                now + int(tokens["refresh_expires_in"]),
                session_id,
            ),
        )

    def delete_session(self, session_id: str) -> None:
        self.db.execute("DELETE FROM oauth_token WHERE session_id = ?", (session_id,))
        self.db.execute("DELETE FROM erp_session WHERE session_id = ?", (session_id,))

    # connector tokens
    def add_token(self, token: str, kind: str, session_id: str, client_id: str, expires_at: int) -> None:
        self.db.execute(
            "INSERT INTO oauth_token VALUES (?, ?, ?, ?, ?)",
            (token_hash(token), kind, session_id, client_id, expires_at),
        )

    def get_token(self, token: str, kind: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM oauth_token WHERE token_hash = ? AND kind = ? AND expires_at > ?",
            (token_hash(token), kind, int(time.time())),
        ).fetchone()

    def shorten_token(self, token: str, expires_at: int) -> None:
        self.db.execute(
            "UPDATE oauth_token SET expires_at = MIN(expires_at, ?) WHERE token_hash = ?",
            (expires_at, token_hash(token)),
        )

    def purge_expired(self) -> None:
        now = int(time.time())
        self.db.execute("DELETE FROM oauth_token WHERE expires_at <= ?", (now,))
        self.db.execute("DELETE FROM erp_session WHERE refresh_expires_at <= ?", (now,))
        self.db.execute("DELETE FROM oauth_token WHERE session_id NOT IN (SELECT session_id FROM erp_session)")


# ───────────────────────────── ERP HTTP client ─────────────────────────────


class SessionEnded(Exception):
    """The user's ERP session is gone (8 h idle, signed out, or revoked). They must sign in again."""


class ErpUnavailable(Exception):
    """The ERP could not be reached or answered with a server error."""


def error_message(resp: httpx.Response) -> str:
    """The human-readable part of an ERP error reply ({"error": code, "message": text, ...})."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text.strip()[:300] or f"HTTP {resp.status_code}"
    if isinstance(body, dict):
        for key in ("message", "detail", "error"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and isinstance(value.get("message"), str):
                return value["message"]
    return dumps(body)[:300]


class ErpClient:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self._http: httpx.AsyncClient | None = None
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.cfg.erp_api_url,
                timeout=self.cfg.erp_timeout,
                headers={"User-Agent": "candor-erp-mcp/1.0 (Claude connector)"},
            )
        return self._http

    async def login(self, phone: str, password: str) -> httpx.Response:
        return await self.http.post(
            "/api/v1/auth/login",
            json={
                "phone": phone,
                "password": password,
                "device_info": {"device_name": "Claude connector", "platform": "mcp"},
            },
        )

    async def logout(self, session_id: str) -> None:
        """Best effort: end the ERP session when Claude disconnects."""
        row = self.store.get_session(session_id)
        if row is None:
            return
        try:
            await self.http.post(
                "/api/v1/auth/logout",
                json={"refresh_token": row["refresh_token"]},
                headers={"Authorization": f"Bearer {row['access_token']}"},
            )
        except httpx.HTTPError as exc:
            logger.info("ERP logout failed for session %s: %s", session_id[:8], exc)

    async def _access_token(self, session_id: str, rejected: str | None = None) -> str:
        """A valid ERP access token for the session, refreshing it when due.

        The ERP rotates refresh tokens and treats a reused one as theft (it revokes the
        whole session), so refreshes are serialised per session and the new pair is
        saved before anything else runs. `rejected` is a token the ERP just refused.
        """
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            row = self.store.get_session(session_id)
            if row is None:
                self._locks.pop(session_id, None)
                raise SessionEnded("ERP session not found")
            now = time.time()
            current = row["access_token"]
            if current != rejected and row["access_expires_at"] - ACCESS_SKEW > now:
                return current
            if row["refresh_expires_at"] <= now:
                self.store.delete_session(session_id)
                self._locks.pop(session_id, None)
                raise SessionEnded("ERP session expired")
            try:
                resp = await self.http.post("/api/v1/auth/refresh", json={"refresh_token": row["refresh_token"]})
            except httpx.HTTPError as exc:
                raise ErpUnavailable(f"could not reach the ERP ({type(exc).__name__})") from exc
            if resp.status_code == 200:
                tokens = resp.json()
                self.store.update_session_tokens(session_id, tokens)
                return tokens["access_token"]
            if resp.status_code in (401, 403):
                self.store.delete_session(session_id)
                self._locks.pop(session_id, None)
                raise SessionEnded(error_message(resp))
            raise ErpUnavailable(f"ERP sign-in refresh failed (HTTP {resp.status_code})")

    async def request(
        self,
        session_id: str,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: Any = None,
    ) -> httpx.Response:
        """Call the ERP as the signed-in user. `path` must already be percent-encoded."""
        token = await self._access_token(session_id)
        for attempt in (1, 2):
            try:
                resp = await self.http.request(
                    method,
                    path,
                    params=params or None,
                    json=body if body is not None else None,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.TimeoutException as exc:
                raise ErpUnavailable(f"the ERP did not answer within {self.cfg.erp_timeout:.0f} s") from exc
            except httpx.HTTPError as exc:
                raise ErpUnavailable(f"could not reach the ERP ({type(exc).__name__})") from exc
            if resp.status_code != 401 or attempt == 2:
                return resp
            token = await self._access_token(session_id, rejected=token)  # refused: refresh once, retry
        raise AssertionError("unreachable")


# ───────────────────────────── endpoint catalogue (from /openapi.json) ─────────────────────────────


@dataclass
class Operation:
    method: str
    path: str  # template, e.g. /api/v1/so/{so_id}
    module: str
    feature: str
    summary: str
    description: str
    parameters: list[dict[str, Any]]
    body: dict[str, Any] | None  # {"content_type", "required", "schema"}
    response_schema: dict[str, Any] | None
    regex: re.Pattern[str]  # each {param} is one path segment
    greedy: re.Pattern[str]  # each {param} may span segments (FastAPI ":path" parameters)
    literal_segments: int
    haystack: str

    @property
    def is_upload(self) -> bool:
        return bool(self.body) and self.body["content_type"] == "multipart/form-data"


def blocked_reason(method: str, path: str) -> str | None:
    """Why a concrete path is off limits, or None. Checked on the final path of every call."""
    if (method, path) in ALWAYS_ALLOWED:
        return None
    lowered = path.lower().rstrip("/")
    for prefix, reason in BLOCKED_PREFIXES:
        if lowered == prefix or lowered.startswith(prefix + "/"):
            return reason
    for suffix, reason in BLOCKED_SUFFIXES:
        if lowered.endswith(suffix):
            return reason
    return None


def _template_regex(template: str, segment: str) -> re.Pattern[str]:
    parts = re.split(r"\{[^}]+\}", template)
    return re.compile(segment.join(re.escape(p) for p in parts))


def resolve_schema(schema: Any, components: dict[str, Any], depth: int = 0, seen: tuple[str, ...] = ()) -> Any:
    """Inline $ref, drop titles and fold `anyOf [X, null]` so a schema reads compactly."""
    if isinstance(schema, list):
        return [resolve_schema(item, components, depth, seen) for item in schema]
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if isinstance(ref, str):
        name = ref.rsplit("/", 1)[-1]
        if name in seen or depth >= 6:
            return {"type": "object", "note": f"{name} (not expanded)"}
        return resolve_schema(components.get(name, {}), components, depth + 1, seen + (name,))
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: resolve_schema(sub, components, depth, seen) for name, sub in value.items()}
        elif key == "anyOf" and isinstance(value, list):
            variants = [resolve_schema(v, components, depth, seen) for v in value]
            real = [v for v in variants if v != {"type": "null"}]
            if len(real) == 1 and len(variants) == 2 and isinstance(real[0], dict):
                out = {**real[0], **out, "nullable": True}
            else:
                out[key] = variants
        else:
            out[key] = resolve_schema(value, components, depth, seen)
    return out


class Catalog:
    """Every ERP endpoint, grouped by module, kept in step with the ERP's /openapi.json."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = asyncio.Lock()
        self._loaded_at = 0.0
        self.operations: list[Operation] = []
        self.components: dict[str, Any] = {}
        self._by_key: dict[tuple[str, str], Operation] = {}

    async def ensure(self, erp: ErpClient) -> None:
        if self.operations and time.time() - self._loaded_at < CATALOG_TTL:
            return
        async with self._lock:
            if self.operations and time.time() - self._loaded_at < CATALOG_TTL:
                return
            try:
                resp = await erp.http.get("/openapi.json")
                resp.raise_for_status()
                self.load(resp.json())
            except (httpx.HTTPError, ValueError) as exc:
                if not self.operations:
                    raise ErpUnavailable(
                        f"could not read the ERP endpoint list from {self.cfg.erp_api_url}/openapi.json "
                        f"({type(exc).__name__})"
                    ) from exc
                logger.warning("Endpoint list refresh failed, keeping the previous one: %s", exc)
                self._loaded_at = time.time() - CATALOG_TTL + 60  # try again in a minute

    def load(self, spec: dict[str, Any]) -> None:
        components = (spec.get("components") or {}).get("schemas") or {}
        operations: list[Operation] = []
        for path, item in (spec.get("paths") or {}).items():
            shared = item.get("parameters") or []
            for method, op in item.items():
                if method not in ("get", "post", "put", "patch", "delete") or not isinstance(op, dict):
                    continue
                tag = (op.get("tags") or ["Other"])[0]
                module, _, feature = tag.partition(" - ")
                content = (op.get("requestBody") or {}).get("content") or {}
                body = None
                if content:
                    ctype = "application/json" if "application/json" in content else next(iter(content))
                    body = {
                        "content_type": ctype,
                        "required": bool(op["requestBody"].get("required")),
                        "schema": content[ctype].get("schema") or {},
                    }
                ok = (op.get("responses") or {}).get("200") or (op.get("responses") or {}).get("201") or {}
                response_schema = ((ok.get("content") or {}).get("application/json") or {}).get("schema")
                parameters = [p for p in [*shared, *(op.get("parameters") or [])] if isinstance(p, dict)]
                summary = op.get("summary") or ""
                description = (op.get("description") or "").strip()
                operations.append(
                    Operation(
                        method=method.upper(),
                        path=path,
                        module=module.strip() or "Other",
                        feature=feature.strip() or "General",
                        summary=summary,
                        description=description,
                        parameters=parameters,
                        body=body,
                        response_schema=response_schema,
                        regex=_template_regex(path, "[^/]+"),
                        greedy=_template_regex(path, ".+"),
                        literal_segments=sum(1 for seg in path.split("/") if seg and not seg.startswith("{")),
                        haystack=" ".join(
                            [path, tag, summary, description, " ".join(p.get("name", "") for p in parameters)]
                        ).lower(),
                    )
                )
        if not operations:
            raise ValueError("the ERP's openapi.json lists no endpoints")
        self.operations = operations
        self.components = components
        self._by_key = {(op.method, op.path): op for op in operations}
        self._loaded_at = time.time()
        logger.info("Loaded %d ERP endpoints in %d modules", len(operations), len({op.module for op in operations}))

    def resolve(self, method: str, path: str, template: str | None = None) -> Operation | None:
        """The endpoint a concrete path belongs to: exact, else the most specific template."""
        exact = self._by_key.get((method, path))
        if exact is not None:
            return exact
        matches = [op for op in self.operations if op.method == method and op.regex.fullmatch(path)]
        if matches:
            return max(matches, key=lambda op: op.literal_segments)
        hinted = self._by_key.get((method, template)) if template else None
        if hinted is not None and hinted.greedy.fullmatch(path):
            return hinted  # a parameter value that itself contains "/"
        return None

    def methods_for(self, path: str) -> list[str]:
        return sorted({op.method for op in self.operations if op.path == path or op.regex.fullmatch(path)})

    def search(self, query: str, module: str | None, kind: str) -> list[Operation]:
        words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]
        wanted = (module or "").strip().lower()
        scored: list[tuple[int, int, Operation]] = []
        for index, op in enumerate(self.operations):
            if wanted and wanted not in op.module.lower():
                continue
            if kind == "read" and op.method != "GET":
                continue
            if kind == "write" and op.method == "GET":
                continue
            score = 0
            if words:
                head = f"{op.path} {op.summary} {op.feature}".lower()
                for word in words:
                    if word in head:
                        score += 3
                    elif word in op.haystack:
                        score += 1
                    else:
                        score = 0
                        break
                if score == 0:
                    continue
            scored.append((-score, index, op))
        scored.sort(key=lambda item: (item[0], item[1]))
        return [op for _, _, op in scored]


# ───────────────────────────── shaping results for Claude ─────────────────────────────


def _main_rows(data: Any) -> tuple[str | None, list[Any] | None]:
    """The list that carries a reply's rows: the payload itself, or its longest list field."""
    if isinstance(data, list):
        return None, data
    if isinstance(data, dict):
        lists = [(len(v), k) for k, v in data.items() if isinstance(v, list)]
        if lists:
            key = max(lists)[1]
            return key, data[key]
    return None, None


def shape_result(
    data: Any, *, select: list[str] | None, row_limit: int | None, row_offset: int, budget: int
) -> tuple[Any, dict[str, Any] | None]:
    """Cut an ERP reply down to what fits: slice its rows, keep chosen fields, stop at the budget."""
    key, rows = _main_rows(data)
    if rows is None:
        if select and isinstance(data, dict):
            data = {k: data[k] for k in select if k in data}
        return data, None

    total = len(rows)
    start = min(max(row_offset, 0), total)
    window = rows[start:] if row_limit is None else rows[start : start + row_limit]
    if select:
        window = [{k: r[k] for k in select if k in r} if isinstance(r, dict) else r for r in window]

    rest = {k: v for k, v in data.items() if k != key} if isinstance(data, dict) and key is not None else None
    room = budget - (len(dumps(rest)) if rest else 0)
    kept: list[Any] = []
    for row in window:
        room -= len(dumps(row)) + 1
        if room < 0 and kept:
            break
        kept.append(row)

    page: dict[str, Any] = {"rows_in_erp_reply": total, "row_offset": start, "rows_returned": len(kept)}
    if start + len(kept) < total:
        page["next_row_offset"] = start + len(kept)
        page["note"] = (
            "More rows exist. Call again with row_offset=next_row_offset, or narrow the request "
            "with the endpoint's filters in `query`, or keep fewer fields with `select`."
        )
    shaped = kept if rest is None else {**rest, key: kept}
    return shaped, page


def render_reply(op: Operation, resp: httpx.Response, cfg: Config, **shaping: Any) -> str:
    """Turn an ERP reply into the tool's text. Errors raise ToolError so Claude sees them as errors."""
    label = f"{op.method} {op.path}"
    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()

    if resp.status_code >= 400:
        hints = {
            401: "The ERP session has ended. Ask the user to reconnect the Candor ERP connector in Claude.",
            403: "This user's ERP role does not allow this. Tell the user; do not try other endpoints to get around it.",
            404: "Not found. Check the ids and the path with erp_search_endpoints.",
            409: "The ERP refused this because of the record's current state. Read the message.",
            422: "The ERP rejected the parameters. Check them with erp_describe_endpoint.",
            429: "Too many requests. Wait a little before trying again.",
        }
        try:
            detail: Any = resp.json()
        except ValueError:
            detail = resp.text.strip()[:2000]
        hint = hints.get(resp.status_code, "The ERP reported a server error." if resp.status_code >= 500 else "")
        raise ToolError(dumps({"ok": False, "status": resp.status_code, "endpoint": label, "error": detail, "hint": hint})[: cfg.max_result_chars])

    out: dict[str, Any] = {"ok": True, "status": resp.status_code, "endpoint": label}
    if resp.status_code == 204 or not resp.content:
        return dumps(out)

    if ctype == "application/json" or ctype.endswith("+json"):
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        shaped, page = shape_result(data, budget=cfg.max_result_chars - 600, **shaping)
        out["data"] = shaped
        if page:
            out["page"] = page
        text = dumps(out)
        if len(text) > cfg.max_result_chars:  # one enormous row or a deeply nested object
            cut = dumps(shaped)[: cfg.max_result_chars - 600]
            out.pop("data")
            out["data_cut_short"] = cut
            out["note"] = "The reply was too large and was cut mid-way. Narrow it with `query` filters or `select`."
            text = dumps(out)
        return text

    if ctype.startswith("text/") and ctype != "text/html":
        body = resp.text
        out["content_type"] = ctype
        out["text"] = body[: cfg.max_result_chars - 600]
        if len(body) > len(out["text"]):
            out["note"] = f"Cut short: {len(body)} characters in all."
        return dumps(out)

    out["content_type"] = ctype or "unknown"
    out["bytes"] = len(resp.content)
    out["note"] = (
        "This endpoint returns a file (for example an Excel export, a PDF or labels). The connector does not "
        "pass files on; read the same data from the module's list endpoint, or download it in the ERP app."
    )
    return dumps(out)


# ───────────────────────────── OAuth: sign in with the ERP login ─────────────────────────────


@dataclass
class PendingLogin:
    client_id: str
    client_name: str
    params: AuthorizationParams
    expires_at: float
    attempts: int = 0


class ErpOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """Claude's OAuth sign-in, backed by the ERP's own login.

    The MCP SDK serves /authorize, /token, /register and /revoke and checks client
    identity, PKCE, redirect URIs and expiry; this class stores things and decides
    who the user is by asking the ERP.
    """

    def __init__(self, cfg: Config, store: Store, erp: ErpClient):
        self.cfg = cfg
        self.store = store
        self.erp = erp
        self.pending: dict[str, PendingLogin] = {}
        self.codes: dict[str, AuthorizationCode] = {}

    def _sweep(self) -> None:
        now = time.time()
        for txn in [t for t, p in self.pending.items() if p.expires_at <= now]:
            del self.pending[txn]
        for code in [c for c, a in self.codes.items() if a.expires_at <= now]:
            del self.codes[code]
        while len(self.pending) >= MAX_PENDING_LOGINS:
            del self.pending[next(iter(self.pending))]

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.store.get_client(client_id)
        return OAuthClientInformationFull.model_validate_json(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(uri) for uri in (client_info.redirect_uris or [])]
        if not uris or not client_info.client_id:
            raise RegistrationError("invalid_redirect_uri", "redirect_uris is required")
        for uri in uris:
            if not redirect_allowed(uri, self.cfg.allowed_redirects):
                raise RegistrationError("invalid_redirect_uri", f"redirect URI is not allowed here: {uri}")
        client_info.scope = SCOPE
        self.store.save_client(client_info.client_id, client_info.model_dump_json(exclude_none=True))

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._sweep()
        txn = secrets.token_urlsafe(32)
        self.pending[txn] = PendingLogin(
            client_id=client.client_id or "",
            client_name=client.client_name or "An application",
            params=params,
            expires_at=time.time() + LOGIN_TTL,
        )
        return f"{self.cfg.public_url}/login?txn={txn}"

    def finish_login(self, txn: str, login: dict[str, Any]) -> str:
        """The ERP accepted the password: keep its session and send the user back to Claude."""
        pending = self.pending.pop(txn)
        self.store.purge_expired()
        session_id = secrets.token_urlsafe(24)
        self.store.create_session(session_id, login)
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=[SCOPE],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=self.cfg.resource_url,
            subject=session_id,
        )
        return construct_redirect_uri(str(pending.params.redirect_uri), code=code, state=pending.params.state)

    def cancel_login(self, txn: str) -> str:
        pending = self.pending.pop(txn)
        return construct_redirect_uri(
            str(pending.params.redirect_uri), error="access_denied", state=pending.params.state
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        return self.codes.get(authorization_code)

    def _issue(self, client_id: str, session_id: str) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.store.add_token(access, "access", session_id, client_id, now + ACCESS_TOKEN_TTL)
        self.store.add_token(refresh, "refresh", session_id, client_id, now + REFRESH_TOKEN_TTL)
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            refresh_token=refresh,
            scope=SCOPE,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        code = self.codes.pop(authorization_code.code, None)  # one use only
        if code is None or not code.subject:
            raise TokenError("invalid_grant", "authorization code does not exist")
        return self._issue(code.client_id, code.subject)

    def _session_alive(self, session_id: str) -> bool:
        row = self.store.get_session(session_id)
        return row is not None and row["refresh_expires_at"] > time.time()

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self.store.get_token(refresh_token, "refresh")
        if row is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            expires_at=row["expires_at"],
            resource=self.cfg.resource_url,
            subject=row["session_id"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        session_id = refresh_token.subject or ""
        if not self._session_alive(session_id):
            self.store.delete_session(session_id)
            raise TokenError("invalid_grant", "the ERP session has ended; sign in again")
        self.store.shorten_token(refresh_token.token, int(time.time()) + REFRESH_GRACE)
        return self._issue(refresh_token.client_id, session_id)

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.get_token(token, "access")
        if row is None or not self._session_alive(row["session_id"]):
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            expires_at=row["expires_at"],
            resource=self.cfg.resource_url,
            subject=row["session_id"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if token.subject:
            await self.erp.logout(token.subject)
            self.store.delete_session(token.subject)


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Sign in to Candor ERP</title>
<style>
  body {{ margin: 0; font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         background: #f4f5f7; color: #1c2330; }}
  main {{ max-width: 380px; margin: 8vh auto; padding: 28px; background: #fff;
         border: 1px solid #dfe3ea; border-radius: 12px; }}
  h1 {{ font-size: 20px; margin: 0 0 6px; }}
  p {{ margin: 0 0 14px; color: #4a5568; font-size: 14px; }}
  label {{ display: block; font-size: 14px; font-weight: 600; margin: 14px 0 4px; }}
  input {{ width: 100%; box-sizing: border-box; padding: 10px 12px; font: inherit;
          border: 1px solid #c3cad6; border-radius: 8px; }}
  input:focus {{ outline: 2px solid #2f6fed; outline-offset: 1px; }}
  .row {{ display: flex; gap: 10px; margin-top: 20px; }}
  button {{ flex: 1; padding: 11px; font: inherit; font-weight: 600; border-radius: 8px; cursor: pointer; }}
  .go {{ background: #1f4fbf; color: #fff; border: 1px solid #1f4fbf; }}
  .no {{ background: #fff; color: #1c2330; border: 1px solid #c3cad6; }}
  .err {{ background: #fdecec; border: 1px solid #f0b4b4; color: #8a1f1f; padding: 10px 12px;
         border-radius: 8px; font-size: 14px; margin-bottom: 4px; }}
  .fine {{ font-size: 12px; color: #6b7686; margin-top: 18px; }}
</style></head><body><main>
<h1>Sign in to Candor ERP</h1>
<p><strong>{client}</strong> is asking to use the ERP as you. It will be able to {access} whatever your
ERP role allows. You go back to <strong>{returns_to}</strong> after signing in.</p>
{error}
<form method="post" action="/login" autocomplete="on">
  <input type="hidden" name="txn" value="{txn}">
  <label for="phone">Phone number</label>
  <input id="phone" name="phone" type="tel" inputmode="tel" autocomplete="username" required autofocus value="{phone}">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <div class="row">
    <button class="no" type="submit" name="action" value="cancel" formnovalidate>Cancel</button>
    <button class="go" type="submit" name="action" value="signin">Sign in and allow</button>
  </div>
</form>
<p class="fine">Your password is checked by the ERP and is not kept by this connector.
Use the same phone number and password as in the ERP app.</p>
</main></body></html>"""

MESSAGE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Candor ERP</title></head>
<body style="font: 16px/1.5 system-ui, sans-serif; max-width: 420px; margin: 12vh auto; padding: 0 20px; color: #1c2330">
<h1 style="font-size: 20px">{title}</h1><p>{body}</p></body></html>"""

PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
}


def _message(title: str, body: str, status: int) -> HTMLResponse:
    page = MESSAGE_PAGE.format(title=html.escape(title), body=html.escape(body))
    return HTMLResponse(page, status_code=status, headers=PAGE_HEADERS)


class FailureThrottle:
    """Slows password guessing from one address: too many failed sign-ins and it must wait.

    Only failures count, so a whole office signing in from one address is not held up.
    The ERP adds its own per-user lockout on top.
    """

    def __init__(self) -> None:
        self.failures: dict[str, deque[float]] = {}

    def _recent(self, key: str) -> deque[float]:
        cutoff = time.time() - LOGIN_IP_WINDOW
        if len(self.failures) > 5000:
            for stale in [k for k, seen in self.failures.items() if not seen or seen[-1] <= cutoff]:
                del self.failures[stale]
        seen = self.failures.setdefault(key, deque())
        while seen and seen[0] <= cutoff:
            seen.popleft()
        return seen

    def blocked(self, key: str) -> bool:
        return len(self._recent(key)) >= LOGIN_FAILURES_PER_IP

    def record_failure(self, key: str) -> None:
        self._recent(key).append(time.time())


def _caller_ip(request: Request) -> str:
    """The browser's address. Behind nginx on the same machine it comes in X-Real-IP."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        forwarded = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[-1]
        return forwarded.strip() or peer
    return peer


# ───────────────────────────── the server ─────────────────────────────

INSTRUCTIONS = """\
Candor Foods ERP: sales orders, purchase and POs, material receipt, production plans and job cards, \
stock take, transfers, QC, NCR, vendors, BOM, samples, cold storage, outward and more.
You act as the signed-in ERP user. Their ERP role and warehouse scope decide what each call may see or change.

How to work:
1. erp_list_modules shows the modules and their features.
2. erp_search_endpoints finds the endpoint for a task by keyword.
3. erp_describe_endpoint gives an endpoint's parameters and reply shape. Read it before the first call.
4. erp_get reads data.{write_step}

Keep replies small: put the endpoint's own filters and paging (search, status, date ranges, page, page_size) \
in `query`, keep only the fields you need with `select`, and follow next_row_offset when rows are cut short.
A 403 means this user's ERP role does not allow the action: say so, and do not look for a way around it.
"""
WRITE_STEP = (
    "\n5. erp_write changes data (create, update, approve, delete). It acts on the live ERP at once and "
    "cannot be undone from here: state exactly what you will change and get the user's go-ahead first."
)


def build_server(cfg: Config) -> MCPServer:
    store = Store(cfg.state_db)
    erp = ErpClient(cfg, store)
    catalog = Catalog(cfg)
    provider = ErpOAuthProvider(cfg, store, erp)
    throttle = FailureThrottle()

    mcp = MCPServer(
        SERVER_NAME,
        title="Candor ERP",
        instructions=INSTRUCTIONS.format(write_step=WRITE_STEP if cfg.allow_writes else ""),
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=cfg.public_url,  # type: ignore[arg-type]
            resource_server_url=cfg.resource_url,  # type: ignore[arg-type]
            client_registration_options=ClientRegistrationOptions(enabled=True, default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
            validate_token_resource=True,
        ),
    )

    # ── pages ──

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok", "writes": cfg.allow_writes})

    def login_form(txn: str, pending: PendingLogin, *, error: str = "", phone: str = "", status: int = 200) -> HTMLResponse:
        page = LOGIN_PAGE.format(
            client=html.escape(pending.client_name[:60]),
            access="read and change" if cfg.allow_writes else "read (not change)",
            returns_to=html.escape(urlsplit(str(pending.params.redirect_uri)).hostname or "the application"),
            error=f'<div class="err" role="alert">{html.escape(error)}</div>' if error else "",
            txn=html.escape(txn),
            phone=html.escape(phone),
        )
        return HTMLResponse(page, status_code=status, headers=PAGE_HEADERS)

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request) -> Response:
        expired = (
            "This sign-in page has expired",
            "Go back to Claude and connect the Candor ERP connector again.",
        )
        if request.method == "GET":
            txn = request.query_params.get("txn", "")
            pending = provider.pending.get(txn)
            if pending is None or pending.expires_at <= time.time():
                return _message(*expired, status=400)
            return login_form(txn, pending)

        form = await request.form()
        txn = str(form.get("txn") or "")
        pending = provider.pending.get(txn)
        if pending is None or pending.expires_at <= time.time():
            return _message(*expired, status=400)
        if form.get("action") == "cancel":
            return RedirectResponse(provider.cancel_login(txn), status_code=302, headers={"Cache-Control": "no-store"})

        phone = str(form.get("phone") or "").strip()
        password = str(form.get("password") or "")
        if not phone or not password:
            return login_form(txn, pending, error="Enter your phone number and password.", phone=phone, status=400)

        # Slow down guessing: per page, and per browser address across pages.
        ip = _caller_ip(request)
        if throttle.blocked(ip):
            return login_form(txn, pending, error="Too many failed attempts. Wait a few minutes and try again.", phone=phone, status=429)
        pending.attempts += 1
        if pending.attempts > LOGIN_ATTEMPTS_PER_PAGE:
            provider.pending.pop(txn, None)
            return _message("Too many attempts", "Go back to Claude and connect the Candor ERP connector again.", 429)

        try:
            resp = await erp.login(phone, password)
        except httpx.HTTPError as exc:
            logger.warning("ERP login call failed: %s", exc)
            return login_form(txn, pending, error="The ERP could not be reached. Try again in a minute.", phone=phone, status=502)
        if resp.status_code != 200:
            if resp.status_code < 500:
                throttle.record_failure(ip)
            reason = error_message(resp) if resp.status_code < 500 else "The ERP reported an error. Try again in a minute."
            logger.info("Sign-in refused for %s: HTTP %s", phone[-4:].rjust(len(phone), "*"), resp.status_code)
            return login_form(txn, pending, error=reason, phone=phone, status=401 if resp.status_code < 500 else 502)

        result = resp.json()
        if result.get("must_change_password"):
            return login_form(
                txn, pending, phone=phone, status=403,
                error="Your ERP password must be changed first. Sign in to the ERP app, set a new password, then come back.",
            )
        user = result.get("user") or {}
        logger.info("Signed in: %s (user %s) via %s", user.get("full_name") or "?", user.get("user_id"), pending.client_name[:40])
        return RedirectResponse(provider.finish_login(txn, result), status_code=302, headers={"Cache-Control": "no-store"})

    # ── helpers for tools ──

    def session_id() -> str:
        token = get_access_token()
        if token is None or not token.subject:
            raise ToolError("Not signed in. Reconnect the Candor ERP connector in Claude.")
        return token.subject

    def availability(op: Operation) -> tuple[str | None, str | None]:
        """Which tool calls this endpoint, or why none does."""
        reason = blocked_reason(op.method, op.path)
        if reason:
            return None, reason
        if op.is_upload:
            return None, "file upload: do this in the ERP app"
        if op.method == "GET":
            return "erp_get", None
        if not cfg.allow_writes:
            return None, "this connector is read-only"
        return "erp_write", None

    def brief(op: Operation) -> dict[str, Any]:
        tool, reason = availability(op)
        return {
            "method": op.method,
            "path": op.path,
            "module": op.module,
            "feature": op.feature,
            "summary": op.summary,
            "use": tool or f"unavailable ({reason})",
        }

    def build_path(path: str, path_params: dict[str, Any] | None) -> tuple[str, str, str | None, list[tuple[str, str]]]:
        """(plain path, percent-encoded path, template if one was given, query pairs found in `path`)."""
        path = path.strip()
        if "://" in path:
            raise ToolError("Give only the path, starting with /api/v1/..., not a full URL.")
        path, _, inline_query = path.partition("?")
        if not path.startswith("/"):
            path = "/" + path
        if any(ch in path for ch in "\\#%"):
            raise ToolError("Put values that need special characters in `path_params`; do not percent-encode the path.")
        template = path if "{" in path else None
        plain = encoded = path
        for name, value in (path_params or {}).items():
            marker = "{" + name + "}"
            if marker not in path:
                raise ToolError(f"`path_params` has '{name}' but the path has no {marker}.")
            plain = plain.replace(marker, str(value))
            encoded = encoded.replace(marker, quote(str(value), safe="/"))
        missing = re.findall(r"\{([^}]+)\}", plain)
        if missing:
            raise ToolError(f"Give a value for path parameter(s) {', '.join(missing)} in `path_params`.")
        if template is None:
            encoded = quote(plain, safe="/")
        segments = plain.split("/")[1:]
        if any(seg in ("", ".", "..") for seg in segments[:-1]) or (segments and segments[-1] in (".", "..")):
            raise ToolError("The path has an empty or dotted segment. Check the id values.")
        return plain, encoded, template, parse_qsl(inline_query, keep_blank_values=True)

    def query_pairs(query: dict[str, Any] | None, inline: list[tuple[str, str]]) -> list[tuple[str, str]]:
        given = query or {}
        pairs = [(k, v) for k, v in inline if k not in given]
        for name, value in given.items():
            for item in value if isinstance(value, (list, tuple)) else [value]:
                if item is None:
                    continue
                pairs.append((name, ("true" if item else "false") if isinstance(item, bool) else str(item)))
        return pairs

    async def call_erp(
        method: str,
        path: str,
        path_params: dict[str, Any] | None,
        query: dict[str, Any] | None,
        body: Any = None,
        **shaping: Any,
    ) -> str:
        sid = session_id()
        try:
            await catalog.ensure(erp)
        except ErpUnavailable as exc:
            raise ToolError(f"ERP unavailable: {exc}") from exc
        plain, encoded, template, inline = build_path(path, path_params)

        reason = blocked_reason(method, plain)
        if reason:
            raise ToolError(f"{method} {plain} is not available through the connector: {reason}.")
        op = catalog.resolve(method, plain, template)
        if op is None:
            others = catalog.methods_for(plain)
            if others:
                raise ToolError(f"{plain} exists but not with {method}; it takes {', '.join(others)}. Check erp_describe_endpoint.")
            raise ToolError(f"No ERP endpoint matches {method} {plain}. Find the right one with erp_search_endpoints.")
        tool, why = availability(op)
        if tool is None:
            raise ToolError(f"{op.method} {op.path} is not available through the connector: {why}.")

        started = time.monotonic()
        try:
            resp = await erp.request(sid, method, encoded, params=query_pairs(query, inline), body=body)
        except SessionEnded as exc:
            raise ToolError(
                f"The ERP session has ended ({exc}). Ask the user to reconnect the Candor ERP connector in Claude and sign in again."
            ) from exc
        except ErpUnavailable as exc:
            raise ToolError(f"ERP unavailable: {exc}. Try again shortly.") from exc
        row = store.get_session(sid)
        logger.info(
            "%s %s -> %s in %.0f ms (user %s)",
            method, plain, resp.status_code, (time.monotonic() - started) * 1000, row["user_id"] if row else "?",
        )
        return render_reply(op, resp, cfg, **shaping)

    PathArg = Annotated[
        str,
        Field(
            description=(
                "Endpoint path from erp_search_endpoints, e.g. '/api/v1/so/pending-orders'. Either fill the ids in "
                "yourself ('/api/v1/so/123') or keep the template ('/api/v1/so/{so_id}') and give `path_params`."
            ),
            min_length=2,
            max_length=600,
        ),
    ]
    PathParamsArg = Annotated[
        dict[str, Any] | None,
        Field(description="Values for {placeholders} in `path`, e.g. {\"so_id\": 123}. Use this for values with spaces or slashes."),
    ]
    QueryArg = Annotated[
        dict[str, Any] | None,
        Field(description="Query parameters the endpoint accepts (see erp_describe_endpoint), e.g. {\"status\": \"open\", \"page\": 1, \"page_size\": 50}."),
    ]

    # ── tools ──

    @mcp.tool(name="erp_whoami", title="Who am I in the ERP", annotations=READ_ONLY)
    async def erp_whoami() -> str:
        """Show the signed-in ERP user: name, roles, companies, warehouses and floors they are limited to, and what their role permits.

        Use it first when the user asks what they can do, or after a 403, to explain what the role allows.
        Returns JSON: {name, phone, is_admin, roles[], entities[], warehouses[], floors[], permissions{module: [action, ...]}, connector_mode}.
        Empty entities/warehouses/floors mean no restriction at the user level.
        """
        sid = session_id()
        try:
            resp = await erp.request(sid, "GET", "/api/v1/auth/me")
        except SessionEnded as exc:
            raise ToolError(f"The ERP session has ended ({exc}). Ask the user to reconnect the Candor ERP connector in Claude.") from exc
        except ErpUnavailable as exc:
            raise ToolError(f"ERP unavailable: {exc}. Try again shortly.") from exc
        if resp.status_code != 200:
            raise ToolError(f"The ERP refused (HTTP {resp.status_code}): {error_message(resp)}")
        me = resp.json()
        permissions: dict[str, list[str]] = {}
        for perm in me.get("permissions") or []:
            area = perm.get("module") or "?"
            if perm.get("sub_module"):
                area += " / " + perm["sub_module"]
            permissions.setdefault(area, []).append(perm.get("action") or "?")
        return dumps(
            {
                "name": me.get("full_name"),
                "phone": me.get("phone"),
                "is_admin": me.get("is_admin"),
                "roles": [r.get("label") or r.get("code") for r in me.get("roles") or []],
                "entities": me.get("entities") or [],
                "warehouses": me.get("warehouses") or [],
                "floors": me.get("floors") or [],
                "permissions": {area: sorted(set(actions)) for area, actions in sorted(permissions.items())},
                "connector_mode": "read and write" if cfg.allow_writes else "read-only",
            }
        )[: cfg.max_result_chars]

    @mcp.tool(name="erp_list_modules", title="List ERP modules", annotations=READ_ONLY)
    async def erp_list_modules() -> str:
        """List every ERP module with its features and how many endpoints it has.

        Start here to see what the ERP covers, then use erp_search_endpoints with `module` to look inside one.
        Returns JSON: {modules: [{module, endpoints, readable, features[]}], connector_mode}.
        `readable` counts the endpoints erp_get can call.
        """
        session_id()
        try:
            await catalog.ensure(erp)
        except ErpUnavailable as exc:
            raise ToolError(f"ERP unavailable: {exc}") from exc
        modules: dict[str, dict[str, Any]] = {}
        for op in catalog.operations:
            entry = modules.setdefault(op.module, {"module": op.module, "endpoints": 0, "readable": 0, "features": set()})
            entry["endpoints"] += 1
            entry["readable"] += availability(op)[0] == "erp_get"
            entry["features"].add(op.feature)
        listing = [{**m, "features": sorted(m["features"])} for m in sorted(modules.values(), key=lambda m: m["module"])]
        return dumps({"modules": listing, "connector_mode": "read and write" if cfg.allow_writes else "read-only"})

    @mcp.tool(name="erp_search_endpoints", title="Find ERP endpoints", annotations=READ_ONLY)
    async def erp_search_endpoints(
        query: Annotated[
            str,
            Field(description="Keywords, all must match: e.g. 'pending orders', 'job card', 'stock take entries', 'po boxes'. Empty lists everything in `module`.", max_length=200),
        ] = "",
        module: Annotated[
            str | None,
            Field(description="Limit to one module by name or part of it, e.g. 'Production', 'Stock Take', 'Sales'. Names come from erp_list_modules."),
        ] = None,
        kind: Annotated[
            Literal["any", "read", "write"],
            Field(description="'read' = GET endpoints only, 'write' = endpoints that change data, 'any' = both."),
        ] = "any",
        limit: Annotated[int, Field(description="How many to return.", ge=1, le=100)] = 25,
        offset: Annotated[int, Field(description="Skip this many matches (for the next page).", ge=0)] = 0,
    ) -> str:
        """Find ERP endpoints by keyword. Matches the path, summary, feature, description and parameter names.

        Best matches come first. Follow up with erp_describe_endpoint before calling one.
        Returns JSON: {total, offset, returned, next_offset?, endpoints: [{method, path, module, feature, summary, use}]}.
        `use` names the tool that calls it (erp_get or erp_write), or says why it is unavailable.
        If nothing matches, try fewer or different words, or drop `module`.
        """
        session_id()
        try:
            await catalog.ensure(erp)
        except ErpUnavailable as exc:
            raise ToolError(f"ERP unavailable: {exc}") from exc
        found = catalog.search(query, module, kind)
        page = found[offset : offset + limit]
        out: dict[str, Any] = {"total": len(found), "offset": offset, "returned": len(page)}
        if offset + len(page) < len(found):
            out["next_offset"] = offset + len(page)
        out["endpoints"] = [brief(op) for op in page]
        if not found:
            out["hint"] = "No match. Try fewer or different words, or drop `module`. erp_list_modules shows module and feature names."
        return dumps(out)

    @mcp.tool(name="erp_describe_endpoint", title="Describe an ERP endpoint", annotations=READ_ONLY)
    async def erp_describe_endpoint(
        path: Annotated[str, Field(description="Endpoint path as listed by erp_search_endpoints, e.g. '/api/v1/so/{so_id}'.", min_length=2, max_length=600)],
        method: Annotated[Literal["GET", "POST", "PUT", "PATCH", "DELETE"], Field(description="HTTP method of the endpoint.")] = "GET",
    ) -> str:
        """Show how to call one ERP endpoint: its path and query parameters, the request body it expects, and the shape of its reply.

        Read this before the first call to an endpoint, and again after a 422 error.
        Returns JSON: {method, path, module, feature, summary, description, use, path_params[], query_params[], body?, reply?}.
        Each parameter has name, required, type and, where the ERP gives them, default, enum and description.
        """
        session_id()
        try:
            await catalog.ensure(erp)
        except ErpUnavailable as exc:
            raise ToolError(f"ERP unavailable: {exc}") from exc
        clean = "/" + path.strip().partition("?")[0].lstrip("/")
        op = catalog.resolve(method, clean, clean if "{" in clean else None)
        if op is None:
            others = catalog.methods_for(clean)
            if others:
                raise ToolError(f"{clean} takes {', '.join(others)}, not {method}.")
            raise ToolError(f"No ERP endpoint matches {method} {clean}. Find it with erp_search_endpoints.")

        def param_view(param: dict[str, Any]) -> dict[str, Any]:
            schema = resolve_schema(param.get("schema") or {}, catalog.components)
            view: dict[str, Any] = {"name": param.get("name"), "required": bool(param.get("required"))}
            for key in ("type", "format", "enum", "default", "minimum", "maximum", "items", "anyOf", "nullable"):
                if key in schema:
                    view[key] = schema[key]
            text = param.get("description") or schema.get("description")
            if text:
                view["description"] = text
            return view

        out = brief(op)
        if op.description:
            out["description"] = op.description[:3000]
        out["path_params"] = [param_view(p) for p in op.parameters if p.get("in") == "path"]
        out["query_params"] = [param_view(p) for p in op.parameters if p.get("in") == "query"]
        if op.body:
            out["body"] = {
                "content_type": op.body["content_type"],
                "required": op.body["required"],
                "schema": resolve_schema(op.body["schema"], catalog.components),
            }
        text = dumps(out)
        if op.response_schema:
            reply = dumps(resolve_schema(op.response_schema, catalog.components))
            if reply not in ("{}", "true") and len(text) + len(reply) < cfg.max_result_chars:
                out["reply"] = json.loads(reply)
                text = dumps(out)
        if len(text) > cfg.max_result_chars:
            text = text[: cfg.max_result_chars - 60] + '..."(cut short: the schema is very large)"'
        return text

    @mcp.tool(name="erp_get", title="Read from the ERP", annotations=READ_ONLY)
    async def erp_get(
        path: PathArg,
        path_params: PathParamsArg = None,
        query: QueryArg = None,
        select: Annotated[
            list[str] | None,
            Field(description="Keep only these fields of each row, e.g. [\"so_number\", \"customer_name\", \"status\"]. Cuts the reply size a lot."),
        ] = None,
        row_limit: Annotated[
            int | None,
            Field(description="Return at most this many rows of the ERP's reply. Applied by the connector after the ERP answers; the ERP's own paging goes in `query`.", ge=1, le=5000),
        ] = None,
        row_offset: Annotated[int, Field(description="Skip this many rows of the ERP's reply. Use next_row_offset from a reply that was cut short.", ge=0)] = 0,
    ) -> str:
        """Read data from the ERP by calling one of its GET endpoints as the signed-in user. Changes nothing.

        Find the endpoint with erp_search_endpoints and check its parameters with erp_describe_endpoint first.
        Returns JSON: {ok, status, endpoint, data, page?}. `data` is the ERP's reply. When the reply holds a list of
        rows, `page` reports {rows_in_erp_reply, row_offset, rows_returned, next_row_offset?}: next_row_offset
        appears when rows were held back to fit the size limit, so call again with it to continue.
        File endpoints (Excel, PDF, labels) return only a note: read the module's list endpoint instead.
        Errors come back as {ok: false, status, error, hint}: 403 = the user's role does not allow it, 404 = wrong
        id or path, 422 = wrong parameters.
        """
        return await call_erp("GET", path, path_params, query, select=select, row_limit=row_limit, row_offset=row_offset)

    if cfg.allow_writes:

        @mcp.tool(name="erp_write", title="Change data in the ERP", annotations=WRITES)
        async def erp_write(
            method: Annotated[Literal["POST", "PUT", "PATCH", "DELETE"], Field(description="HTTP method of the endpoint, as listed by erp_search_endpoints.")],
            path: PathArg,
            path_params: PathParamsArg = None,
            query: QueryArg = None,
            body: Annotated[
                dict[str, Any] | list[Any] | None,
                Field(description="JSON request body matching the schema from erp_describe_endpoint. Leave out when the endpoint takes none."),
            ] = None,
        ) -> str:
            """Create, update, approve, cancel or delete something in the live ERP as the signed-in user.

            This acts on real data immediately and cannot be undone from here. Before calling: read the endpoint with
            erp_describe_endpoint, tell the user exactly what will change, and get their go-ahead. Never retry a
            failed POST blindly: read the record back with erp_get first, because the first call may have gone through.
            File uploads are not possible here; those are done in the ERP app.
            Returns JSON: {ok, status, endpoint, data}. Errors: {ok: false, status, error, hint}; 403 = the user's
            role does not allow it, 409 = the record's state forbids it, 422 = the body or parameters are wrong.
            """
            return await call_erp(method, path, path_params, query, body, select=None, row_limit=None, row_offset=0)

    return mcp


# ───────────────────────────── start ─────────────────────────────


async def check(cfg: Config) -> int:
    """Confirm the settings and that the ERP answers. Run on the server before the first start."""
    print(f"ERP backend     : {cfg.erp_api_url}")
    print(f"Public address  : {cfg.public_url}  (add {cfg.resource_url} in Claude)")
    print(f"Listening on    : {cfg.host}:{cfg.port}")
    print(f"Mode            : {'read and write' if cfg.allow_writes else 'read-only'}")
    print(f"Sign-in state   : {cfg.state_db}")
    store = Store(cfg.state_db)
    erp = ErpClient(cfg, store)
    catalog = Catalog(cfg)
    try:
        await catalog.ensure(erp)
    except ErpUnavailable as exc:
        print(f"FAILED          : {exc}")
        return 1
    finally:
        await erp.http.aclose()
    modules = sorted({op.module for op in catalog.operations})
    print(f"ERP endpoints   : {len(catalog.operations)} in {len(modules)} modules")
    print(f"Modules         : {', '.join(modules)}")
    return 0


def transport_security(cfg: Config) -> TransportSecuritySettings:
    """Accept requests addressed to the public host name (via nginx) or to loopback.

    Origin checks are left off: every MCP request must carry a bearer token, which a
    web page cannot attach on a visitor's behalf, so there is nothing for them to protect.
    """
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[cfg.public_host, f"{cfg.public_host}:*", "127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"],
        validate_origin=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Candor ERP connector for Claude (remote MCP server).")
    parser.add_argument("--check", action="store_true", help="check the settings and the ERP link, then exit")
    args = parser.parse_args()

    load_env_file(Path(__file__).with_name(".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs every ERP URL, query string included
    cfg = Config.from_env()
    if args.check:
        return asyncio.run(check(cfg))

    server = build_server(cfg)
    logger.info(
        "Candor ERP connector: %s -> %s (%s)",
        cfg.resource_url, cfg.erp_api_url, "read and write" if cfg.allow_writes else "read-only",
    )
    server.run(
        transport="streamable-http",
        host=cfg.host,
        port=cfg.port,
        streamable_http_path=MCP_PATH,
        stateless_http=True,  # no per-connection state: a restart does not break Claude's connection
        json_response=True,
        transport_security=transport_security(cfg),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
