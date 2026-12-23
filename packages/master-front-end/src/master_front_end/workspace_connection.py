"""Desktop server profiles and sign-in; no local database selection or credentials."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from erp_api.access import ADMIN_PERMISSION, BUILT_IN_ROLE_IDS, SCHEDULE_FULL_PERMISSION, Access, built_in_role_access
from erp_api.client import ApiClient, ApiError, server_origin
from qms_common.database import DatabaseError, get_config_dir

logger = logging.getLogger(__name__)
API_VERSION = "1"


class ServerProfiles:
    """Remember only the HTTPS origin and the last confirmed workspace UUID."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else get_config_dir() / "server-workspaces.json"

    def load(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected workspace profiles.")
            return {server_origin(url): str(UUID(workspace_id)) for url, workspace_id in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as error:
            raise DatabaseError("Could not read the saved server workspace profiles.") from error

    def _save(self, profiles: dict[str, str]) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as file:
                temporary = Path(file.name)
                json.dump(profiles, file, indent=2)
                file.write("\n")
            temporary.replace(self.path)
        except OSError as error:
            raise DatabaseError("Could not save server workspace profiles.") from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def remember(self, url: str, workspace_id: str) -> None:
        profiles = self.load()
        existing = profiles.get(url)
        if existing is not None and existing != workspace_id:
            raise DatabaseError(
                "This server now reports a different workspace. Check the URL with your administrator. "
                "To connect after a confirmed change, remove the saved server profile first."
            )
        if existing is None:
            profiles[url] = workspace_id
            self._save(profiles)

    def forget(self, url: str) -> None:
        profiles = self.load()
        if url in profiles:
            del profiles[url]
            self._save(profiles)


@dataclass(frozen=True)
class ServerSession:
    client: ApiClient
    workspace_id: str
    backend: str
    account_id: str
    username: str
    is_admin: bool
    role: str | None = None
    # Screens the server serves for this account; None from servers that predate the list.
    modules: frozenset[str] | None = None
    # The employee the account is linked to on the server (``auth_admin --employee``), if any.
    employee_id: str | None = None
    employee_name: str | None = None

    @property
    def access(self) -> Access | None:
        """The built-in role's desktop access, or None when the account has no business role.

        Screens the server does not serve yet are left out, so the sidebar only offers working ones.
        A linked account shows the employee's name and keeps Time Tracker to that employee's time."""
        if self.role is None:
            return None
        access = built_in_role_access(self.role, self.employee_name or self.username)
        permissions = access.permissions if self.modules is None else frozenset(
            permission for permission in access.permissions
            if permission in self.modules or permission in (SCHEDULE_FULL_PERMISSION, ADMIN_PERMISSION)
        )
        return Access(access.employee_name, permissions, self.employee_id or "")


def connect_server(profiles: ServerProfiles, url: str, username: str, password: str) -> ServerSession:
    client = ApiClient.for_server(url)
    if not username.strip() or not password:
        raise ValueError("Enter your username and password.")
    client.login(username, password)
    try:
        health = client.health()
        if not isinstance(health, dict) or health.get("status") != "ok" or health.get("api_version") != API_VERSION:
            raise ApiError("The server is not ready or is incompatible with this desktop.")
        workspace = client.workspace()
        if workspace["api_version"] != API_VERSION or workspace["backend"] not in ("sqlite", "postgresql"):
            raise ApiError("The server returned an incompatible workspace.")
        identity = client.current_user()
        role = identity.get("role")
        modules = identity.get("modules")
        employee_id, employee_name = identity.get("employee_id"), identity.get("employee_name")
        if (not isinstance(identity.get("username"), str) or not isinstance(identity.get("is_admin"), bool)
                or (role is not None and role not in BUILT_IN_ROLE_IDS)
                or (modules is not None and (
                    not isinstance(modules, list) or not all(isinstance(module, str) for module in modules)))
                or not all(value is None or isinstance(value, str) for value in (employee_id, employee_name))):
            raise ApiError("The server returned an invalid account identity.")
        workspace_id = str(UUID(workspace["workspace_id"]))
        profiles.remember(client.base_url, workspace_id)
        return ServerSession(client, workspace_id, workspace["backend"], identity["id"], identity["username"],
                             identity["is_admin"], role, frozenset(modules) if modules is not None else None,
                             employee_id or None, employee_name or None)
    except (DatabaseError, OSError, ValueError):
        try:
            client.logout()
        except (DatabaseError, OSError, ValueError):
            logger.warning("Could not revoke the rejected server workspace session", exc_info=True)
        raise
