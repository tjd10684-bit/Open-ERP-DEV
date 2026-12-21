"""Users & Permissions for desktop employee-number sign-in, on the local API only.

The rules are `master_front_end.access.AccessStore`'s. Private-server accounts are different: they get
a built-in business role on the trusted host (`accounts.set_account_role`), so these routes are not
registered there.
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .settings import _operation


class RoleModel(BaseModel):
    role_id: str
    name: str
    permissions: list[str]


class AccessModel(BaseModel):
    enabled: bool
    roles: list[RoleModel]
    # employee id -> role id
    employee_roles: dict[str, str]
    # employee id -> {permission: allowed}; entries override the role.
    overrides: dict[str, dict[str, bool]]


def _access():
    try:
        from master_front_end import access
    except ImportError as error:
        raise HTTPException(503, "Install the Open ERP desktop on the API host to manage sign-in.") from error
    return access


def register(app: FastAPI) -> None:
    @app.get("/v1/access")
    def access_settings() -> AccessModel:
        access = _access()
        with _operation():
            config = access.AccessStore.load()
        return AccessModel(
            enabled=config.enabled,
            roles=[RoleModel(role_id=role.role_id, name=role.name, permissions=sorted(role.permissions))
                   for role in config.roles],
            employee_roles=config.employee_roles, overrides=config.overrides,
        )

    @app.put("/v1/access", status_code=204)
    def save_access_settings(payload: AccessModel) -> None:
        access = _access()
        config = access.AccessConfig(
            enabled=payload.enabled,
            roles=[access.Role(role.name, set(role.permissions), role.role_id) for role in payload.roles],
            employee_roles=dict(payload.employee_roles),
            overrides={employee: dict(entries) for employee, entries in payload.overrides.items()},
        )
        with _operation():
            access.AccessStore.save(config)
