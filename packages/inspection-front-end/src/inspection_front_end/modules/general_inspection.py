"""Naming for reusable inspection-plan workbooks."""


def get_inspection_filename(revision):
    revision = str(revision).strip().upper()
    return f"inspection_plan_{revision}.xlsx"

