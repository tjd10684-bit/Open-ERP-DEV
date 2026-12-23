"""Run package test areas in separate pytest processes and publish dashboard progress.

Each run records how long every test file took (``.pytest_cache/test-timings.json``). The next run
starts the longest work first and splits the slow areas listed in ``SPLIT_AREAS`` into groups of
about ``SHARD_SECONDS`` that run at the same time.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dashboard_helper import read_snapshot, write_snapshot

CACHE = ROOT / ".pytest_cache"
DASHBOARD = CACHE / "test-progress.js"
# Qt tests run offscreen and keep their settings per process, so several can run at once.
# API tests start their own servers on free ports, each on its own temporary workspace.
# Tk tests share real windows and keyboard focus, so Tk areas are never split; erp-api keeps
# its Tk screen tests in test_api.py, and one file always stays in one group.
SPLIT_AREAS = {"master-qt", "erp-api"}
SHARD_SECONDS = 180
UNKNOWN_FILE_SECONDS = 30


def areas():
    result = {}
    for folder in ("packages", "libs"):
        for project in sorted((ROOT / folder).iterdir()):
            if project.name != "_module_template" and project.is_dir() and (project / "tests").is_dir():
                name = project.name
                if name in result:
                    raise ValueError(f"Duplicate test area name: {name}")
                result[name] = project
    result["test-infrastructure"] = ROOT / "tests"
    return result


def timings_path() -> Path:
    return CACHE / "test-timings.json"


def load_timings() -> dict[str, float]:
    try:
        timings = json.loads(timings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return timings if isinstance(timings, dict) else {}


def area_test_files(area: Path) -> list[Path]:
    tests = area / "tests" if (area / "tests").is_dir() else area
    return sorted(tests.rglob("test_*.py"))


def plan(selected: dict[str, Path], timings: dict[str, float]) -> dict[str, list[Path]]:
    """Areas to run, longest first, with each slow splittable area divided into balanced groups."""
    planned = []
    for name, area in selected.items():
        files = area_test_files(area)
        seconds = {
            file: float(timings.get(file.relative_to(ROOT).as_posix(), UNKNOWN_FILE_SECONDS)) for file in files
        }
        total = sum(seconds.values())
        groups = min(len(files), math.ceil(total / SHARD_SECONDS)) if name in SPLIT_AREAS else 1
        if groups <= 1:
            planned.append((total, name, [area]))
            continue
        shards = [[0.0, []] for _ in range(groups)]
        for file in sorted(files, key=lambda item: seconds[item], reverse=True):
            shard = min(shards, key=lambda item: item[0])
            shard[0] += seconds[file]
            shard[1].append(file)
        planned.extend(
            (estimate, f"{name}-{index}", sorted(group)) for index, (estimate, group) in enumerate(shards, 1)
        )
    planned.sort(key=lambda item: item[0], reverse=True)
    return {name: targets for _, name, targets in planned}


def record_timings(snapshots: list[Path]) -> None:
    timings = load_timings()
    for snapshot in snapshots:
        data = read_snapshot(snapshot)
        if data is not None:
            timings.update(data.get("files") or {})
    path = timings_path()
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(timings, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as error:
        print(f"Could not save test timings: {error}", file=sys.stderr, flush=True)


def describe(targets: list[Path]) -> str:
    if len(targets) == 1:
        return str(targets[0].relative_to(ROOT))
    return f"{targets[0].parent.relative_to(ROOT)} ({len(targets)} files)"


def run(selected, workers):
    selected = {name: targets if isinstance(targets, list) else [targets] for name, targets in selected.items()}
    CACHE.mkdir(exist_ok=True)
    run_dir = CACHE / "parallel-runs" / uuid.uuid4().hex
    run_dir.mkdir(parents=True)
    temp_root = Path(tempfile.mkdtemp(prefix="e-"))
    started = time.monotonic()
    sources = [
        str(path / "src")
        for folder in ("packages", "libs")
        for path in sorted((ROOT / folder).iterdir())
        if (path / "src").is_dir()
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(sources + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    states = {
        name: {
            "name": name, "path": describe(targets), "status": "waiting",
            "snapshot": run_dir / f"{name}.js", "log": run_dir / f"{name}.log",
            "temp": temp_root / str(index),
            "process": None, "result": None, "error": None,
        }
        for index, (name, targets) in enumerate(selected.items())
    }

    def publish(finished=False):
        groups = []
        recent = []
        slowest = []
        counts = {"passed": 0, "failed": 0, "skipped": 0}
        failures = []
        totals = []
        for state in states.values():
            snapshot = read_snapshot(state["snapshot"])
            group = {
                "name": state["name"], "status": state["status"], "path": state["path"],
                "log": str(state["log"]), "error": state["error"],
                "total": None, "passed": 0, "failed": 0, "skipped": 0,
                "current": None, "currentStarted": None, "updated": None, "elapsed": 0,
            }
            if snapshot is not None:
                for key in ("total", "passed", "failed", "skipped", "current",
                            "currentStarted", "updated", "elapsed"):
                    group[key] = snapshot.get(key, group[key])
                for issue in snapshot.get("failures", []):
                    failures.append({**issue, "area": state["name"], "number": None})
                recent.extend({**item, "area": state["name"]} for item in snapshot.get("recent", []))
                slowest.extend({**item, "area": state["name"]} for item in snapshot.get("slowest", []))
            for key in counts:
                counts[key] += group[key]
            totals.append(group["total"])
            groups.append(group)
        total = sum(totals) if all(value is not None for value in totals) else None
        active = next((group["current"] for group in groups if group["current"]), None)
        exit_code = None if not finished else int(any(state["status"] != "passed" for state in states.values()))
        write_snapshot(DASHBOARD, {
            "total": total, **counts, "current": active, "exitCode": exit_code,
            "elapsed": time.monotonic() - started, "updated": time.time(), "failures": failures,
            "areas": groups, "slowest": sorted(slowest, key=lambda item: item["seconds"], reverse=True)[:10],
            "recent": sorted(recent, key=lambda item: item["finished"], reverse=True)[:10],
        })

    try:
        publish()
        while any(state["status"] in ("waiting", "running") for state in states.values()):
            active = sum(state["status"] == "running" for state in states.values())
            for name, state in states.items():
                if state["status"] != "waiting" or active >= workers:
                    continue
                command = [
                    sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    f"--basetemp={state['temp']}",
                    f"--dashboard-output={state['snapshot']}", *map(str, selected[name]),
                ]
                try:
                    with state["log"].open("w", encoding="utf-8") as log:
                        state["process"] = subprocess.Popen(
                            command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                        )
                except OSError as error:
                    state["status"] = "failed"
                    state["error"] = str(error)
                    print(f"Could not start {name}: {error}", file=sys.stderr, flush=True)
                    continue
                state["status"] = "running"
                active += 1
                print(f"Started {name}", flush=True)
            for name, state in states.items():
                if state["status"] != "running":
                    continue
                result = state["process"].poll()
                if result is not None:
                    state["result"] = result
                    snapshot = read_snapshot(state["snapshot"])
                    if result == 0 and (snapshot is None or snapshot.get("exitCode") != 0):
                        state["error"] = "The worker did not publish its completed dashboard results."
                    state["status"] = "passed" if result == 0 and state["error"] is None else "failed"
                    print(f"{name}: {state['status']} (exit {result}); log: {state['log']}",
                          flush=True)
            publish()
            time.sleep(0.25)
        publish(finished=True)
        return int(any(state["status"] != "passed" for state in states.values()))
    except BaseException:
        for state in states.values():
            process = state["process"]
            if process is not None and process.poll() is None:
                process.terminate()
        for state in states.values():
            process = state["process"]
            if process is not None:
                process.wait()
            if state["status"] in ("running", "waiting"):
                state["status"] = "failed"
                state["error"] = "Run interrupted."
        publish(finished=True)
        raise
    finally:
        record_timings([state["snapshot"] for state in states.values()])
        shutil.rmtree(temp_root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=6, help="maximum concurrent areas (default: 6)")
    parser.add_argument("--area", action="append", help="run this package area; may be supplied more than once")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    available = areas()
    if args.area:
        unknown = set(args.area) - available.keys()
        if unknown:
            parser.error(f"unknown areas: {', '.join(sorted(unknown))}; available: {', '.join(available)}")
        selected = {name: available[name] for name in dict.fromkeys(args.area)}
    else:
        selected = available
    print(f"Dashboard: {(ROOT / 'tests' / 'progress.html').as_uri()}", flush=True)
    return run(plan(selected, load_timings()), args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
