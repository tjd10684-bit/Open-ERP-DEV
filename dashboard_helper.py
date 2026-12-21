"""Shared snapshot and timing helpers for local pytest dashboards."""

import json
import os
import time
import warnings
from pathlib import Path


def write_snapshot(path: Path, snapshot: dict) -> None:
    pending = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        pending.write_text(f"showProgress({json.dumps(snapshot)});", encoding="utf-8")
        for attempt in range(20):
            try:
                pending.replace(path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.025)
    except OSError:
        try:
            pending.unlink(missing_ok=True)
        except OSError as error:
            warnings.warn(f"Could not remove dashboard temporary file: {error}")
        raise


def read_snapshot(path: Path) -> dict | None:
    if not path.exists():
        return None
    for attempt in range(20):
        try:
            text = path.read_text(encoding="utf-8")
            break
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.025)
    prefix, suffix = "showProgress(", ");"
    if not text.startswith(prefix) or not text.endswith(suffix):
        raise ValueError(f"Invalid dashboard snapshot: {path}")
    return json.loads(text[len(prefix):-len(suffix)])


def record_timing(recent: list, slowest: list, name: str, duration: float, outcome: str) -> None:
    entry = {"test": name, "seconds": duration, "outcome": outcome, "finished": time.time()}
    recent.append(entry)
    del recent[:-10]
    slowest.append(entry)
    slowest.sort(key=lambda item: item["seconds"], reverse=True)
    del slowest[10:]
