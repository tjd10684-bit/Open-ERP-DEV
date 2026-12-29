"""Desktop adapter for host-managed backups and recovery."""

from datetime import datetime

from pydantic import ValidationError

from qms_common.backup_policy import BackupPolicy

from .backup_status import BackupStatus, Destination
from .client import ApiClient, ApiError


class RemoteBackups:
    def __init__(self, client: ApiClient):
        self.client = client

    def _request(self, method: str, path: str, *, timeout: float = 300, **kwargs):
        try:
            return self.client._request(method, "/v1/backups/" + path, timeout=timeout, **kwargs)
        except ApiError as error:
            if isinstance(error.detail, str):
                raise ApiError(error.detail, status=error.status) from error
            raise

    def status(self) -> BackupStatus | None:
        """Older servers have no status route; don't alarm on every sign-in."""
        if not self.client._supports("backup-status"):
            return None
        data = self._request("GET", "status", timeout=15)
        try:
            return BackupStatus.model_validate(data)
        except ValidationError as error:
            raise ApiError("The server returned an invalid backup status.") from error

    def retry(self, destination: Destination, expected_attempt: datetime | None, *, confirm_pause: bool) -> None:
        result = self._request("POST", "retry", timeout=15, payload={
            "destination": destination,
            "expected_attempt": expected_attempt.isoformat() if expected_attempt else None,
            "confirm_pause": confirm_pause,
        })
        if result != {"destination": destination, "state": "queued"}:
            raise ApiError("The server did not confirm the retry request. Refresh Backup Status.")

    def policy(self) -> BackupPolicy | None:
        """None means PostgreSQL: scheduling and retention belong to the server."""
        data = self._request("GET", "policy")
        return BackupPolicy(**data) if data is not None else None

    def save(self, policy: BackupPolicy, *, cleanup: bool = False) -> tuple[BackupPolicy, int]:
        data = self._request("PUT", "policy", params={"cleanup": str(cleanup)}, payload={
            "enabled": policy.enabled,
            "keep_all_hours": policy.keep_all_hours,
            "keep_daily_days": policy.keep_daily_days,
            "keep_weekly_weeks": policy.keep_weekly_weeks,
            "keep_monthly": policy.keep_monthly,
        })
        return BackupPolicy(**data["policy"]), data["removed"]

    def snapshot(self, *, automatic: bool) -> str | None:
        return self._request("POST", "snapshots", payload={"automatic": automatic})["snapshot"]

    def snapshots(self) -> list[str]:
        return self._request("GET", "snapshots")

    def restore(self, snapshot_id: str) -> tuple[str, list[str]]:
        data = self._request("POST", "restore", payload={"snapshot_id": snapshot_id})
        return data["database"], data["missing_exports"]
