# data/

Business data does not go in this git repository.

- `legacy_part_sandbox/` (real customer PO folders, inspection charts and certificates, copied
  from the old `INSPECTION FRONT END/PART SANDBOX/INSPECTION` folder) was deliberately left out
  of git. It stays in the private Google Drive archive of the pre-git project and must never be
  added here. It should eventually move to a proper document-control location.
- The Open ERP SQLite database and its `_backups` folder also live outside the repository, on
  Google Drive. `.gitignore` blocks database files from being committed.