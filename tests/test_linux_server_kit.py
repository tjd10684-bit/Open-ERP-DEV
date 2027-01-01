"""The Linux server install kit (packaging/linux) must match the code it installs.

server-requirements.txt installs exactly the suite packages the API needs, none of the desktop's,
and server-constraints.txt locks every package downloaded from PyPI (including the Linux-only
ones and setuptools, which packages the suite's own folders) to the version the tests run with.
The systemd units must run commands that exist, with settings api.env.example defines, and every
kit file must have Linux line endings. The certificate script must make a certificate that
desktops accept for the server's address only, from a shop CA that cannot vouch for public
addresses or websites, and print the connection code new PCs use to find and trust the server.
"""

import codecs
import functools
import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import os
import re
import runpy
import secrets
import shlex
import shutil
import ssl
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from erp_api.connection_code import ConnectionCode, parse_connection_code

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / "packaging" / "linux"
VENV_PYTHON = "/opt/open-erp/venv/bin/python"
DESKTOP = {"master-front-end", "open-erp-qt"}
SETUP = "open-erp-server-setup"
# The shop server: Ubuntu Server 24.04 (Python 3.12.3) on x86-64.
LINUX = {
    **default_environment(),
    "os_name": "posix", "sys_platform": "linux", "platform_system": "Linux", "platform_machine": "x86_64",
    "implementation_name": "cpython", "platform_python_implementation": "CPython",
    "python_version": "3.12", "python_full_version": "3.12.3",
}


@functools.cache
def suite_projects():
    spec = importlib.util.spec_from_file_location("generate_notices", REPO / "packaging" / "generate_notices.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.suite_projects(REPO)


def server_needs(environment, root="open-erp-api"):
    """Canonical names of every distribution ``root`` needs on a computer with this marker environment.

    The same walk as packaging/generate_notices.py, for any platform. A package that is not installed
    here (a Linux-only one, seen from Windows) adds no dependencies of its own.
    """
    projects = suite_projects()
    queue = [(root, {""})]
    expanded = {}
    while queue:
        dependency, extras = queue.pop()
        requirement = Requirement(dependency)
        name = canonicalize_name(requirement.name)
        if requirement.marker is not None and not any(
            requirement.marker.evaluate({**environment, "extra": extra}) for extra in extras
        ):
            continue
        new = ({""} | requirement.extras) - expanded.get(name, set())
        if not new:
            continue
        expanded.setdefault(name, set()).update(new)
        if name in projects:
            project = tomllib.loads(projects[name].read_text(encoding="utf-8"))["project"]
            children = list(project.get("dependencies", [])) if "" in new else []
            for extra in new - {""}:
                children += project.get("optional-dependencies", {}).get(extra, [])
            queue += [(child, {""}) for child in children]
        else:
            try:
                requires = metadata.distribution(name).requires or []
            except metadata.PackageNotFoundError:
                requires = []
            queue += [(child, new) for child in requires]
    return set(expanded)


@functools.cache
def needed(root="open-erp-api"):
    # This computer's platform too, so the same files also install a Windows test copy.
    return server_needs(LINUX, root) | server_needs(default_environment(), root)


def kit_lines(name):
    lines = (KIT / name).read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.strip() and not line.startswith("#")]


def test_requirements_install_the_api_and_none_of_the_desktop():
    lines = kit_lines("server-requirements.txt")
    assert lines[0] == "-c server-constraints.txt"
    assert all(line.startswith("-e ./") for line in lines[1:]), lines
    assert not needed() & DESKTOP, "The server must not need the desktop app."
    projects = suite_projects()
    listed = {(REPO / line.removeprefix("-e ")).resolve() for line in lines[1:]}
    assert listed == {projects[name].parent.resolve() for name in needed() if name in projects}


def test_setup_screens_install_on_their_own():
    # open-erp-setup.py installs these into their own environment, so the setup still starts
    # when the server's environment is broken: they must not need any other suite package.
    lines = kit_lines("setup-requirements.txt")
    assert lines == ["-c setup-constraints.txt", "-e ./packages/server-setup"]
    assert needed(SETUP) & suite_projects().keys() == {SETUP}


@pytest.mark.parametrize(("constraints", "root"), [
    ("server-constraints.txt", "open-erp-api"), ("setup-constraints.txt", SETUP),
])
def test_constraints_lock_every_download_at_the_tested_version(constraints, root):
    pins = {}
    for line in kit_lines(constraints):
        requirement = Requirement(line)
        specifiers = list(requirement.specifier)
        assert len(specifiers) == 1 and specifiers[0].operator == "==" and requirement.marker is None, line
        pins[canonicalize_name(requirement.name)] = specifiers[0].version
    projects = suite_projects()
    # The tools that package the suite's own folders: installed first, then used with --no-build-isolation.
    build_tools = {}
    for name in needed(root) & projects.keys():
        for tool in tomllib.loads(projects[name].read_text(encoding="utf-8"))["build-system"]["requires"]:
            requirement = Requirement(tool)
            build_tools.setdefault(canonicalize_name(requirement.name), []).append((name, requirement.specifier))
    downloads = (needed(root) - projects.keys()) | build_tools.keys()
    assert sorted(downloads - pins.keys()) == [], f"Pin these in {constraints}."
    for tool, wanted in build_tools.items():
        for project, specifier in wanted:
            assert specifier.contains(pins[tool]), f"{project} needs {tool}{specifier}; the pin is {pins[tool]}."
    for name, version in pins.items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue  # Only used on another platform; pip chose its version there (see the file).
        assert name in downloads, f"The server no longer needs {name}; remove its pin."
        assert installed == version, f"The tests run with {name} {installed}; pin that version."


def test_kit_files_have_linux_line_endings():
    # bash and systemd would read a Windows line ending as part of a command or value.
    for path in sorted(KIT.iterdir()):
        data = path.read_bytes()
        assert b"\r" not in data and data.endswith(b"\n") and not data.startswith(codecs.BOM_UTF8), path.name


@pytest.fixture
def bootstrap(tmp_path):
    """open-erp-setup.py, with a copy of the files that define the setup's environment."""
    module = runpy.run_path(str(KIT / "open-erp-setup.py"))
    code = tmp_path / "code"
    for name in module["DEFINED_BY"]:
        (code / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / name, code / name)
    ran = []

    def run(command, cwd=None, **options):
        ran.append((command, cwd))
        if command[1:3] == ["-m", "venv"]:
            (tmp_path / "venv" / "bin").mkdir(parents=True, exist_ok=True)
            (tmp_path / "venv" / "bin" / "python").touch()
        return subprocess.CompletedProcess(command, 0)

    return module, code, tmp_path / "venv", run, ran


def test_bootstrap_builds_the_setup_environment_only_when_its_files_change(bootstrap):
    module, code, venv, run, ran = bootstrap
    assert module["build"](code, venv, run, "python3") is None
    pip = str(venv / "bin" / "pip")
    assert ran == [
        (["python3", "-m", "venv", "--clear", str(venv)], code),
        ([pip, "install", "--quiet", "-c", "packaging/linux/setup-constraints.txt", "setuptools"], code),
        ([pip, "install", "--quiet", "--no-build-isolation", "-r", "packaging/linux/setup-requirements.txt"], code),
    ]
    ran.clear()
    assert module["build"](code, venv, run, "python3") is None
    assert ran == []
    with (code / "packaging/linux/setup-constraints.txt").open("a") as file:
        file.write("# A new release.\n")
    assert module["build"](code, venv, run, "python3") is None
    assert len(ran) == 3


def test_bootstrap_explains_how_to_get_the_venv_tool(bootstrap):
    module, code, venv, run, ran = bootstrap
    failed = lambda command, cwd: subprocess.CompletedProcess(command, 1)
    assert module["build"](code, venv, failed, "python3") == module["NO_VENV"]
    assert not (venv / "open-erp-setup.stamp").exists()


def test_bootstrap_launcher_reopens_the_setup(bootstrap, tmp_path):
    module, *_ = bootstrap
    launcher = tmp_path / "open-erp-setup"
    script = "/opt/open-erp/code/packaging/linux/open-erp-setup.py"
    module["install_launcher"](script, launcher)
    lines = launcher.read_text().splitlines()
    assert lines[0] == "#!/bin/sh" and lines[-1] == f'exec /usr/bin/python3 {script} "$@"'


@pytest.mark.skipif(sys.platform == "linux", reason="Checks the refusal on other systems.")
def test_bootstrap_only_runs_on_linux(bootstrap):
    module, code, venv, run, ran = bootstrap
    assert "only runs there" in module["main"]([], code, venv, run=run)
    assert ran == []


def test_bootstrap_keeps_the_screens_running_in_tmux_and_rejoins_them(bootstrap, tmp_path, monkeypatch, capsys):
    module, code, venv, run, ran = bootstrap
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    tmux, screens_open, opened = "/usr/bin/tmux", [], []

    def run_with_tmux(command, cwd=None, **options):
        if "has-session" in command:
            return subprocess.CompletedProcess(command, 0 if screens_open else 1)
        return run(command, cwd)

    def start(which=lambda name: tmux):
        # The checkout the script is in; only the setup's own environment is pretend.
        return module["main"](["install"], REPO, venv, tmp_path / "launcher", run=run_with_tmux,
                              execv=lambda path, args: opened.append(args), which=which)

    python = str(venv / "bin" / "python")
    assert start() is None and len(ran) == 3
    *options, shell = opened[-1]
    assert options == [tmux, "-u", "-L", "open-erp-setup", "-f", str(KIT / "setup-tmux.conf"),
                       "new-session", "-A", "-s", "setup", "-e", "OPEN_ERP_SETUP_TMUX=1"]
    assert shell.startswith(shlex.join([python, "-m", "open_erp_setup", "install"]) + " || ")

    # After a dropped connection: join the open screens without rebuilding the environment they use.
    screens_open.append(True)
    ran.clear()
    (venv / "open-erp-setup.stamp").unlink()
    assert start() is None and ran == []
    assert opened[-1] == [tmux, "-u", "-L", "open-erp-setup", "attach-session", "-t", "setup"]

    screens_open.clear()
    assert start(which=lambda name: None) is None
    assert opened[-1] == [python, "-m", "open_erp_setup", "install"]
    assert "sudo apt install -y tmux" in capsys.readouterr().out


def example_settings():
    settings = {}
    for line in kit_lines("api.env.example"):
        assert re.fullmatch(r"[A-Z][A-Z0-9_]*=[^\s\"'#]+", line), f"Write settings as NAME=value: {line}"
        name, value = line.split("=", 1)
        settings[name] = value
    return settings


def exec_start(unit, settings):
    line = next(line for line in (KIT / unit).read_text(encoding="utf-8").splitlines() if line.startswith("ExecStart="))
    return shlex.split(re.sub(r"\$\{(\w+)\}", lambda match: settings[match.group(1)], line.removeprefix("ExecStart=")))


def test_services_run_commands_that_exist_with_the_example_settings():
    from uvicorn.importer import import_from_string
    from uvicorn.main import main as uvicorn_command

    from erp_api.server_pilot import create_pilot_app

    settings = example_settings()
    units = ("open-erp-api.service", "open-erp-backup.service")
    used = {name for unit in units for name in re.findall(r"\$\{(\w+)\}", (KIT / unit).read_text(encoding="utf-8"))}
    assert sorted(used - settings.keys()) == [], "Define these in api.env.example."
    source = "\n".join(
        path.read_text(encoding="utf-8-sig") for folder in ("libs", "packages") for path in REPO.glob(f"{folder}/*/src/**/*.py")
    )
    assert sorted(name for name in settings if name not in used and name not in source) == [], "Nothing reads these."

    api = exec_start("open-erp-api.service", settings)
    assert api[:3] == [VENV_PYTHON, "-m", "uvicorn"]
    options = uvicorn_command.make_context("uvicorn", api[3:]).params
    assert import_from_string(options["app"]) is create_pilot_app
    assert options["factory"] and not options["proxy_headers"]

    backup = exec_start("open-erp-backup.service", settings)
    assert backup[:4] == [VENV_PYTHON, "-m", "qms_common.postgresql_backup", "--connection"]
    help_text = subprocess.run(
        [sys.executable, "-m", backup[2], "--help"], capture_output=True, text=True, timeout=120,
    ).stdout
    assert "--connection" in help_text


def find_bash():
    if os.name == "nt":
        # Git for Windows' bash. System32's bash.exe is WSL, which reads Windows paths differently.
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        return str(git_bash) if git_bash.is_file() else None
    return shutil.which("bash")


@pytest.fixture
def offsite(tmp_path, monkeypatch):
    local = tmp_path / "local"
    local.mkdir()
    for name, value in (("RESTIC_PASSWORD_FILE", secrets.token_hex()),
                        ("OPEN_ERP_OFFSITE_PASSWORD_FILE", secrets.token_hex()),
                        ("RCLONE_CONFIG", "[fixture]\ntype = local\n")):
        path = tmp_path / name
        path.write_text(value, encoding="utf-8")
        path.chmod(0o600)
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("RESTIC_REPOSITORY", str(local))
    monkeypatch.setenv("OPEN_ERP_OFFSITE_REPOSITORY", "rclone:fixture:secondary")
    monkeypatch.chdir(tmp_path)
    return runpy.run_path(str(KIT / "copy-verified.py")), local, uuid4()


def test_offsite_allows_only_the_services_own_systemd_password_acls(offsite, monkeypatch, tmp_path):
    job, _, _ = offsite
    folder = Path("/run/credentials/open-erp-offsite.service")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(folder))
    check = job["check_private_mode"]
    key = folder / "local-key"
    check("RESTIC_PASSWORD_FILE", key, mode=0o440, uid=0)
    check("OPEN_ERP_OFFSITE_PASSWORD_FILE", folder / "remote-key", mode=0o440, uid=0)
    for name, path, mode, uid in (
        ("RESTIC_PASSWORD_FILE", key, 0o444, 0),
        ("RESTIC_PASSWORD_FILE", key, 0o440, 1000),
        ("RESTIC_PASSWORD_FILE", folder.parent / "another.service" / "local-key", 0o440, 0),
        ("RCLONE_CONFIG", key, 0o440, 0),
    ):
        with pytest.raises(job["TransferError"], match="group and other"):
            check(name, path, mode=mode, uid=uid)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    with pytest.raises(job["TransferError"], match="group and other"):
        check("RESTIC_PASSWORD_FILE", tmp_path / "local-key", mode=0o440, uid=0)


def test_offsite_requires_an_independent_password(offsite):
    job, local, workspace = offsite
    (local / "config").touch()
    key = Path(os.environ["RESTIC_PASSWORD_FILE"]).read_bytes()
    Path(os.environ["OPEN_ERP_OFFSITE_PASSWORD_FILE"]).write_bytes(key + b"\n")
    with pytest.raises(job["TransferError"], match="independent"):
        job["copy_verified"](workspace)


def test_offsite_rejects_mismatched_or_disabled_monitor_before_accessing_repositories(offsite, monkeypatch):
    job, _, workspace = offsite
    monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", str(uuid4()))
    with pytest.raises(job["TransferError"], match="monitored workspace"):
        job["copy_verified"](workspace)
    monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", str(workspace))
    monkeypatch.setenv("OPEN_ERP_MONITOR_OFFSITE", "0")
    with pytest.raises(job["TransferError"], match="not enabled"):
        job["copy_verified"](workspace)


@pytest.mark.parametrize("destination,instance", [("local", "backup"), ("offsite", "offsite")])
def test_retry_watcher_and_completion_hooks_match_the_api(tmp_path, monkeypatch, destination, instance):
    from erp_api import backup_status

    watcher = dict(line.replace("%i", instance).split("=", 1)
                   for line in kit_lines("open-erp-retry@.path") if "=" in line)
    service = watcher["Unit"]
    assert (KIT / service).is_file()
    name = service.removesuffix(".service")
    signals, records = tmp_path / "run", tmp_path / "state"
    signals.mkdir()
    records.mkdir()
    assert watcher["PathExists"].startswith(backup_status._REQUESTS.as_posix() + "/")
    monkeypatch.setattr(backup_status, "_REQUESTS", signals)
    monkeypatch.setattr(backup_status, "_RECORDS", records)
    workspace = str(uuid4())
    folder = f"/etc/systemd/system/{service}.d"
    monkeypatch.setattr(backup_status, "unit_properties", lambda unit: {
        "LoadState": "loaded", "ActiveState": "inactive" if unit == service else "active", "Unit": service,
        "DropInPaths": f"{folder}/backup-status.conf {folder}/workspace-backup.conf",
    })

    def state():
        return backup_status._job(workspace, destination, datetime.now().astimezone() - timedelta(days=1)).state

    # Render the installed hook paths against temporary folders, never the machine's /run or /var.
    def hook(phase):
        line = next(line for line in kit_lines("backup-status.conf") if line.startswith(phase + "=")
                    and ("/touch " in line or "/rm " in line))
        target = line.split()[-1].replace("%p", name).replace("${OPEN_ERP_MONITOR_WORKSPACE}", workspace)
        if phase == "ExecStopPost":
            assert target == watcher["PathExists"]
            (signals / Path(target).name).unlink()
        else:
            (records / target.removeprefix("${STATE_DIRECTORY}/")).touch()

    assert state() == "missed"
    backup_status.queue(destination)
    assert state() == "queued"
    with pytest.raises(FileExistsError):
        backup_status.queue(destination)
    hook("ExecStartPre")
    hook("ExecStopPost")  # Interrupted before the success hook.
    assert state() == "failed"
    backup_status.queue(destination)
    hook("ExecStartPre")
    hook("ExecStartPost")
    hook("ExecStopPost")
    assert state() == "verified"


@pytest.mark.parametrize("failure", ["unavailable", "copy", "different", "check"])
def test_offsite_fails_closed_without_changing_local_history(offsite, monkeypatch, failure):
    job, local, workspace = offsite
    (local / "config").touch()
    scope = f"open-erp-{workspace}"
    point = dict(id="a" * 64, original="b" * 64, tree="c" * 64, time="2026-12-29T02:30:00Z", hostname=scope, tags=[scope])
    copied = False

    def run(args, **kwargs):
        nonlocal copied
        local_read = args[args.index("--repo") + 1] == str(local)
        assert not {"init", "forget", "prune", "unlock"} & set(args)
        if local_read:
            assert "snapshots" in args
            data = [point]
        elif failure == "unavailable" or failure in args:
            return subprocess.CompletedProcess(args, 1, stderr="private authorization details")
        elif "copy" in args:
            assert args[-1] == point["id"]
            copied = True
            data = []
        else:
            tree = "d" * 64 if failure == "different" else point["tree"]
            data = [dict(point, id="e" * 64, tree=tree)] if copied else []
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(data))

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(job["TransferError"], match="different" if failure == "different" else "failed") as exc:
        job["copy_verified"](workspace)
    assert "private authorization details" not in str(exc.value)
    assert copied == (failure in {"different", "check"})


@pytest.mark.skipif(not all(os.environ.get(k) for k in ("OPEN_ERP_TEST_RESTIC", "OPEN_ERP_TEST_RCLONE")),
                    reason="Set OPEN_ERP_TEST_RESTIC and OPEN_ERP_TEST_RCLONE for a local-only transfer test.")
def test_restic_rclone_offsite_round_trip_excludes_pending_and_other_workspaces(offsite, monkeypatch, tmp_path):
    job, local, workspace = offsite
    monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", str(workspace))
    monkeypatch.setenv("OPEN_ERP_MONITOR_OFFSITE", "1")
    restic = os.environ["OPEN_ERP_TEST_RESTIC"]
    monkeypatch.setenv("OPEN_ERP_RESTIC", restic)
    monkeypatch.setenv("PATH", str(Path(os.environ["OPEN_ERP_TEST_RCLONE"]).parent) + os.pathsep + os.environ["PATH"])
    target = os.environ["OPEN_ERP_OFFSITE_REPOSITORY"]
    password = os.environ["RESTIC_PASSWORD_FILE"]
    remote_key = os.environ["OPEN_ERP_OFFSITE_PASSWORD_FILE"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RESTIC_", "RCLONE_"))}
    env["RCLONE_CONFIG"] = os.environ["RCLONE_CONFIG"]

    def call(repo, key, *args, data=None):
        return subprocess.run(
            [restic, "--no-cache", "--quiet", "--json", "--repo", repo, "--password-file", key, *args],
            input=data, capture_output=True, check=True, env=env, timeout=90,
        ).stdout

    call(local, password, "init")
    call(target, remote_key, "init", "--from-repo", local, "--from-password-file", password, "--copy-chunker-params")
    scope = f"open-erp-{workspace}"
    expected = {}
    for host, data in [(scope, b"revision one"), (scope, b"revision two"), (f"open-erp-{uuid4()}", b"unrelated")]:
        result = call(local, password, "backup", "--stdin", "--host", host, "--tag", host + "-pending",
                      data=data)
        original = json.loads(result)["snapshot_id"]
        call(local, password, "tag", "--set", host, original)
        if host == scope:
            expected[original] = data
    call(local, password, "backup", "--stdin", "--host", scope, "--tag", scope + "-pending", data=b"partial")
    job["copy_verified"](workspace)
    job["copy_verified"](workspace)
    assert len(json.loads(call(local, password, "snapshots"))) == 4
    local.rename(tmp_path / "unavailable")
    points = json.loads(call(target, remote_key, "snapshots"))
    assert len(points) == 2 and {point["original"] for point in points} == set(expected)
    call(target, remote_key, "check", "--read-data")
    for point in points:
        dest = tmp_path / point["id"]
        call(target, remote_key, "restore", point["id"], "--target", dest, "--verify")
        assert (dest / "stdin").read_bytes() == expected[point["original"]]


@pytest.mark.parametrize("initial, failure, commands", [
    ("active", "", ["stop", "start"]),
    ("active", "preflight", []),
    ("active", "capture", ["stop", "start"]),
    ("active", "stop", ["stop", "start"]),
    ("inactive", "", []),
    ("inactive", "capture", []),
    ("activating", "pause", []),
])
def test_workspace_job_resumes_only_the_api_it_stopped(tmp_path, initial, failure, commands):
    bash = find_bash()
    if not bash:
        pytest.skip("The API pause helper needs bash.")
    (tmp_path / "state").write_text(initial)
    script = r"""
    systemctl() {
        case "$1" in
            show) if [ "$3" = Result ]; then echo success; else cat state; fi ;;
            stop) echo stop >> actions; echo inactive > state; [ "$failure" != stop ] ;;
            start) echo start >> actions; echo active > state ;;
            is-active) [ "$(cat state)" = active ] ;;
            *) exit 2 ;;
        esac
    }
    source "$1" "$2"
    """
    steps = [line.split("=", 1) for line in kit_lines("workspace-backup.conf")
             if line.startswith(("ExecStart=", "ExecStopPost=")) and line != "ExecStart="]
    ran = []
    failed = False
    for phase, command in steps:
        if phase == "ExecStart" and failed:
            continue
        args = shlex.split(command)
        if args[0] == "+/bin/bash":
            result = subprocess.run(
                [bash, "-c", script, "bash", (KIT / Path(args[1]).name).as_posix(), args[2]],
                env=dict(os.environ, RUNTIME_DIRECTORY=tmp_path.as_posix(), failure=failure),
                cwd=tmp_path, capture_output=True, text=True, timeout=15,
            )
            if result.returncode:
                assert failure in ("stop", "pause") and args[2] == "pause", result.stderr
                failed = True
        else:
            action = args[args.index("qms_common.workspace_backup") + 1]
            ran.append((action, (tmp_path / "state").read_text().strip()))
            failed = failure == action
    assert failed == bool(failure)
    assert ran[0] == ("preflight", initial)
    if not failure:
        assert ran[1:] == [("capture", "inactive"), ("verify", initial)]
    else:
        assert "verify" not in dict(ran)
    assert (tmp_path / "state").read_text().strip() == initial
    actions = tmp_path / "actions"
    assert (actions.read_text().splitlines() if actions.exists() else []) == commands


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    """Runs make-certificates.sh against a scratch folder instead of /etc/open-erp."""
    bash = find_bash()
    if bash is None or subprocess.run([bash, "-c", "command -v openssl"], capture_output=True).returncode:
        pytest.skip("The certificate script needs bash and openssl.")
    folder = tmp_path_factory.mktemp("open-erp-config")
    environment = dict(os.environ, OPEN_ERP_CONFIG_DIR=folder.as_posix())

    def run(script, *arguments):
        return subprocess.run(
            [bash, "-c", 'OPEN_ERP_GROUP=$(id -g) exec bash "$@"', "bash", Path(script).as_posix(), *arguments],
            capture_output=True, text=True, env=environment, timeout=300,
        )

    return folder, run


def rejection(folder, address, name="server"):
    """Why a desktop that trusts the shop CA refuses this certificate for the address, or None if it accepts it."""
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(folder / "tls" / f"{name}.pem", folder / "tls" / f"{name}-key.pem")
    client_context = ssl.create_default_context(cafile=str(folder / "tls" / "shop-ca.crt"))
    client_context.verify_flags |= ssl.VERIFY_X509_STRICT
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(to_client, to_server, server_hostname=address)
    server = server_context.wrap_bio(to_server, to_client, server_side=True)
    for _ in range(5):
        try:
            client.do_handshake()
            return None
        except ssl.SSLWantReadError:
            pass
        except ssl.SSLCertVerificationError as error:
            return error.verify_message
        try:
            server.do_handshake()
        except ssl.SSLWantReadError:
            pass
    raise AssertionError("The TLS handshake did not finish.")


def test_certificate_script_makes_a_certificate_desktops_accept_only_for_its_address(certificates):
    folder, run = certificates
    script = KIT / "make-certificates.sh"
    refused = run(script, "8.8.8.8")
    assert refused.returncode == 1 and "not a private network address" in refused.stderr
    first = run(script, "192.168.001.050")
    assert first.returncode == 0, first.stderr
    assert rejection(folder, "192.168.1.50") is None
    assert "mismatch" in rejection(folder, "192.168.1.51")
    shop_ca = (folder / "tls" / "shop-ca.crt").read_bytes()
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(shop_ca.decode("ascii"))).hexdigest()
    assert printed_code(first.stdout) == ConnectionCode("https://192.168.1.50:8443", fingerprint)

    (folder / "api.env").write_text("OPEN_ERP_PORT=9443\n", encoding="utf-8", newline="\n")
    second = run(script, "10.0.0.7")
    assert second.returncode == 0, second.stderr
    assert (folder / "tls" / "shop-ca.crt").read_bytes() == shop_ca, "A new address must not need a new CA on every PC."
    assert rejection(folder, "10.0.0.7") is None
    assert "mismatch" in rejection(folder, "192.168.1.50")
    assert printed_code(second.stdout) == ConnectionCode("https://10.0.0.7:9443", fingerprint)


def printed_code(output):
    found = re.findall(r"open-erp://\S+", output)
    assert len(found) == 1, output
    return parse_connection_code(found[0])


# A certificate valid in every way but its name: only the shop CA's name constraints can refuse it.
ROGUE = """\
set -e
cd "$OPEN_ERP_CONFIG_DIR"
printf '[req]\\ndistinguished_name = s\\nprompt = no\\n[s]\\nCN = rogue\\n[x]\\nsubjectAltName = %s\\n' "$1" > rogue.cnf
cat >> rogue.cnf <<EOF
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
EOF
openssl req -new -newkey rsa:2048 -noenc -config rogue.cnf -keyout tls/rogue-key.pem -out rogue.csr 2>/dev/null
openssl x509 -req -days 30 -in rogue.csr -CA ca/shop-ca.crt -CAkey ca/shop-ca-key.pem -CAserial ca/shop-ca.srl \\
    -extfile rogue.cnf -extensions x -out tls/rogue.pem 2>/dev/null
"""


@pytest.mark.parametrize(("alternative_name", "address"), [("IP:8.8.8.8", "8.8.8.8"), ("DNS:example.com", "example.com")])
def test_the_shop_ca_cannot_vouch_for_public_addresses_or_websites(certificates, alternative_name, address):
    folder, run = certificates
    if not (folder / "ca" / "shop-ca-key.pem").is_file():
        assert run(KIT / "make-certificates.sh", "192.168.1.50").returncode == 0
    script = folder / "rogue.sh"
    script.write_text(ROGUE, encoding="utf-8", newline="\n")
    # As if someone stole the CA's key and signed a certificate of their own.
    made = run(script, alternative_name)
    assert made.returncode == 0, made.stderr
    assert rejection(folder, address, "rogue") == "permitted subtree violation"
