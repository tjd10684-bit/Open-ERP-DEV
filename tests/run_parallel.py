"""Run package test areas in separate pytest processes and publish dashboard progress."""

from __future__ import annotations

import argparse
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


def run(selected, workers):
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
            "name": name, "path": str(path.relative_to(ROOT)), "status": "waiting",
            "snapshot": run_dir / f"{name}.js", "log": run_dir / f"{name}.log",
            "temp": temp_root / str(index),
            "process": None, "result": None, "error": None,
        }
        for index, (name, path) in enumerate(selected.items())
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
                    f"--dashboard-output={state['snapshot']}", str(selected[name]),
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
        shutil.rmtree(temp_root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4, help="maximum concurrent areas (default: 4)")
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
    return run(selected, args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
