"""A pretend server for practice runs (``open-erp-setup --demo``), tests and screenshots.

It answers the same commands as a real Ubuntu server and remembers what each step changed,
so the whole install can be walked through on any computer without touching anything.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable

from . import steps
from .system import Command, Result, System

ZONES = ("America/Chicago", "America/Denver", "America/Los_Angeles", "America/New_York", "Etc/UTC",
         "Europe/London", "UTC")
CONNECTION_ID = "postgresql:6f1c0d9e2b7a4c1f"
UPDATES = ("linux-image-6.11.0-29-generic", "openssh-server", "python3.12", "libssl3t64", "systemd",
           "snapd", "curl", "tzdata", "ubuntu-pro-client", "vim-common", "git-man", "libc6")
PARTS = ("fastapi", "uvicorn", "SQLAlchemy", "psycopg", "pydantic", "starlette", "cryptography",
         "prometheus-client")
LOCKED = ("E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 2211 (unattended-upgr)",
          "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend), is another process using it?")


def _fresh() -> dict:
    return {
        "zone": "Etc/UTC", "minimized": False, "updates": len(UPDATES), "reboot": False,
        "script": False, "source": False, "cluster": "", "tools": set(),
        "account": False, "home": False, "role": False, "owner": "", "folders": False, "settings": False,
        "member": False, "venv": False, "parts": False, "connection": False,
        "service": "", "timer": "", "firewall": None,
    }


def _finished() -> dict:
    state = _fresh()
    state.update(
        zone="America/Chicago", updates=0, script=True, source=True, cluster="online",
        tools={"python3-venv", "git"}, account=True, home=True, role=True, owner="openerp", folders=True,
        settings=True, member=True, venv=True, parts=True, connection=True, service="active",
        timer="active", firewall=True,
    )
    return state


class DemoSystem(System):
    def __init__(self, *, finished: bool = False, fail: str | None = None, delay: float = 0.03,
                 release: str = "v0.6.1", seed: int = 7) -> None:
        self.state = _finished() if finished else _fresh()
        self.fail = fail
        self.delay = delay
        self.tag = release
        self.sudo_user = "you"
        self.logged: list[str] = []
        self.ran: list[Command] = []
        self._random = random.Random(seed)
        self._ticks = [0, 0]
        self._samples = 0

    # Looking -----------------------------------------------------------------------------

    def run(self, cmd: Command, timeout: float = 120) -> Result:
        s = self.state
        match cmd.argv:
            case ("dpkg-query", "-W", _, *names):
                have = {"ubuntu-server"} if not s["minimized"] else set()
                have |= s["tools"]
                lines = [f"{name} install ok installed" for name in names if name in have]
                return Result(0 if len(lines) == len(names) else 1, "\n".join(lines))
            case ("timedatectl", "show", *_):
                return Result(0, s["zone"] + "\n")
            case ("timedatectl", "list-timezones"):
                return Result(0, "\n".join(ZONES))
            case ("apt-get", "-s", *_):
                return Result(0, "".join(f"Inst {name} [1] (2 Ubuntu:24.04/noble-updates)\n"
                                         for name in UPDATES[:s["updates"]]))
            case ("pg_lsclusters", "--no-header"):
                if not s["script"]:
                    return Result(127, "pg_lsclusters: not installed")
                return Result(0, self._cluster_line())
            case ("getent", "passwd", "openerp"):
                return Result(0, "openerp:x:110:112::/var/lib/open-erp:/usr/sbin/nologin\n") if s["account"] \
                    else Result(2, "")
            case ("stat", "-c", _, *paths):
                return Result(0, "".join(self._stat(path) + "\n" for path in paths))
            case ("sudo", "-u", "postgres", "psql", "-XtAc", query):
                if "pg_roles" in query:
                    return Result(0, "1\n" if s["role"] else "")
                return Result(0, s["owner"] + "\n" if s["owner"] else "")
            case ("id", "-nG", user):
                return Result(0, f"{user} adm cdrom sudo" + (" openerp" if s["member"] else "") + "\n")
            case ("git", "-C", _, "describe", *_):
                return Result(0, self.tag + "\n") if self.tag else Result(128, "fatal: no tag exactly matches")
            case ("git", "-C", _, "status", "--porcelain"):
                return Result(0, "")
            case (pip, "check") if pip.endswith("/bin/pip"):
                return Result(0 if s["parts"] else 1, "No broken requirements found.\n" if s["parts"] else "")
            case (python, "-c", "import erp_api"):
                return Result(0 if s["parts"] else 1, "")
            case ("sudo", "-u", "openerp", "-H", _, "-m", "erp_api.server_database", "show"):
                if not s["connection"]:
                    return Result(0, "No database connections saved.\n")
                return Result(0, f"* open_erp on /var/run/postgresql:5432 as openerp (peer sign-in) - {CONNECTION_ID}\n")
            case ("systemctl", "show", "-p", "LoadState", "--value", unit):
                return Result(0, ("loaded" if self._unit(unit) else "not-found") + "\n")
            case ("systemctl", "is-active", unit):
                state = self._unit(unit) or "inactive"
                return Result(0 if state == "active" else 3, state + "\n")
            case ("ufw", "status"):
                if s["firewall"] is None:
                    return Result(1, "ERROR: You need to be root to run this script")
                return Result(0, "Status: active\n" if s["firewall"] else "Status: inactive\n")
        return Result(127, f"{cmd.argv[0]}: not known to the practice server")

    def _cluster_line(self) -> str:
        if not self.state["cluster"]:
            return ""
        return (f"17  main    5432 {self.state['cluster']} postgres /var/lib/postgresql/17/main "
                "/var/log/postgresql/postgresql-17-main.log\n")

    def _stat(self, path: str) -> str:
        s = self.state
        if path == steps.HOME:
            return "openerp:openerp 750" if s["home"] else "openerp:openerp 755"
        if path in steps.FOLDERS:
            return "openerp:openerp 750" if s["folders"] else f"stat: cannot statx '{path}': No such file or directory"
        return "root:root 755"

    def _unit(self, unit: str) -> str:
        return self.state["service"] if unit == "open-erp-api" else self.state["timer"]

    def read(self, path: str) -> str | None:
        if path == "/etc/os-release":
            return ('PRETTY_NAME="Ubuntu 24.04.3 LTS"\nNAME="Ubuntu"\nVERSION_ID="24.04"\n'
                    'VERSION="24.04.3 LTS (Noble Numbat)"\nID=ubuntu\n')
        if path == "/proc/stat":
            return self._proc_stat()
        if path == "/proc/meminfo":
            used = 3.2 + 0.4 * math.sin(self._samples / 9)
            return f"MemTotal:       32768000 kB\nMemFree:        20000000 kB\nMemAvailable:   {int((32 - used) * 1024000)} kB\n"
        if path == "/proc/uptime":
            return f"{3 * 86400 + 4 * 3600 + 17 * 60 + self._samples * 2}.52 1234.00\n"
        if path == "/proc/loadavg":
            return "0.42 0.37 0.31 1/412 52311\n"
        if path.endswith("/name"):
            return {"hwmon0": "nvme\n", "hwmon1": "k10temp\n"}.get(path.split("/")[-2])
        if path == "/sys/class/hwmon/hwmon1/temp1_input":
            return f"{44000 + int(6000 * self._load())}\n"
        return None

    def _load(self) -> float:
        wave = 0.25 + 0.2 * math.sin(self._samples / 6) + 0.15 * math.sin(self._samples / 2.3)
        return max(0.02, min(0.97, wave + self._random.uniform(-0.08, 0.08)))

    def _proc_stat(self) -> str:
        self._samples += 1
        busy = self._load()
        self._ticks[0] += int(busy * 1600)
        self._ticks[1] += int((1 - busy) * 1600)
        user, idle = self._ticks
        cores = "".join(f"cpu{core} 0 0 0 0 0 0 0 0 0 0\n" for core in range(16))
        return f"cpu  {user} 0 0 {idle} 0 0 0 0 0 0\n{cores}"

    def exists(self, path: str) -> bool:
        s = self.state
        return {
            "/var/run/reboot-required": s["reboot"],
            steps.PGDG_SCRIPT: s["script"],
            steps.PGDG_SOURCE: s["source"],
            "/etc/open-erp": s["settings"],
            f"{steps.CODE}/.git": True,
            steps.SERVER_PYTHON: s["venv"],
        }.get(path, False)

    def list(self, path: str) -> list[str]:
        return ["hwmon0", "hwmon1"] if path == "/sys/class/hwmon" else []

    def disk(self, path: str) -> tuple[int, int]:
        return 983 * 1024 ** 3, 41 * 1024 ** 3

    def hostname(self) -> str:
        return "open-erp"

    def internet(self) -> bool:
        return True

    def log(self, message: str) -> None:
        self.logged.append(message)

    def log_tail(self, lines: int = 300) -> list[str]:
        return self.logged[-lines:]

    # Changing ----------------------------------------------------------------------------

    def stream(self, cmd: Command, on_line: Callable[[str], None]) -> int:
        self.ran.append(cmd)
        self.log(f"$ {cmd.shown()}")

        def say(*lines: str) -> None:
            for line in lines:
                if self.delay:
                    time.sleep(self.delay)
                self.log(line)
                on_line(line)

        if self.fail and self.fail in cmd.shown():
            self.fail = None
            say("Reading package lists...", *LOCKED)
            self.log("(finished with code 100)")
            return 100
        self._change(cmd, say)
        self.log("(finished with code 0)")
        return 0

    def _change(self, cmd: Command, say: Callable[..., None]) -> None:
        s = self.state
        match cmd.argv:
            case ("timedatectl", "set-timezone", zone):
                s["zone"] = zone
            case ("unminimize",):
                say("This system has been minimized by removing packages and content that are",
                    "not required on a system that users do not log into.", "Reinstallation of packages may fail "
                    "due to changes to the system configuration...", "Restoring system documentation... done")
                s["minimized"] = False
            case ("apt-get", "update"):
                say("Hit:1 http://archive.ubuntu.com/ubuntu noble InRelease",
                    "Get:2 http://archive.ubuntu.com/ubuntu noble-updates InRelease [126 kB]",
                    "Get:3 http://security.ubuntu.com/ubuntu noble-security InRelease [126 kB]",
                    "Fetched 2,914 kB in 2s (1,457 kB/s)", "Reading package lists... Done")
            case ("apt-get", "full-upgrade", "-y"):
                say("Reading package lists...", "Building dependency tree...", "Calculating upgrade...",
                    f"{s['updates']} upgraded, 0 newly installed, 0 to remove and 0 not upgraded.")
                for name in UPDATES[:s["updates"]]:
                    say(f"Unpacking {name} ...", f"Setting up {name} ...")
                s["updates"] = 0
                s["reboot"] = True
            case ("systemctl", "reboot"):
                say("The practice server would restart now and close this window.")
                s["reboot"] = False
            case ("apt-get", "install", "-y", "postgresql-common"):
                say("Setting up postgresql-common (257build1.1) ...")
                s["script"] = True
            case (script, "-y") if script == steps.PGDG_SCRIPT:
                say("This script will enable the PostgreSQL APT repository on apt.postgresql.org on",
                    "your system. The distribution codename used will be noble-pgdg.",
                    "Writing /etc/apt/sources.list.d/pgdg.sources ...", "Running apt-get update ...")
                s["source"] = True
            case ("apt-get", "install", "-y", *names):
                for name in names:
                    say(f"Setting up {name} ...")
                if "postgresql-17" in names:
                    say("Creating new PostgreSQL cluster 17/main ...")
                    s["cluster"] = "online"
                s["tools"] |= {name for name in names if name in ("python3-venv", "git")}
            case ("pg_ctlcluster", "17", "main", "start"):
                s["cluster"] = "online"
            case ("pg_lsclusters",):
                say("Ver Cluster Port Status Owner    Data directory              Log file",
                    self._cluster_line().rstrip())
            case ("adduser", "--system", *_):
                say("info: Adding system user `openerp' (UID 110) ...",
                    "info: Creating home directory `/var/lib/open-erp' ...")
                s["account"] = True
            case ("chmod", "750", steps.HOME):
                s["home"] = True
            case ("sudo", "-u", "postgres", "createuser", "openerp"):
                s["role"] = True
            case ("sudo", "-u", "postgres", "createdb", *_):
                s["owner"] = "openerp"
            case ("sudo", "-u", "openerp", "psql", *_):
                say(" current_user", "--------------", " openerp", "(1 row)")
            case ("mkdir", "-p", *_):
                s["settings"] = True
            case ("chmod", "750", *_):
                s["folders"] = True
            case ("adduser", user, "openerp"):
                say(f"info: Adding user `{user}' to group `openerp' ...")
                s["member"] = True
            case ("python3", "-m", "venv", _):
                s["venv"] = True
            case (pip, "install", "-c", *_):
                say("Collecting setuptools==84.2.1", "Successfully installed setuptools-84.2.1")
            case (pip, "install", "--no-build-isolation", *_):
                for name in PARTS:
                    say(f"Collecting {name}")
                say("Building editable for open-erp-api (pyproject.toml) ... done",
                    "Successfully installed open-erp-api " + " ".join(PARTS))
                s["parts"] = True
            case (pip, "check"):
                say("No broken requirements found.")
            case ("sudo", "-u", "openerp", "-H", _, "-m", "erp_api.server_database", "save", *_):
                say("The database is empty. Open ERP starts a new workspace in it when the server first runs.",
                    "Saved. Open ERP commands run by openerp now use open_erp on /var/run/postgresql:5432.",
                    f"Connection ID for scheduled backups: {CONNECTION_ID}")
                s["connection"] = True
            case ("sudo", "-u", "openerp", "-H", _, "-m", "erp_api.server_database", "show"):
                say(self.run(cmd).text)
