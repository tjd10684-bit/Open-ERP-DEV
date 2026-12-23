"""Non-secret identifiers and credentials for server database connections."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from uuid import uuid4


@dataclass(frozen=True)
class PostgreSQLTarget:
    """A PostgreSQL connection description; the password is stored separately.

    ``authentication="peer"`` signs in as the operating-system account running Open ERP, through
    PostgreSQL's local socket on the same server, so there is no password to store or unlock.
    """

    host: str
    database: str
    username: str
    port: int = 5432
    sslmode: str = "prefer"
    credential_id: str = field(default_factory=lambda: f"postgresql:{uuid4()}")
    authentication: str = "password"

    def __post_init__(self) -> None:
        if not self.host.strip():
            raise ValueError("A PostgreSQL server host is required.")
        if not self.database.strip():
            raise ValueError("A PostgreSQL database name is required.")
        if not self.username.strip():
            raise ValueError("A PostgreSQL username is required.")
        if not 1 <= self.port <= 65535:
            raise ValueError("The PostgreSQL port must be between 1 and 65535.")
        if self.sslmode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
            raise ValueError("Select a supported PostgreSQL SSL mode.")
        if self.authentication not in {"password", "peer"}:
            raise ValueError("Select password or peer authentication for PostgreSQL.")
        if self.authentication == "peer":
            if not self.host.startswith("/"):
                raise ValueError(
                    "Peer authentication connects through PostgreSQL's local socket; use its folder "
                    "(for example /var/run/postgresql) as the host."
                )
            if self.sslmode not in {"disable", "allow", "prefer"}:
                raise ValueError(
                    "A local-socket connection never leaves this server and cannot use SSL; "
                    "use the disable, allow or prefer SSL mode."
                )

    @property
    def id(self) -> str:
        return self.credential_id

    @property
    def uses_password(self) -> bool:
        return self.authentication == "password"

    def to_dict(self) -> dict[str, object]:
        """Return JSON-safe settings with no password or secret-bearing DSN."""
        values = asdict(self)
        values["credential_id"] = self.id
        return values

    @classmethod
    def from_dict(cls, values: dict[str, object]) -> PostgreSQLTarget:
        return cls(
            host=str(values["host"]),
            database=str(values["database"]),
            username=str(values["username"]),
            port=int(values.get("port", 5432)),
            sslmode=str(values.get("sslmode", "prefer")),
            credential_id=str(values.get("credential_id") or f"postgresql:{uuid4()}"),
            authentication=str(values.get("authentication", "password")),
        )


class CredentialStoreError(RuntimeError):
    """A server password could not be stored or retrieved securely."""


class PostgreSQLCredentialStore:
    """Keep passwords in the platform keyring, keyed by a non-secret target identifier."""

    SERVICE_NAME = "Open ERP PostgreSQL"

    @staticmethod
    def _keyring():
        try:
            import keyring
        except ImportError as error:
            raise CredentialStoreError(
                "Secure password storage is unavailable. Install the OS credential-vault support "
                "or enter the password again when connecting."
            ) from error
        return keyring

    def save(self, target: PostgreSQLTarget, password: str) -> str:
        if not password:
            raise ValueError("A PostgreSQL password cannot be empty.")
        credential_id = target.id
        keyring = self._keyring()
        try:
            keyring.set_password(self.SERVICE_NAME, credential_id, password)
        except Exception as error:
            raise CredentialStoreError(
                "Could not save the PostgreSQL password in the operating-system credential vault."
            ) from error
        return credential_id

    def load(self, credential_id: str) -> str | None:
        keyring = self._keyring()
        try:
            return keyring.get_password(self.SERVICE_NAME, credential_id)
        except Exception as error:
            raise CredentialStoreError(
                "Could not read the PostgreSQL password from the operating-system credential vault."
            ) from error

    def delete(self, credential_id: str) -> None:
        keyring = self._keyring()
        try:
            keyring.delete_password(self.SERVICE_NAME, credential_id)
        except keyring.errors.PasswordDeleteError:
            return
        except Exception as error:
            raise CredentialStoreError(
                "Could not remove the PostgreSQL password from the operating-system credential vault."
            ) from error
