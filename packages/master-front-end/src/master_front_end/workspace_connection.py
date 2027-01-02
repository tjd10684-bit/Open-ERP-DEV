"""Desktop server profiles and sign-in; no local database selection or credentials."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from erp_api.access import (
    ADMIN_PERMISSION, ALL_EMPLOYEES_PERMISSION, CHANGES_PERMISSION, PRICES_PERMISSION, SCHEDULE_FULL_PERMISSION,
    Access, access_from_permissions,
)
from erp_api.client import ApiClient, ApiError, IncompatibleServerError, server_origin
from erp_api.compatibility import SERVER_TOO_OLD
from erp_api.connection_code import single_certificate
from qms_common.database import DatabaseError, get_config_dir

from . import __version__

logger = logging.getLogger(__name__)
API_VERSION = "1"


class WorkspaceMismatch(DatabaseError):
    def __init__(self, url: str, saved_workspace_id: str) -> None:
        super().__init__(
            "This server now reports a different workspace. Ask your administrator to confirm "
            "the server address and the workspace change."
        )
        self.url = url
        self.saved_workspace_id = saved_workspace_id


class ServerProfiles:
    """Remember each server's HTTPS origin and last confirmed workspace UUID, and the certificate
    authority (public, never a credential) of each server added with a connection code."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else get_config_dir() / "server-workspaces.json"
        # A file of its own: older versions read server-workspaces.json as addresses and workspaces only.
        self.authorities_path = self.path.with_name("server-authorities.json")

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

    def servers(self) -> list[str]:
        """Every saved server: those signed in to before, then those only added with a connection code."""
        return list(dict.fromkeys([*self.load(), *self.authorities()]))

    def _save(self, profiles: dict[str, str]) -> None:
        _write_json(self.path, profiles, "Could not save server workspace profiles.")

    def remember(self, url: str, workspace_id: str) -> None:
        profiles = self.load()
        existing = profiles.get(url)
        if existing is not None and existing != workspace_id:
            raise WorkspaceMismatch(url, existing)
        if existing is None:
            profiles[url] = workspace_id
            self._save(profiles)

    def reset_workspace(self, url: str, saved_workspace_id: str) -> None:
        """Clear only the workspace ID that caused the mismatch, never the server's certificate."""
        profiles = self.load()
        if profiles.get(url) != saved_workspace_id:
            raise DatabaseError("The saved workspace has changed since you tried to sign in. Sign in again.")
        del profiles[url]
        self._save(profiles)

    def forget(self, url: str) -> None:
        profiles = self.load()
        # Keep the workspace mismatch check in place if removing the certificate fails.
        authorities = self.authorities()
        if url in authorities:
            del authorities[url]
            _write_json(self.authorities_path, authorities, "Could not save the server certificates.")
        if url in profiles:
            del profiles[url]
            self._save(profiles)

    def authorities(self) -> dict[str, str]:
        try:
            data = json.loads(self.authorities_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected server certificates.")
            return {server_origin(url): single_certificate(authority) for url, authority in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as error:
            raise DatabaseError("Could not read the saved server certificates.") from error

    def authority(self, url: str) -> str | None:
        """The certificate authority saved for this server from its connection code, if any."""
        return self.authorities().get(server_origin(url))

    def trust(self, url: str, authority: str) -> None:
        """Save the authority that connection_code.fetch_authority checked; it then signs this server only."""
        authorities = self.authorities()
        authorities[server_origin(url)] = single_certificate(authority)
        _write_json(self.authorities_path, authorities, "Could not save the server certificate.")


def _write_json(path: Path, data: dict[str, str], failure: str) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, indent=2)
            file.write("\n")
        temporary.replace(path)
    except OSError as error:
        raise DatabaseError(failure) from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

@dataclass(frozen=True)
class ServerSession:
    client: ApiClient
    workspace_id: str
    backend: str
    account_id: str
    username: str
    is_admin: bool
    # The account's business roles as (role id, name) pairs, and everything they allow together.
    roles: tuple[tuple[str, str], ...] = ()
    permissions: frozenset[str] = frozenset()
    # Screens the server serves for this account; None from servers that predate the list.
    modules: frozenset[str] | None = None
    # The employee the account is linked to on the server (``auth_admin --employee``), if any.
    employee_id: str | None = None
    employee_name: str | None = None

    @property
    def role_names(self) -> str:
        """The roles' names for messages, such as "Quality, Shipping & Receiving"."""
        return ", ".join(name for _role_id, name in self.roles)

    @property
    def owner(self) -> bool:
        """Owner-level: a setup administrator whose roles include Users & Permissions."""
        return self.is_admin and ADMIN_PERMISSION in self.permissions

    @property
    def access(self) -> Access | None:
        """The roles' desktop access, or None when the account has no business role.

        Screens the server does not serve yet are left out, so the sidebar only offers working ones.
        A linked account shows the employee's name and keeps Time Tracker to that employee's time."""
        if not self.roles:
            return None
        permissions = self.permissions if self.modules is None else frozenset(
            permission for permission in self.permissions if permission in self.modules or permission in _EXTRAS
        )
        return access_from_permissions(permissions, self.employee_name or self.username, self.employee_id or "")


_EXTRAS = frozenset({
    SCHEDULE_FULL_PERMISSION, ADMIN_PERMISSION, ALL_EMPLOYEES_PERMISSION, PRICES_PERMISSION, CHANGES_PERMISSION,
})


def identity_roles(identity: dict) -> tuple[tuple[tuple[str, str], ...], frozenset[str]]:
    """The roles and permissions in a /v1/auth/me response; ValueError when they are malformed."""
    roles, permissions = identity.get("roles"), identity.get("permissions")
    if (not isinstance(roles, list) or not isinstance(permissions, list)
            or not all(isinstance(item, dict) and isinstance(item.get("role_id"), str)
                       and isinstance(item.get("name"), str) for item in roles)
            or not all(isinstance(permission, str) for permission in permissions)):
        raise ApiError("The server returned an invalid account identity.")
    return tuple((item["role_id"], item["name"]) for item in roles), frozenset(permissions)


def _report_newer_desktop(client: ApiClient, username: str, password: str) -> None:
    """Sign in to a server too old for this desktop, so it can tell its administrators which version tried.

    The server checks the password, then refuses without a session. A wrong password or too many tries is
    reported instead of the version problem; after any other failure the version problem is reported."""
    try:
        client.login(username, password)
    except IncompatibleServerError:
        return
    except ApiError as error:
        if error.status in (401, 429):
            raise
        logger.warning("Could not tell the server which newer version tried to sign in: %s", error)
        return
    # A server from before the version check signed this desktop in instead; leave no session behind.
    try:
        client.logout()
    except (DatabaseError, OSError, ValueError):
        logger.warning("Could not sign out of a server too old for this desktop", exc_info=True)


def connect_server(profiles: ServerProfiles, url: str, username: str, password: str) -> ServerSession:
    origin = server_origin(url)
    client = ApiClient.for_server(origin, authority=profiles.authority(origin), release=__version__)
    if not username.strip() or not password:
        raise ValueError("Enter your username and password.")
    # Before signing in, so a mismatch names the side to update instead of failing later.
    try:
        client.check_compatibility()
    except IncompatibleServerError as refusal:
        if refusal.problem == SERVER_TOO_OLD:
            _report_newer_desktop(client, username, password)
        raise
    client.login(username, password)
    try:
        health = client.health()
        if not isinstance(health, dict) or health.get("status") != "ok" or health.get("api_version") != API_VERSION:
            raise ApiError("The server is not ready or is incompatible with this desktop.")
        workspace = client.workspace()
        if workspace["api_version"] != API_VERSION or workspace["backend"] not in ("sqlite", "postgresql"):
            raise ApiError("The server returned an incompatible workspace.")
        identity = client.current_user()
        roles, permissions = identity_roles(identity)
        modules = identity.get("modules")
        employee_id, employee_name = identity.get("employee_id"), identity.get("employee_name")
        if (not isinstance(identity.get("username"), str) or not isinstance(identity.get("is_admin"), bool)
                or (modules is not None and (
                    not isinstance(modules, list) or not all(isinstance(module, str) for module in modules)))
                or not all(value is None or isinstance(value, str) for value in (employee_id, employee_name))):
            raise ApiError("The server returned an invalid account identity.")
        workspace_id = str(UUID(workspace["workspace_id"]))
        profiles.remember(client.base_url, workspace_id)
        return ServerSession(client, workspace_id, workspace["backend"], identity["id"], identity["username"],
                             identity["is_admin"], roles, permissions,
                             frozenset(modules) if modules is not None else None,
                             employee_id or None, employee_name or None)
    except (DatabaseError, OSError, ValueError):
        try:
            client.logout()
        except (DatabaseError, OSError, ValueError):
            logger.warning("Could not revoke the rejected server workspace session", exc_info=True)
        raise
