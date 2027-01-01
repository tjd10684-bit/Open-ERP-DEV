"""A pretend server for practice runs (``open-erp-setup --demo``), tests and screenshots.

It answers the same commands as a real Ubuntu server and remembers what each step changed,
so the whole install can be walked through on any computer without touching anything.
"""

from __future__ import annotations

import base64
import math
import random
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import steps
from .system import Command, Result, System, command

ZONES = ("America/Chicago", "America/Denver", "America/Los_Angeles", "America/New_York", "Etc/UTC",
         "Europe/London", "UTC")
CONNECTION_ID = "postgresql:6f1c0d9e2b7a4c1f"
ADDRESS = "192.168.1.50"
# What the practice server pretends was copied from a PC into your home folder.
COPIED = ("Shop.sqlite3", "Shop.open-erp-stamp.json", steps.COPY, f"{steps.COPY}/{steps.MARKER}")
TABLES = 212
# The practice shop certificate authority: not a real certificate, only bytes to fingerprint.
CA_BYTES = b"Open ERP practice shop certificate authority"
CA_PEM = f"-----BEGIN CERTIFICATE-----\n{base64.b64encode(CA_BYTES).decode()}\n-----END CERTIFICATE-----\n"
# packaging/linux/api.env.example's settings.
TEMPLATE = {
    "OPEN_ERP_BIND_ADDRESS": "192.168.1.50", "OPEN_ERP_PORT": "8443", "OPEN_ERP_PILOT_HOST": "192.168.1.50",
    "OPEN_ERP_POSTGRES_BACKUP_DIR": "/srv/open-erp/backups", "OPEN_ERP_PG_DUMP": "/usr/lib/postgresql/17/bin/pg_dump",
    "OPEN_ERP_BACKUP_CONNECTION": "paste-the-connection-id-here",
    "OPEN_ERP_CA_CERTIFICATE": "/etc/open-erp/tls/shop-ca.crt", "OPEN_ERP_MONITORING": "prometheus",
}
COMPATIBILITY = '{"api_version":"1","contract":2,"oldest_client_contract":2}'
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
        "copied": set(COPIED), "installed": set(), "tables": 0, "admin": "", "roles": "", "employee": "",
        "role_column": "role_id", "marker": False, "registered": False, "files": {},
        "ca": False, "cert": "", "expiring": False, "env": None, "rules": set(), "units": False, "enabled": False,
        "service": "", "timer": "", "firewall": None,
        "sessions": [], "backups": [], "backup": "", "paired": False, "boot": 1,
    }


def _backup_name(hours_ago: float = 0) -> str:
    made = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return f"open-erp-{made:%Y%m%d-%H%M%S}-{uuid4().hex}.dump"


def _boot_id(number: int) -> str:
    return f"5d0c2a8e-practice-boot-{number}\n"


def _shop(address: str) -> str:
    return ".".join(address.split(".")[:3]) + ".0/24"


def _finished(address: str) -> dict:
    state = _fresh()
    state.update(
        zone="America/Chicago", updates=0, script=True, source=True, cluster="online",
        tools={"python3-venv", "git"}, account=True, home=True, role=True, owner="openerp", folders=True,
        settings=True, member=True, venv=True, parts=True, connection=True,
        installed={steps.MOVED, steps.MOVED_STAMP}, tables=TABLES, admin="owner", roles="admin", employee="7",
        marker=True, registered=True, ca=True, cert=address,
        env={**TEMPLATE, "OPEN_ERP_BIND_ADDRESS": address, "OPEN_ERP_PILOT_HOST": address,
             "OPEN_ERP_BACKUP_CONNECTION": CONNECTION_ID},
        rules={"ufw allow OpenSSH", f"ufw allow from {_shop(address)} to any port 8443 proto tcp"},
        units=True, enabled=True, service="active", timer="active", firewall=True,
        sessions=["OFFICE-PC as owner"], backups=[_backup_name(hours_ago=6)], boot=2,
        files={steps.RESTART_MARK: _boot_id(1)},
    )
    return state


class DemoSystem(System):
    # The practice server restarts at once and the screens stay open to show what came back.
    closes_for_restart = False

    def __init__(self, *, finished: bool = False, fail: str | None = None, delay: float = 0.03,
                 release: str = "v0.6.1", seed: int = 7, address: str = ADDRESS) -> None:
        self.address = address
        self.state = _finished(address) if finished else _fresh()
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
            case ("getent", "passwd", user):
                return Result(0, f"{user}:x:1000:1000:You:{self._home()}:/bin/bash\n")
            case ("ip", "-4", "-o", "route", "get", _):
                return Result(0, f"1.1.1.1 via 192.168.1.1 dev eno1 src {self.address} uid 1000 \\    cache \n")
            case ("ip", "-4", "route"):
                return Result(0, f"default via 192.168.1.1 dev eno1 proto dhcp src {self.address} metric 100\n"
                                 f"{_shop(self.address)} dev eno1 proto kernel scope link src {self.address} "
                                 "metric 100\n")
            case ("openssl", "x509", *_):
                return self._certificate()
            case ("ufw", "show", "added"):
                return Result(0, "Added user rules (see 'ufw status' for running firewall):\n"
                                 + ("\n".join(sorted(s["rules"])) or "(None)") + "\n")
            case ("systemctl", "is-enabled", *units):
                if not s["units"]:
                    return Result(1, "".join(f"Failed to get unit file state for {unit}.service: No such file or "
                                             "directory\n" for unit in units))
                return Result(0 if s["enabled"] else 1, ("enabled\n" if s["enabled"] else "disabled\n") * len(units))
            case ("curl", *_, url) if url.endswith("/v1/compatibility"):
                return self._compatibility(url)
            case ("stat", "-c", _, *paths):
                return Result(0, "".join(self._stat(path) + "\n" for path in paths))
            case ("sudo", "-u", "postgres", "psql", "-d", "open_erp", "-XtAc", query):
                return self._workspace_query(query)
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
            case ("systemctl", "show", "-p", "NextElapseUSecRealtime", "--value", _):
                if s["timer"] != "active":
                    return Result(0, "\n")
                return Result(0, f"{datetime.now() + timedelta(days=1):%a %Y-%m-%d} 02:30:00 CST\n")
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
        s = self.state
        if unit == "open-erp-api":
            return s["service"]
        if unit == "open-erp-backup.service":
            return (s["backup"] or "inactive") if s["units"] else ""
        return s["timer"]

    def _certificate(self) -> Result:
        s = self.state
        until = "Apr  3 14:20:11 2026 GMT" if s["expiring"] else "Apr  3 14:20:11 2028 GMT"
        return Result(1 if s["expiring"] else 0,
                      f"notAfter={until}\nX509v3 Subject Alternative Name: \n    IP Address:{s['cert']}\n"
                      + ("Certificate will expire\n" if s["expiring"] else "Certificate will not expire\n"))

    def _compatibility(self, url: str) -> Result:
        s = self.state
        host, port = url.removeprefix("https://").split("/")[0].split(":")
        if s["service"] != "active" or host != self.address:
            return Result(7, f"curl: (7) Failed to connect to {host} port {port} after 0 ms: Couldn't connect to "
                             "server\n")
        if s["cert"] != host:
            return Result(60, f"curl: (60) SSL: no alternative certificate subject name matches target ipv4 "
                              f"address '{host}'\n")
        return Result(0, COMPATIBILITY)

    def _settings_file(self) -> str | None:
        env = self.state["env"]
        if env is None:
            return None
        return "# Open ERP server settings (practice copy)\n" + "".join(f"{name}={value}\n" for name, value in env.items())

    def _home(self) -> str:
        return f"/home/{self.sudo_user}"

    def _workspace_query(self, query: str) -> Result:
        s = self.state
        if "erp_user_sessions" in query:
            return Result(0, f"{1 if s['admin'] else 0}|{len(s['sessions'])}|{', '.join(s['sessions'])}\n")
        if "pg_tables" in query:
            return Result(0, f"{s['tables']}\n")
        if "to_regclass" in query:
            return Result(0, "t\n" if s["tables"] else "f\n")
        if "information_schema.columns" in query:
            return Result(0, f"{s['role_column']}\n")
        if f"string_agg(r.{s['role_column']}," not in query:
            return Result(1, f"ERROR:  column r.role_id does not exist\nLINE 1: {query}\n")
        return Result(0, f"{s['employee']}|{s['roles']}|{s['admin']}\n" if s["admin"] else "")

    def read(self, path: str) -> str | None:
        if path in self.state["files"]:
            return self.state["files"][path]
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
        if path == steps.BOOT_ID:
            return _boot_id(self.state["boot"])
        if path.endswith("/name"):
            return {"hwmon0": "nvme\n", "hwmon1": "k10temp\n"}.get(path.split("/")[-2])
        if path == "/sys/class/hwmon/hwmon1/temp1_input":
            return f"{44000 + int(6000 * self._load())}\n"
        if path == steps.ROOTS and self.state["registered"]:
            return f'{{"roots": {{"4b1e": "{steps.DOCUMENTS}"}}}}\n'
        if path == steps.ENV:
            return self._settings_file()
        if path == f"{steps.TLS}/shop-ca.crt" and self.state["ca"]:
            return CA_PEM
        unit = path.rpartition("/")[2]
        if unit in steps.UNITS and (path.startswith(steps.CODE) or self.state["units"]):
            return f"# {unit} (practice copy)\n"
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
        if path.startswith(self._home() + "/"):
            return path[len(self._home()) + 1:] in s["copied"]
        return {
            "/var/run/reboot-required": s["reboot"],
            steps.PGDG_SCRIPT: s["script"],
            steps.PGDG_SOURCE: s["source"],
            "/etc/open-erp": s["settings"],
            f"{steps.CODE}/.git": True,
            steps.SERVER_PYTHON: s["venv"],
            steps.MOVED: steps.MOVED in s["installed"],
            f"{steps.DOCUMENTS}/{steps.MARKER}": s["marker"],
            f"{steps.TLS}/server.pem": bool(s["cert"]),
            steps.PAIRED: s["paired"],
        }.get(path, False)

    def list(self, path: str) -> list[str]:
        if path == self._home():
            return sorted(name for name in self.state["copied"] if "/" not in name)
        if path == steps.BACKUPS:
            return sorted(self.state["backups"])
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
        code = self._change(cmd, say) or 0
        self.log(f"(finished with code {code})")
        return code

    def _change(self, cmd: Command, say: Callable[..., None]) -> int | None:
        """Changes the practice server as the command would. Returns the exit code when it isn't 0."""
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
            case ("systemd-run", *_, "systemctl", "reboot"):
                say("The practice server would restart now and close this window.")
                s["reboot"] = False
                s["boot"] += 1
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
            case ("install", "-o", "openerp", "-g", "openerp", "-m", _, _, target):
                s["installed"].add(target)
                s["marker"] = s["marker"] or target == f"{steps.DOCUMENTS}/{steps.MARKER}"
            case ("rm", "-f", path):
                s["installed"].discard(path)
            case ("rm", path):
                s["copied"].discard(path.removeprefix(self._home() + "/"))
            case ("sudo", "-u", "openerp", "-H", _, "-m", "erp_api.server_migration", way, source):
                say("Moving into open_erp on /var/run/postgresql:5432 as openerp.",
                    "  Creating the tables...", "  Copying the records...", "  Checking every value...")
                if way == "move":
                    s["tables"] = TABLES
                say("Moved. The server now holds this workspace." if way == "move"
                    else "Rehearsal passed. Nothing was kept; the PostgreSQL database is as it was.",
                    f"  From: {source}", f"  Records: 48,913 in 164 tables ({TABLES} tables in all), "
                    "every value checked after copying")
            case ("sudo", "-u", "openerp", "-H", _, "-m", "erp_api.auth_admin", "--answers-stdin", *rest):
                username, value = (cmd.answer or "\n").split("\n")[:2]
                s["role_column"] = "role_id"
                say("Workspace database: open_erp on /var/run/postgresql:5432")
                if not rest:
                    s["admin"] = username
                    say(f"Created the initial administrator account '{username}'.")
                elif rest[0] == "--role":
                    s["roles"] = "admin"
                    say(f"Set the business roles for '{username}' to admin.")
                else:
                    s["employee"] = value
                    say(f"Linked '{username}' to employee {value}.")
            case ("cp", *units, "/etc/systemd/system/"):
                s["units"] = True
                s["service"] = s["service"] or "inactive"
                s["timer"] = s["timer"] or "inactive"
            case ("cp", "-a", _, _):
                s["marker"] = True
            case ("sudo", "-u", "openerp", "-H", _, "-m", "erp_api.server_pilot", "--document-folder", folder):
                s["marker"] = s["registered"] = True
                say(f"Server document folder: {folder}")
            case ("bash", "packaging/linux/make-certificates.sh", address):
                if not s["ca"]:
                    say("Created the shop certificate authority in /etc/open-erp/ca (valid for 10 years).")
                s.update(ca=True, cert=address, expiring=False)
                code = steps.connection_code(self, address)
                fingerprint = code.rpartition("=")[2]
                say(f"Server certificate for {address}, valid until Apr  3 14:20:11 2028 GMT:",
                    f"    {steps.TLS}/server.pem and {steps.TLS}/server-key.pem",
                    "Restart the API to use it: sudo systemctl restart open-erp-api", "",
                    "Connection code for new PCs. It is not secret: send it to whoever sets up a PC, who pastes it",
                    "into Open ERP (Private Server, Connection Code...):", f"    {code}",
                    "PCs that already trust the shop certificate need nothing new. To trust it by hand instead,",
                    f'install {steps.TLS}/shop-ca.crt on the PC; "certutil -dump shop-ca.crt" must show this '
                    "fingerprint:", f"    Cert Hash(sha256): {fingerprint}")
            case ("install", "-m", "640", "-g", "openerp", _, steps.ENV):
                s["env"] = dict(TEMPLATE)
            case ("sed", "-i", *edits, steps.ENV):
                for edit in edits[1::2]:
                    line = edit.removeprefix("$a ") if edit.startswith("$a ") else edit.split("|")[2]
                    name, _, value = line.partition("=")
                    s["env"][name] = value
            case ("ufw", "allow", *rule):
                s["rules"].add(" ".join(cmd.argv))
                s["firewall"] = bool(s["firewall"])
                say("Rules updated", *(["Rules updated (v6)"] if rule == ["OpenSSH"] else []))
            case ("ufw", "--force", "enable"):
                s["firewall"] = True
                say("Firewall is active and enabled on system startup")
            case ("systemctl", "enable", "--now", *_):
                s.update(enabled=True, service="active", timer="active")
                say("Created symlink /etc/systemd/system/multi-user.target.wants/open-erp-api.service → "
                    "/etc/systemd/system/open-erp-api.service.",
                    "Created symlink /etc/systemd/system/timers.target.wants/open-erp-backup.timer → "
                    "/etc/systemd/system/open-erp-backup.timer.")
            case ("systemctl", "restart", "open-erp-api"):
                s["service"] = "active"
            case ("systemctl", "start", "open-erp-backup"):
                s["backups"].append(_backup_name())
                s["backup"] = ""
            case ("journalctl", "-u", "open-erp-backup", *_):
                say(f"open-erp python[23365]: Verified local snapshot {uuid4().hex}: {max(s['backups'])} and "
                    "documents. Local verification only.",
                    "open-erp python[23365]: Applied local retention: 14 daily recovery points.")
            case ("ls", "-lh", steps.BACKUPS):
                say(f"total {28 * len(s['backups'])}M",
                    *(f"-rw------- 1 openerp openerp 28M {name[9:13]}-{name[13:15]}-{name[15:17]} {name}"
                      for name in sorted(s["backups"])))
            case ("systemctl", "list-timers", "open-erp-backup.timer", "--no-pager"):
                upcoming = self.run(command("systemctl", "show", "-p", "NextElapseUSecRealtime", "--value",
                                            "open-erp-backup.timer")).text
                say("NEXT                        LEFT  LAST  PASSED  UNIT                  ACTIVATES",
                    f"{upcoming:<27} 14h   -     -       open-erp-backup.timer open-erp-backup.service", "",
                    "1 timers listed.")
            case ("install", "-D", "-m", "644", steps.BOOT_ID, target):
                s["files"][target] = _boot_id(s["boot"])
            case ("curl", *_, url) if url.endswith("/v1/compatibility"):
                answer = self._compatibility(url)
                say(answer.output.rstrip())
                return answer.code
        return None
