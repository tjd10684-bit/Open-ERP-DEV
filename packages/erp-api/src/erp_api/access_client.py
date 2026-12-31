"""Desktop adapter for Users & Permissions through the local API, with `AccessStore`'s load/save."""

from __future__ import annotations

from .access import AccessConfig, Role
from .client import ApiClient, ApiError, _error_message


class RemoteAccessStore:
    def __init__(self, client: ApiClient):
        self.client = client

    def load(self) -> AccessConfig:
        data = self.client._request("GET", "/v1/access")
        try:
            return AccessConfig(
                enabled=bool(data["enabled"]),
                roles=[Role(item["name"], set(item["permissions"]), item["role_id"]) for item in data["roles"]],
                employee_roles={employee: set(held) for employee, held in data["employee_roles"].items()},
                overrides={employee: dict(entries) for employee, entries in data["overrides"].items()},
            )
        except (KeyError, TypeError, AttributeError) as error:
            raise ApiError("The Open ERP API returned invalid permission settings.") from error

    def save(self, config: AccessConfig) -> None:
        payload = {
            "enabled": config.enabled,
            "roles": [{"role_id": role.role_id, "name": role.name, "permissions": sorted(role.permissions)}
                      for role in config.roles],
            "employee_roles": {employee: sorted(held) for employee, held in config.employee_roles.items() if held},
            "overrides": config.overrides,
        }
        try:
            self.client._request("PUT", "/v1/access", payload=payload)
        except ApiError as error:
            if error.status == 400:
                raise ValueError(_error_message(error)) from error
            raise
