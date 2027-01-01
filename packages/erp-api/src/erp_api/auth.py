"""Authentication endpoints for server-hosted API deployments."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr, StrictBool

from qms_common.database import DatabaseError

from . import accounts, compatibility, server_updates
from .access import CHANGES_PERMISSION, Role

logger = logging.getLogger(__name__)


class PasswordRequest(BaseModel):
    password: SecretStr = Field(min_length=1, max_length=1024)


class LoginRequest(PasswordRequest):
    username: str = Field(min_length=1, max_length=128)


class SignInRequest(LoginRequest):
    device: str | None = Field(default=None, max_length=64)  # The desktop's computer name, for Connected Devices


class CreateAccountRequest(LoginRequest):
    employee_id: str | None = Field(default=None, min_length=1, max_length=128)
    is_admin: StrictBool = False


class AccountStatusRequest(BaseModel):
    active: StrictBool


class ConfirmRequest(BaseModel):
    """Owner-level changes: the acting administrator's own password."""

    confirm_password: SecretStr = Field(min_length=1, max_length=1024)


class ResetPasswordRequest(PasswordRequest):
    confirm_password: SecretStr | None = Field(default=None, min_length=1, max_length=1024)


class RolesRequest(ConfirmRequest):
    roles: list[str] = Field(max_length=100)
    password: SecretStr | None = Field(default=None, min_length=1, max_length=1024)


class RoleDefinition(BaseModel):
    role_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=100)
    permissions: list[str] = Field(max_length=200)


class SaveRolesRequest(ConfirmRequest):
    roles: list[RoleDefinition] = Field(max_length=500)


class EmployeeLinkRequest(ConfirmRequest):
    employee_id: str | None = Field(min_length=1, max_length=128)


class SkipReleaseRequest(BaseModel):
    release: str = Field(min_length=1, max_length=32)


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value is not None else None


def _peer(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@contextmanager
def account_errors() -> Iterator[None]:
    try:
        yield
    except accounts.LoginThrottled as error:
        raise HTTPException(429, str(error), {"Retry-After": str(error.retry_after)}) from error
    except (accounts.AdminRequired, accounts.ConfirmationFailed) as error:
        raise HTTPException(403, str(error)) from error
    except accounts.AccountNotFound as error:
        raise HTTPException(404, str(error)) from error
    except accounts.AccountConflict as error:
        raise HTTPException(409, str(error)) from error
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Workspace account storage failed")
        raise HTTPException(503, "Workspace account storage is unavailable.") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


def _session(request: Request, *, admin: bool = False) -> accounts.UserSession:
    session = getattr(request.state, "user_session", None)
    if not isinstance(session, accounts.UserSession):
        raise HTTPException(401, "A user session is required.", {"WWW-Authenticate": "Bearer"})
    if admin and not session.account.is_admin:
        raise HTTPException(403, "An active administrator session is required.")
    return session


def require_admin(request: Request) -> None:
    _session(request, admin=True)


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SCHEDULE_SCREEN = "master_schedule"
VIEW_ONLY = "Your roles let you view but not change anything on this server."


def require_role(request: Request) -> accounts.AccessRole:
    """The account's business roles; refuses a change when they lack the make-changes permission."""
    role = _session(request).role
    if role is None:
        raise HTTPException(403, "This account does not have a business role on this server.")
    if request.method not in _READ_METHODS and not role.allows(CHANGES_PERMISSION):
        raise HTTPException(403, VIEW_ONLY)
    return role


def require_role_or_admin(request: Request) -> None:
    session = _session(request)
    if session.role is None and not session.account.is_admin:
        raise HTTPException(403, "This account does not have a business role on this server.")


def require_schedule(request: Request) -> accounts.AccessRole:
    """Roles that open the Master Schedule, either part of it."""
    role = require_role(request)
    if not (role.allows(SCHEDULE_SCREEN) or role.schedule_full):
        raise HTTPException(403, "Your roles do not include the Master Schedule.")
    return role


def require_schedule_full(request: Request) -> accounts.AccessRole:
    role = require_role(request)
    if not (role.schedule_full and role.sees_prices):
        raise HTTPException(403, "This action needs the Master Schedule - Schedule and Blankets permission and prices.")
    return role


def _identity(account: accounts.UserAccount) -> dict[str, object]:
    return {
        "id": account.account_id,
        "username": account.username,
        "employee_id": account.employee_id,
        "is_admin": account.is_admin,
    }


def _roles(role: accounts.AccessRole | None) -> list[dict[str, str]]:
    return [{"role_id": role_id, "name": name} for role_id, name in (role.roles if role is not None else ())]


def register(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> Response:
        if request.scope["path"].startswith("/v1/auth/"):
            # FastAPI's default validation response includes submitted input.
            return JSONResponse(status_code=422, content={"detail": "Invalid account request."})
        return await request_validation_exception_handler(request, error)

    @app.post("/v1/auth/login")
    def login(payload: SignInRequest, request: Request, response: Response) -> dict[str, object]:
        # Set by app._check_contract for a client newer than this server: refuse it after the password check.
        refusal = getattr(request.state, "contract_refusal", None)
        if refusal is not None:
            with account_errors():
                accepted = accounts.note_newer_client(
                    payload.username, payload.password.get_secret_value(), peer=_peer(request),
                    release=request.headers.get(compatibility.RELEASE_HEADER),
                    contract=request.state.client_contract,
                )
            if not accepted:
                raise HTTPException(401, "Invalid username or password.", {"WWW-Authenticate": "Bearer"})
            raise refusal
        with account_errors():
            signed_in = accounts.sign_in(
                payload.username, payload.password.get_secret_value(),
                peer=request.client.host if request.client else "unknown",
                device=payload.device, release=request.headers.get(compatibility.RELEASE_HEADER),
                before_session=server_updates.ensure_login_open,
            )
        if signed_in is None:
            raise HTTPException(401, "Invalid username or password.", {"WWW-Authenticate": "Bearer"})
        session, token = signed_in
        response.headers["Cache-Control"] = "no-store"
        return {
            "access_token": token,
            "token_type": "bearer",
            "session_id": session.session_id,
            "account": _identity(session.account),
        }

    @app.get("/v1/auth/me")
    def current_user(request: Request) -> dict[str, object]:
        from .server_routes import modules_for

        session = _session(request)
        with account_errors():
            employee_name = accounts.employee_name(session.account.employee_id)
        return {
            **_identity(session.account), "session_id": session.session_id,
            "roles": _roles(session.role),
            "permissions": sorted(session.role.permissions) if session.role is not None else [],
            "employee_name": employee_name,
            "modules": modules_for(session.role, session.account.employee_id),
        }

    @app.post("/v1/auth/logout", status_code=204)
    def logout(request: Request) -> Response:
        session = _session(request)
        with account_errors():
            accounts.revoke_session(session.session_id)
        return Response(status_code=204)

    @app.get("/v1/auth/accounts")
    def list_accounts(request: Request) -> list[dict[str, object]]:
        session = _session(request, admin=True)
        with account_errors():
            users = accounts.list_accounts(session.session_id)
        return [
            {
                **_identity(item.account), "active": item.account.active,
                "roles": _roles(item.role),
                "employee_name": item.employee_name, "employee_number": item.employee_number,
            }
            for item in users
        ]

    @app.get("/v1/auth/sessions")
    def list_sessions(request: Request) -> list[dict[str, object]]:
        session = _session(request, admin=True)
        with account_errors():
            active_sessions = accounts.list_active_sessions(session.session_id)
        return [
            {
                "id": item.session_id,
                "account_id": item.account_id,
                "username": item.username,
                "created_at": item.created_at,
                "expires_at": item.expires_at,
                "is_current": item.is_current,
                "device": item.device,
                "address": item.address,
                "release": item.release,
                "last_seen_at": item.last_seen_at,
            }
            for item in active_sessions
        ]

    @app.get("/v1/auth/audit")
    def audit_history(request: Request, response: Response) -> list[dict[str, object]]:
        session = _session(request, admin=True)
        with account_errors():
            events = accounts.list_audit_events(session.session_id)
        response.headers["Cache-Control"] = "no-store"
        return [
            {
                "id": item.event_id, "occurred_at": item.occurred_at,
                "actor_id": item.actor_id, "actor_name": item.actor_name,
                "actor_session_id": item.actor_session_id, "action": item.action,
                "target_id": item.target_id,
            }
            for item in events
        ]

    @app.get("/v1/auth/newer-clients")
    def newer_clients(request: Request) -> list[dict[str, object]]:
        """Newer desktops this server refused after a right password, for the administrators' sign-in message."""
        from .app import SERVER_CONTRACT

        session = _session(request, admin=True)
        with account_errors():
            found = accounts.newer_clients(session.session_id, SERVER_CONTRACT.contract)
        return [
            {"release": item.release, "contract": item.contract, "username": item.username,
             "attempts": item.attempts, "last_seen": item.last_seen}
            for item in found
        ]

    @app.post("/v1/auth/newer-clients/skip", status_code=204)
    def skip_newer_release(payload: SkipReleaseRequest, request: Request) -> Response:
        session = _session(request, admin=True)
        with account_errors():
            accounts.skip_newer_release(session.session_id, payload.release)
        return Response(status_code=204)

    @app.delete("/v1/auth/sessions/{session_id}", status_code=204)
    def revoke_session(session_id: UUID, request: Request) -> Response:
        actor = _session(request, admin=True)
        with account_errors():
            accounts.revoke_user_session(actor.session_id, str(session_id))
        return Response(status_code=204)

    @app.post("/v1/auth/accounts", status_code=201)
    def create_account(payload: CreateAccountRequest, request: Request) -> dict[str, object]:
        session = _session(request, admin=True)
        with account_errors():
            account = accounts.create_account(
                session.session_id, payload.username, payload.password.get_secret_value(),
                employee_id=payload.employee_id, is_admin=payload.is_admin,
            )
        return {**_identity(account), "active": account.active}

    @app.put("/v1/auth/accounts/{account_id}/active", status_code=204)
    def set_active(account_id: UUID, payload: AccountStatusRequest, request: Request) -> Response:
        session = _session(request, admin=True)
        with account_errors():
            accounts.set_account_active(session.session_id, str(account_id), payload.active)
        return Response(status_code=204)

    @app.post("/v1/auth/accounts/{account_id}/reset-password", status_code=204)
    def reset_password(account_id: UUID, payload: ResetPasswordRequest, request: Request) -> Response:
        session = _session(request, admin=True)
        with account_errors():
            accounts.reset_password(
                session.session_id, str(account_id), payload.password.get_secret_value(),
                confirm_password=_secret(payload.confirm_password), peer=_peer(request),
            )
        return Response(status_code=204)

    @app.put("/v1/auth/accounts/{account_id}/roles", status_code=204)
    def set_roles(account_id: UUID, payload: RolesRequest, request: Request) -> Response:
        session = _session(request, admin=True)
        with account_errors():
            accounts.change_roles(
                session.session_id, str(account_id), payload.roles, password=_secret(payload.password),
                confirm_password=payload.confirm_password.get_secret_value(), peer=_peer(request),
            )
        return Response(status_code=204)

    @app.get("/v1/auth/roles")
    def list_roles(request: Request) -> list[dict[str, object]]:
        session = _session(request, admin=True)
        with account_errors():
            roles = accounts.list_roles(session.session_id)
        return [
            {"role_id": role.role_id, "name": role.name, "permissions": sorted(role.permissions)}
            for role in roles
        ]

    @app.put("/v1/auth/roles", status_code=204)
    def save_roles(payload: SaveRolesRequest, request: Request) -> Response:
        session = _session(request, admin=True)
        with account_errors():
            accounts.save_roles(
                session.session_id,
                [Role(role.name, set(role.permissions), role.role_id) for role in payload.roles],
                confirm_password=payload.confirm_password.get_secret_value(), peer=_peer(request),
            )
        return Response(status_code=204)

    @app.put("/v1/auth/accounts/{account_id}/employee")
    def set_employee(account_id: UUID, payload: EmployeeLinkRequest, request: Request) -> dict[str, object]:
        session = _session(request, admin=True)
        with account_errors():
            name = accounts.change_employee(
                session.session_id, str(account_id), payload.employee_id,
                confirm_password=payload.confirm_password.get_secret_value(), peer=_peer(request),
            )
        return {"employee_id": payload.employee_id, "employee_name": name}
