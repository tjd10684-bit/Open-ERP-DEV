"""Launch the Schedule tab alone against the local PostgreSQL read pilot."""

import argparse
import os
import tkinter as tk

from master_schedule.gui import MasterScheduleFrame
from qms_common.database import configure_database
from qms_common.database_targets import PostgreSQLTarget
from qms_common.theme import apply_saved_theme

from .client import ApiClient
from .local import LocalApiServer


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--database", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--credential-id", required=True, help="Credential ID in the Open ERP OS vault.")
    parser.add_argument("--part", default="", help="Initial part-number search.")
    args = parser.parse_args()
    try:
        target = PostgreSQLTarget(
            host="127.0.0.1", port=args.port, database=args.database, username=args.username,
            credential_id=args.credential_id, sslmode="disable",
        )
    except ValueError as error:
        parser.error(str(error))

    # Apply to every libpq session opened by this dedicated preview process, including the API.
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"
    configure_database(target)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        root = tk.Tk()
        try:
            root.title("Master Schedule - PostgreSQL read-only preview")
            root.geometry("1400x760")
            apply_saved_theme(root)
            content = MasterScheduleFrame(root, schedule_rows_loader=client.master_schedule_rows, api_preview=True)
            content.search_var.set(args.part)
            content.pack(fill=tk.BOTH, expand=True)
            root.protocol("WM_DELETE_WINDOW", root.quit)
            root.mainloop()
        finally:
            root.destroy()


if __name__ == "__main__":
    main()
