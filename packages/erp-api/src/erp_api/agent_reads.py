"""Read-only, named operations for the desktop's paired assistant bridge."""

import hashlib
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

from master_schedule.agent_api import AGENT_READS
from qms_common.database import DatabaseError, get_database_target


class AgentRead(BaseModel):
    """The bearer-authenticated desktop supplies the scope, not the paired assistant."""

    model_config = ConfigDict(extra="forbid", strict=True)
    identity: str
    operation: str
    request: dict
    modules: list[str]
    admin: bool
    employee_id: str

    def module_allowed(self, module: str) -> bool:
        return module in self.modules

    def allows(self, permission: str) -> bool:
        return permission == "access_admin" and self.admin


def _target():
    try:
        target = get_database_target()
        file_id = None
        if isinstance(target, Path):
            stat = target.stat()
            file_id = (stat.st_dev, stat.st_ino)
        identity = hashlib.sha256(repr((target, file_id)).encode()).hexdigest()
        return target, file_id, identity
    except (OSError, RuntimeError) as error:
        raise HTTPException(503, "The selected database is unavailable.") from error


def register(app: FastAPI) -> None:
    @app.get("/v1/agent/target")
    def agent_target() -> dict:
        target, _, identity = _target()
        return {"name": target.name if isinstance(target, Path) else target.database, "identity": identity}

    @app.post("/v1/agent/read")
    def agent_read(body: AgentRead) -> dict:
        if not body.module_allowed("master_schedule"):
            raise HTTPException(403, "Master Schedule access is required.")
        read = AGENT_READS.get(body.operation)
        if read is None:
            raise HTTPException(400, "Unsupported agent read.")
        target, file_id, identity = _target()
        if identity != body.identity:
            raise HTTPException(409, "The selected database changed.")
        try:
            return read(target, body, body.request, expected_identity=file_id)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        except (OSError, DatabaseError, sqlite3.Error) as error:
            raise HTTPException(503, "The requested data is unavailable.") from error
