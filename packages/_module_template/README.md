# Module Template

Copy this whole folder to start a new QMS module (e.g. `packages/calibration-tracker/`), then:

1. Rename the folder under `packages/`.
2. Rename `src/template_module/` to your module's package name (use `snake_case`).
3. Update `pyproject.toml`: `name`, `description`, the `[project.scripts]` entry point, and the package name under `[tool.setuptools.packages.find]` (the `where = ["src"]` line can stay as-is).
4. Replace `src/<your_module>/__main__.py` with the real application entry point (`main()` should remain the callable the console script points to).
5. Add real tests under `tests/`, replacing `test_placeholder.py`.
6. Update this `README.md` to describe the module.
7. If the module needs shared logic (database helpers, models, report generation, etc.) that overlaps with another module, put it in [libs/qms_common](../../libs/qms_common) instead of duplicating it.

## Layout

- `pyproject.toml` — package metadata, dependencies, and the console-script entry point.
- `src/template_module/` — the installable package (rename this).
- `tests/` — pytest test suite for this module.
- `config/` (add if needed) — user-editable JSON/SQL config shipped next to the app, following the pattern used by [metrology-library](../metrology-library).
