"""Desktop adapter for Users & Permissions through the local API, with `AccessStore`'s load/save."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .client import ApiClient, ApiError, _error_message

if TYPE_CHECKING:
    from master_front_end.access import AccessConfig


class RemoteAccessStore:
    def __init__(self, client: ApiClient):
        self.client = client

    def load(self) -> AccessConfig:
        from master_front_end.access import AccessConfig, Role

        data = self.client._request("GET", "/v1/access")
        try:
            return AccessConfig(
                enabled=bool(data["enabled"]),
                roles=[Role(item["name"], set(item["permissions"]), item["role_id"]) for item in data["roles"]],
                employee_roles=dict(data["employee_roles"]),
                overrides={employee: dict(entries) for employee, entries in data["overrides"].items()},
            )
        except (KeyError, TypeError, AttributeError) as error:
            raise ApiError("The Open ERP API returned invalid permission settings.") from error

    def save(self, config: AccessConfig) -> None:
        payload = {
            "enabled": config.enabled,
            "roles": [{"role_id": role.role_id, "name": role.name, "permissions": sorted(role.permissions)}
                      for role in config.roles],
            "employee_roles": config.employee_roles,
            "overrides": config.overrides,
        }
        try:
            self.client._request("PUT", "/v1/access", payload=payload)
        except ApiError as error:
            if error.status == 400:
                raise ValueError(_error_message(error)) from error
            raise
