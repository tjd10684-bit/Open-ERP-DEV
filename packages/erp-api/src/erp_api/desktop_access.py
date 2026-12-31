"""Users & Permissions for desktop employee-number sign-in, on the local API only.

The rules are `access.AccessStore`'s. Private-server accounts are managed through `/v1/auth` instead
(`auth.py`), so these routes are not registered there.
"""

from __future__ import annotations

from fastapi import FastAPI
from pydantic import BaseModel

from . import access
from .settings import _operation


class RoleModel(BaseModel):
    role_id: str
    name: str
    permissions: list[str]


class AccessModel(BaseModel):
    enabled: bool
    roles: list[RoleModel]
    # employee id -> role ids
    employee_roles: dict[str, list[str]]
    # employee id -> {permission: allowed}; entries override the roles.
    overrides: dict[str, dict[str, bool]]


def register(app: FastAPI) -> None:
    @app.get("/v1/access")
    def access_settings() -> AccessModel:
        with _operation():
            config = access.AccessStore.load()
        return AccessModel(
            enabled=config.enabled,
            roles=[RoleModel(role_id=role.role_id, name=role.name, permissions=sorted(role.permissions))
                   for role in config.roles],
            employee_roles={employee: sorted(held) for employee, held in config.employee_roles.items()},
            overrides=config.overrides,
        )

    @app.put("/v1/access", status_code=204)
    def save_access_settings(payload: AccessModel) -> None:
        config = access.AccessConfig(
            enabled=payload.enabled,
            roles=[access.Role(role.name, set(role.permissions), role.role_id) for role in payload.roles],
            employee_roles={employee: set(held) for employee, held in payload.employee_roles.items() if held},
            overrides={employee: dict(entries) for employee, entries in payload.overrides.items()},
        )
        with _operation():
            access.AccessStore.save(config)
