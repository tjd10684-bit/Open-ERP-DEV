"""Restricted HTTPS pilot for workspace setup and permission-checked previews."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from qms_common.database import DatabaseError, configure_database, get_database_target, open_connection
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentRootUnavailable, DocumentStoreError,
    current_document_root, load_root_setting, locate_root_manually, setup_document_root,
)

from . import accounts, auth, maintenance, monitoring, settings
from .connection_code import single_certificate

# Where packaging/linux/make-certificates.sh puts the shop's public certificate authority.
DEFAULT_CERTIFICATE_AUTHORITY = "/etc/open-erp/tls/shop-ca.crt"
logger = logging.getLogger(__name__)


def register_connection(app: FastAPI) -> None:
    # Open before sign-in (create_app's OPEN_ROUTES): a new PC checks the server with it first.
    @app.get("/v1/connection/certificate-authority")
    def certificate_authority() -> dict[str, str]:
        """The shop's public certificate authority; a connection code carries its fingerprint."""
        path = Path(os.environ.get("OPEN_ERP_CA_CERTIFICATE", "").strip() or DEFAULT_CERTIFICATE_AUTHORITY)
        try:
            # Only the certificate is sent, so a key stored in the same file by mistake never leaves.
            authority = single_certificate(path.read_text(encoding="ascii"))
        except (OSError, ValueError) as error:
            logger.error("Could not hand out the certificate authority in %s: %s", path, error)
            raise HTTPException(
                503, "The server can't hand out its certificate authority. Its administrator should check "
                "OPEN_ERP_CA_CERTIFICATE and the server log.",
            ) from error
        return {"certificate_authority": authority}


def register_setup(app: FastAPI) -> None:
    # Business and setup-only desktops both need the workspace icon and idle lock interval.
    readers = APIRouter(dependencies=[Depends(auth.require_role_or_admin)])
    settings.register_company_read(readers)
    settings.register_timeout_read(readers)
    app.include_router(readers)

    router = APIRouter(dependencies=[Depends(auth.require_admin)])
    settings.register_company_write(router)
    maintenance.register_backup_setup(router)
    maintenance.register_server_jobs(router)
    monitoring.register(router)

    @router.get("/v1/setup/documents")
    def documents() -> dict[str, str]:
        with settings._operation():
            try:
                root = current_document_root()
            except DocumentRootNotConfigured:
                return {"status": "not_configured"}
            except DocumentRootUnavailable:
                return {"status": "unavailable"}
            return {"status": "ready", "name": root.name}

    app.include_router(router)


def create_pilot_app() -> FastAPI:
    """Uvicorn factory; run on a private interface with verified HTTPS."""
    from .app import LOOPBACK_HOSTS, create_app

    configure_database(get_database_target())
    with open_connection() as connection:
        accounts.ensure_auth_schema(connection)
    hostname = os.environ.get("OPEN_ERP_PILOT_HOST", "").strip()
    if "*" in hostname:
        raise ValueError("OPEN_ERP_PILOT_HOST must be an exact hostname, not a wildcard.")
    hosts = (*LOOPBACK_HOSTS, hostname) if hostname else LOOPBACK_HOSTS
    app = create_app(None, allowed_hosts=hosts)

    @app.middleware("http")
    async def require_https(request: Request, call_next):
        if request.url.scheme != "https":
            return JSONResponse(status_code=400, content={"detail": "Server pilot requests require HTTPS."})
        return await call_next(request)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Configure a document folder from the trusted API host.")
    parser.add_argument("--document-folder", required=True, type=Path)
    args = parser.parse_args()
    folder = args.document_folder.expanduser()
    if not folder.is_absolute():
        parser.error("--document-folder must be an absolute path on this host.")
    try:
        configure_database(get_database_target())
        with open_connection() as connection:
            accounts.ensure_auth_schema(connection)
        if load_root_setting() is None:
            root = setup_document_root(folder)
        else:
            root = locate_root_manually(folder)
    except (DatabaseError, DocumentStoreError, OSError) as error:
        parser.exit(1, f"Could not configure the server document folder: {error}\n")
    print(f"Server document folder: {root}")


if __name__ == "__main__":
    main()
