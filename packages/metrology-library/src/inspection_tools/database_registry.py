from __future__ import annotations

import json
from pathlib import Path

from inspection_tools.app_paths import get_config_dir


class DatabaseRegistry:
    def __init__(self, settings_path: Path | None = None) -> None:
        if settings_path is None:
            settings_path = get_config_dir() / "databases.json"
        self.settings_path = Path(settings_path)

    def load(self) -> dict[str, object]:
        if not self.settings_path.exists():
            return {"default": None, "databases": []}
        try:
            settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not read saved database list: {error}") from error

        if not isinstance(settings, dict):
            raise RuntimeError("Saved database preferences must contain a JSON object.")
        default = settings.get("default")
        databases = settings.get("databases", [])
        if default is not None and not isinstance(default, str):
            raise RuntimeError("Saved database preferences contain an invalid default path.")
        if not isinstance(databases, list) or not all(isinstance(path, str) for path in databases):
            raise RuntimeError("Saved database preferences contain an invalid database list.")
        return {"default": default, "databases": databases}

    def remember(self, path: str | Path) -> None:
        database_path = str(Path(path).expanduser().resolve())
        settings = self.load()
        databases = settings["databases"]
        assert isinstance(databases, list)
        databases = [existing for existing in databases if Path(existing) != Path(database_path)]
        databases.insert(0, database_path)

        self._save({"default": database_path, "databases": databases[:20]})

    def forget(self, path: str | Path) -> None:
        database_path = str(Path(path).expanduser().resolve())
        settings = self.load()
        databases = settings["databases"]
        assert isinstance(databases, list)
        databases = [existing for existing in databases if Path(existing) != Path(database_path)]
        default = settings["default"]
        if default == database_path:
            default = databases[0] if databases else None
        self._save({"default": default, "databases": databases})

    def _save(self, settings: dict[str, object]) -> None:
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(
                json.dumps(settings, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as error:
            raise RuntimeError(f"Could not save database preferences: {error}") from error
