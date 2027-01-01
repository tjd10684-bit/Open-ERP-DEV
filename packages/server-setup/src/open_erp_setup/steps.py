"""The install steps, in the same order and with the same commands as docs/linux-server-install.md.

Each step first looks at the server (``check``) and says what is already done. ``plan`` then lists
only the commands still needed, so running a step twice is safe. The setup runs as root, so the
guide's ``sudo`` at the start of each command is left off.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .system import Command, System, apt, command

GUIDE = "docs/linux-server-install.md"
CODE = "/opt/open-erp/code"
VENV = "/opt/open-erp/venv"
PGDG_SCRIPT = "/usr/share/postgresql-common/pgdg/apt.postgresql.org.sh"
PGDG_SOURCE = "/etc/apt/sources.list.d/pgdg.sources"
FOLDERS = ("/srv/open-erp/documents", "/srv/open-erp/backups")
HOME = "/var/lib/open-erp"
ENV = "/etc/open-erp/api.env"
TLS = "/etc/open-erp/tls"
CONNECTION = re.compile(r"^\* open_erp on \S+:5432 as openerp \(peer sign-in\) - (postgresql:\S+)$", re.M)
SERVER_PYTHON = f"{VENV}/bin/python"
OPENERP_PYTHON = ("sudo", "-u", "openerp", "-H", SERVER_PYTHON, "-m")
AS_OPENERP = (*OPENERP_PYTHON, "erp_api.server_database")
MOVED = f"{HOME}/shop.sqlite3"
MOVED_STAMP = f"{HOME}/shop.open-erp-stamp.json"
DOCUMENTS = FOLDERS[0]
MARKER = ".open-erp-root"
COPY = "documents-copy"
# Where the openerp account remembers its document folder (qms_common.document_store).
ROOTS = f"{HOME}/.config/open-erp/document_roots.json"


@dataclass(frozen=True)
class Check:
    status: str
    text: str


@dataclass(frozen=True)
class Question:
    key: str
    title: str
    prompt: str
    default: str = ""
    secret: bool = False
    # Empty means any non-blank answer; otherwise the answer must be one of these.
    choices: tuple[str, ...] = ()
    # A yes/no question: the answer is "yes" or the step does not run.
    confirm: bool = False
    optional: bool = False
    min_length: int = 0
    # The key of an earlier answer this one must repeat, as when a password is typed twice.
    same_as: str = ""

    def problem(self, answer: str, answers: Mapping[str, str] | None = None) -> str | None:
        # Spaces can belong to a password, so only other answers are trimmed.
        value = answer if self.secret else answer.strip()
        if not value.strip():
            return None if self.optional else "Type an answer, or press Esc to go back."
        if self.choices and value not in self.choices:
            return f"“{value}” isn't on the list. Check the spelling, capitals included."
        if len(value) < self.min_length:
            return f"Use at least {self.min_length} characters."
        if self.same_as and value != (answers or {}).get(self.same_as):
            return "The two don't match. Type it again, or press Esc to start over."
        return None


@dataclass
class Finding:
    status: str
    checks: list[Check] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    # What the check learned, for ``plan``.
    facts: dict = field(default_factory=dict)
    # Shown instead of running anything when the setup can't fix it itself.
    problem: str = ""


@dataclass(frozen=True)
class Step:
    number: int
    title: str
    about: str
    guide: str
    check: Callable[[System], Finding]
    plan: Callable[[Finding, Mapping[str, str]], list[Command]] = lambda finding, answers: []


def _worst(checks: list[Check]) -> str:
    for status in ("problem", "not_set_up", "attention"):
        if any(check.status == status for check in checks):
            return status
    return "ok"


def installed_packages(system: System, *names: str) -> set[str]:
    result = system.run(command("dpkg-query", "-W", "-f=${Package} ${Status}\n", *names))
    return {
        line.split()[0] for line in result.output.splitlines()
        if line.endswith(" install ok installed") and line.split()[0] in names
    }


def os_release(system: System) -> dict[str, str]:
    values = {}
    for line in (system.read("/etc/os-release") or "").splitlines():
        key, _, value = line.partition("=")
        if value:
            values[key.strip()] = value.strip().strip('"')
    return values


def address(system: System) -> str:
    """The address the shop's PCs reach this server on: the one its network traffic leaves from."""
    route = system.run(command("ip", "-4", "-o", "route", "get", "1.1.1.1")).output.split()
    return route[route.index("src") + 1] if "src" in route[:-1] else "<server address>"


def home_folder(system: System) -> tuple[str, str]:
    """(login, home folder) of the person who started the setup with sudo."""
    user = system.sudo_user
    if not user or user == "root":
        return "root", "/root"
    fields = system.run(command("getent", "passwd", user)).text.split(":")
    return user, fields[5] if len(fields) > 5 and fields[5] else f"/home/{user}"


def openerp(module: str, *arguments: str, answer: str | None = None) -> Command:
    return command(*OPENERP_PYTHON, module, *arguments, cwd=CODE, answer=answer)


# Step 1 -------------------------------------------------------------------------------------

def check_ubuntu(system: System) -> Finding:
    release = os_release(system)
    if release.get("ID") != "ubuntu" or release.get("VERSION_ID") != "24.04":
        name = release.get("PRETTY_NAME", "an unknown system")
        return Finding("problem", [Check("problem", f"This server runs {name}.")],
                       problem=f"Open ERP's server needs Ubuntu Server 24.04 LTS, and this one runs {name}. "
                               "Reinstall it with 24.04 (guide step 1).")
    checks = [Check("ok", release.get("PRETTY_NAME", "Ubuntu 24.04"))]
    facts: dict = {}
    full = "ubuntu-server" in installed_packages(system, "ubuntu-server")
    facts["minimized"] = not full
    checks.append(Check("ok", "Full server edition") if full else
                  Check("attention", "Minimized edition: the full server edition gets installed"))
    if system.exists("/var/run/reboot-required"):
        facts["reboot"] = True
        checks.append(Check("attention", "Updates are waiting for a restart"))
        return Finding("attention", checks, [Question(
            "restart", "Restart the server", "The server restarts in a few seconds. These screens close "
            "first, then the SSH connection drops. Wait a minute, connect again with ssh and run  "
            "sudo open-erp-setup  to carry on.", confirm=True,
        )], facts)
    zone = system.run(command("timedatectl", "show", "-p", "Timezone", "--value")).text
    questions = []
    if zone in ("", "UTC", "Etc/UTC"):
        checks.append(Check("attention", "Time zone not set (the nightly backup runs at 02:30 server time)"))
        zones = tuple(system.run(command("timedatectl", "list-timezones")).output.split())
        questions.append(Question(
            "zone", "Time zone", "Which time zone is the shop in? For example America/Chicago, "
            "America/New_York or America/Los_Angeles.", choices=zones,
        ))
    else:
        checks.append(Check("ok", f"Time zone {zone}"))
    simulated = system.run(command("apt-get", "-s", "-o", "Debug::NoLocking=1", "full-upgrade"))
    waiting = sum(line.startswith("Inst ") for line in simulated.output.splitlines())
    facts["updates"] = waiting
    checks.append(Check("attention", f"{waiting} updates to install") if waiting else
                  Check("ok", "No updates waiting"))
    return Finding(_worst(checks), checks, questions, facts)


# A restart cut straight away leaves the screens drawn in the SSH window. Waiting a few seconds
# lets them close first, so tmux and the terminal tidy the window before the connection drops.
RESTART_DELAY = 10
RESTART = command("systemd-run", f"--on-active={RESTART_DELAY}", "--unit=open-erp-setup-restart",
                  "systemctl", "reboot")


def plan_ubuntu(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.facts.get("reboot"):
        return [RESTART]
    commands = []
    if answers.get("zone"):
        commands.append(command("timedatectl", "set-timezone", answers["zone"].strip()))
    if finding.facts.get("minimized"):
        commands += [command("unminimize", answer="y\n"), apt("install", "-y", "ubuntu-server")]
    if finding.status != "ok":
        commands += [apt("update"), apt("full-upgrade", "-y")]
    return commands


# Step 2 -------------------------------------------------------------------------------------

def cluster(system: System) -> str:
    """'online', 'down' or '' when PostgreSQL 17's main cluster doesn't exist."""
    result = system.run(command("pg_lsclusters", "--no-header"))
    for line in result.output.splitlines():
        parts = line.split()
        if parts[:3] == ["17", "main", "5432"] and len(parts) > 3:
            return "online" if parts[3] == "online" else "down"
    return ""


def check_postgres(system: System) -> Finding:
    checks = []
    facts = {"script": system.exists(PGDG_SCRIPT), "source": system.exists(PGDG_SOURCE)}
    state = cluster(system)
    facts["cluster"] = state
    checks.append({
        "online": Check("ok", "PostgreSQL 17 is running on port 5432"),
        "down": Check("problem", "PostgreSQL 17 is installed but stopped"),
        "": Check("not_set_up", "PostgreSQL 17 isn't installed"),
    }[state])
    tools = installed_packages(system, "python3-venv", "git")
    facts["tools"] = tools
    checks.append(Check("ok", "python3-venv and git installed") if len(tools) == 2 else
                  Check("not_set_up", "python3-venv and git are needed for step 4"))
    return Finding(_worst(checks), checks, facts=facts)


def plan_postgres(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    facts = finding.facts
    if facts["cluster"] == "down" and len(facts["tools"]) == 2:
        return [command("pg_ctlcluster", "17", "main", "start"), command("pg_lsclusters")]
    if finding.status == "ok":
        return []
    commands = []
    if not facts["script"]:
        commands.append(apt("install", "-y", "postgresql-common"))
    if not facts["source"]:
        commands.append(command(PGDG_SCRIPT, "-y", env={"DEBIAN_FRONTEND": "noninteractive"}))
    commands.append(apt("install", "-y", "postgresql-17", "python3-venv", "git"))
    if facts["cluster"] == "down":
        commands.append(command("pg_ctlcluster", "17", "main", "start"))
    commands.append(command("pg_lsclusters"))
    return commands


# Step 3 -------------------------------------------------------------------------------------

def _psql(query: str, database: str = "") -> Command:
    where = ("-d", database) if database else ()
    return command("sudo", "-u", "postgres", "psql", *where, "-XtAc", query, cwd="/tmp")


def check_account(system: System) -> Finding:
    if cluster(system) != "online":
        return Finding("not_set_up", [Check("not_set_up", "Waiting for PostgreSQL (step 2)")],
                       problem="PostgreSQL 17 isn't running yet. Finish step 2 first.")
    checks = []
    facts: dict = {}
    facts["account"] = system.run(command("getent", "passwd", "openerp")).ok
    checks.append(Check("ok", "Linux account openerp") if facts["account"] else
                  Check("not_set_up", "Linux account openerp"))
    home = system.run(command("stat", "-c", "%U:%G %a", HOME)).text if facts["account"] else ""
    facts["home"] = home == "openerp:openerp 750"
    facts["role"] = system.run(_psql("SELECT 1 FROM pg_roles WHERE rolname='openerp'")).text == "1"
    checks.append(Check("ok", "Database login openerp") if facts["role"] else
                  Check("not_set_up", "Database login openerp"))
    owner = system.run(_psql(
        "SELECT pg_catalog.pg_get_userbyid(datdba) FROM pg_database WHERE datname='open_erp'")).text
    facts["database"] = bool(owner)
    if owner and owner != "openerp":
        problem = (f"A database called open_erp already exists and belongs to {owner}, not openerp. "
                   "The setup leaves it alone: it may hold someone's work. Ask for help before going on.")
        checks.append(Check("problem", f"Database open_erp belongs to {owner}"))
        return Finding("problem", checks, facts=facts, problem=problem)
    checks.append(Check("ok", "Database open_erp") if owner else Check("not_set_up", "Database open_erp"))
    shown = system.run(command("stat", "-c", "%U:%G %a", *FOLDERS)).output.split("\n")
    facts["folders"] = [line.strip() for line in shown[:len(FOLDERS)]] == ["openerp:openerp 750"] * len(FOLDERS)
    facts["settings"] = system.exists("/etc/open-erp")
    checks.append(Check("ok", "Documents, backups and settings folders") if facts["folders"] and facts["settings"]
                  else Check("not_set_up", "Documents, backups and settings folders"))
    user = system.sudo_user
    facts["user"] = user
    if user and user != "root":
        groups = system.run(command("id", "-nG", user)).output.split()
        facts["member"] = "openerp" in groups
        checks.append(Check("ok", f"{user} can read the backups") if facts["member"] else
                      Check("not_set_up", f"{user} can read the backups"))
    else:
        facts["member"] = True
    return Finding(_worst(checks), checks, facts=facts)


def plan_account(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    facts = finding.facts
    if finding.problem or finding.status == "ok":
        return []
    commands = []
    if not facts["account"]:
        commands.append(command("adduser", "--system", "--group", "--home", HOME, "openerp", cwd="/tmp"))
    if not facts["home"]:
        commands.append(command("chmod", "750", HOME))
    if not facts["role"]:
        commands.append(command("sudo", "-u", "postgres", "createuser", "openerp", cwd="/tmp"))
    if not facts["database"]:
        commands.append(command("sudo", "-u", "postgres", "createdb", "--owner", "openerp", "open_erp", cwd="/tmp"))
    if not (facts["account"] and facts["role"] and facts["database"]):
        commands.append(command("sudo", "-u", "openerp", "psql", "-d", "open_erp", "-c", "SELECT current_user",
                                cwd="/tmp"))
    if not (facts["folders"] and facts["settings"]):
        commands += [
            command("mkdir", "-p", *FOLDERS, "/etc/open-erp"),
            command("chown", "openerp:openerp", *FOLDERS),
            command("chmod", "750", *FOLDERS),
        ]
    if not facts["member"]:
        commands.append(command("adduser", facts["user"], "openerp"))
    return commands


# Step 4 -------------------------------------------------------------------------------------

def release(system: System) -> str:
    """The release tag the code folder is on, or '' for a development copy."""
    result = system.run(command("git", "-C", CODE, "describe", "--tags", "--exact-match", "HEAD"))
    return result.text if result.ok else ""


def check_code(system: System) -> Finding:
    if not system.exists(f"{CODE}/.git"):
        return Finding("problem", [Check("problem", f"No Open ERP code in {CODE}")],
                       problem=f"The setup expects Open ERP's code in {CODE}. Download it as the guide's "
                               "step 4 shows, then run the setup from there.")
    checks = []
    tag = release(system)
    checks.append(Check("ok", f"Release {tag}") if tag else
                  Check("attention", "Development copy, not a published release: use it only for practice"))
    edits = system.run(command("git", "-C", CODE, "status", "--porcelain")).text
    checks.append(Check("attention", "The code folder has local changes") if edits else
                  Check("ok", "No local changes"))
    facts = {"venv": system.exists(SERVER_PYTHON)}
    facts["parts"] = (
        facts["venv"]
        and system.run(command(f"{VENV}/bin/pip", "check")).ok
        and system.run(command(SERVER_PYTHON, "-c", "import erp_api")).ok
    )
    checks.append(Check("ok", "Server parts installed") if facts["parts"] else
                  Check("not_set_up", "Server parts installed"))
    return Finding(_worst(checks), checks, facts=facts)


def plan_code(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.problem or finding.facts["parts"]:
        return []
    commands = [] if finding.facts["venv"] else [command("python3", "-m", "venv", VENV)]
    return commands + [
        command(f"{VENV}/bin/pip", "install", "-c", "packaging/linux/server-constraints.txt", "setuptools", cwd=CODE),
        command(f"{VENV}/bin/pip", "install", "--no-build-isolation", "-r",
                "packaging/linux/server-requirements.txt", cwd=CODE),
        command(f"{VENV}/bin/pip", "check", cwd=CODE),
    ]


# Step 5 -------------------------------------------------------------------------------------

def check_connection(system: System) -> Finding:
    if not system.exists(SERVER_PYTHON):
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the server parts (step 4)")],
                       problem="Open ERP's server parts aren't installed yet. Finish step 4 first.")
    shown = system.run(command(*AS_OPENERP, "show", cwd=CODE))
    found = CONNECTION.search(shown.output)
    if found:
        return Finding("ok", [Check("ok", "Connected to open_erp as openerp"),
                              Check("info", f"Connection ID for backups (step 10): {found.group(1)}")],
                       facts={"id": found.group(1)})
    return Finding("not_set_up", [Check("not_set_up", "Connected to open_erp as openerp")])


def plan_connection(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status != "not_set_up" or finding.problem:
        return []
    return [
        command(*AS_OPENERP, "save", "--peer", "--database", "open_erp", "--username", "openerp", cwd=CODE),
        command(*AS_OPENERP, "show", cwd=CODE),
    ]


# Step 6 -------------------------------------------------------------------------------------

def workspace_tables(system: System) -> int:
    """How many tables the server's database holds, or -1 when it can't be read yet."""
    text = system.run(_psql("SELECT count(*) FROM pg_tables WHERE schemaname='public'", "open_erp")).text
    return int(text) if text.isdigit() else -1


def _waiting_for_workspace() -> Finding:
    return Finding("not_set_up", [Check("not_set_up", "Waiting for the workspace (step 6)")],
                   problem="Move the shop's workspace onto the server first (step 6).")


def check_workspace(system: System) -> Finding:
    if not CONNECTION.search(system.run(command(*AS_OPENERP, "show", cwd=CODE)).output):
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the database connection (step 5)")],
                       problem="Open ERP isn't connected to its database yet. Finish step 5 first.")
    tables = workspace_tables(system)
    if tables > 0:
        checks = [Check("ok", f"The server's database holds a workspace ({tables} tables)")]
        if system.exists(MOVED):
            checks.append(Check("info", f"Keep {MOVED} until you're sure the server's copy is good"))
        return Finding("ok", checks)
    user, home = home_folder(system)
    names = system.list(home)
    files = tuple(name for name in names if name.endswith(".sqlite3"))
    checks = [Check("not_set_up", "The server's database is empty")]
    facts = {"home": home, "names": names, "files": files}
    if not files and system.exists(MOVED):
        # Copied in by an earlier try that stopped before the move.
        checks.append(Check("info", f"Found the copy handed over earlier: {MOVED}"))
    elif not files:
        checks.append(Check("attention", f"No workspace file in {home} yet"))
        return Finding("not_set_up", checks, facts=facts, problem=(
            "Copy the workspace file from a PC first. Close Open ERP on every PC and wait until Google Drive "
            "shows everything is up to date. Then, in PowerShell in the folder that holds the file (the "
            "workspace chooser shows where):\n\n"
            f"  scp Shop.sqlite3 Shop.open-erp-stamp.json {user}@{address(system)}:\n\n"
            "Use your file's names, in quotes if they have spaces. Older workspaces may have no stamp file. "
            "Then choose Check again.\n\n"
            "A new shop with no workspace creates one on a PC first: Open Existing... > Create Local "
            "Workspace... in the workspace chooser."))
    for name in files:
        stem = name.removesuffix(".sqlite3")
        if f"{stem}.open-erp-in-use.json" in names:
            checks.append(Check("problem", f"{name} was open in Open ERP when it was copied"))
            return Finding("problem", checks, facts=facts, problem=(
                f"{stem}.open-erp-in-use.json came with it, so Open ERP was still open on a PC and work could "
                "have been added after the copy. Close Open ERP there, copy the file again (without the "
                "in-use file), delete both from the server's home folder and choose Check again."))
        has_stamp = f"{stem}.open-erp-stamp.json" in names
        checks.append(Check("info", f"Found {name}" + (" and its save stamp" if has_stamp else
                                                        " (no save stamp; older workspaces have none)")))
    questions = []
    if len(files) > 1:
        questions.append(Question("file", "Workspace file", "Several workspace files are here. Which one "
                                  f"moves onto the server? {', '.join(files)}", choices=files))
    questions.append(Question("move", "Move the workspace", (
        "The move copies every record into the server's database and compares each value. It only reads the "
        "file, and keeps it as a backup. It first rehearses the whole move and undoes it, then moves for real."
        "\n\nWas Open ERP closed on every PC, with Google Drive up to date, when the file was copied?"),
        confirm=True))
    return Finding("not_set_up", checks, questions, facts)


def plan_workspace(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status == "ok" or finding.problem:
        return []
    facts = finding.facts
    commands = []
    if facts["files"]:
        name = answers.get("file") or facts["files"][0]
        handed = ("install", "-o", "openerp", "-g", "openerp", "-m", "600")
        commands.append(command(*handed, f"{facts['home']}/{name}", MOVED))
        stamp = f"{name.removesuffix('.sqlite3')}.open-erp-stamp.json"
        # An earlier try's stamp would be compared with the wrong file.
        commands.append(command(*handed, f"{facts['home']}/{stamp}", MOVED_STAMP) if stamp in facts["names"]
                        else command("rm", "-f", MOVED_STAMP))
    return commands + [openerp("erp_api.server_migration", "check", MOVED),
                       openerp("erp_api.server_migration", "move", MOVED)]


# Step 7 -------------------------------------------------------------------------------------

# Open ERP 0.4 kept one role per account in erp_account_roles.role; 0.5 renames it role_id the first time
# the server touches accounts (usually the next sign-in), so read whichever is there.
ROLE_COLUMN_QUERY = (
    "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
    "AND table_name = 'erp_account_roles' AND column_name IN ('role_id', 'role')"
)


def admin_query(role_column: str) -> str:
    roles = (f"(SELECT string_agg(r.{role_column}, ',' ORDER BY r.{role_column}) FROM erp_account_roles r "
             "WHERE r.account_id = a.id)") if role_column else "NULL"
    return (f"SELECT coalesce(a.employee_id, '') || '|' || coalesce({roles}, '') || '|' || a.username "
            "FROM erp_user_accounts a WHERE a.is_admin = 1 AND a.active = 1 ORDER BY a.created_at LIMIT 1")


def _password_questions(prompt: str) -> list[Question]:
    return [
        Question("password", "Password", prompt, secret=True, min_length=12),
        Question("password2", "Password again", "Type the same password again.", secret=True, same_as="password"),
    ]


def _employee_question() -> Question:
    return Question("employee", "Employee number", (
        "Your employee number, to link this account to you: records then show your name, and Time Tracker "
        "opens your time. Leave it blank to skip; the server accounts screen on a PC can link it later."),
        optional=True)


def check_admin(system: System) -> Finding:
    if workspace_tables(system) <= 0:
        return _waiting_for_workspace()
    found = system.run(_psql("SELECT to_regclass('public.erp_user_accounts') IS NOT NULL", "open_erp")).text == "t"
    columns = system.run(_psql(ROLE_COLUMN_QUERY, "open_erp")).text.split() if found else []
    role_column = "role_id" if "role_id" in columns else "role" if "role" in columns else ""
    result = system.run(_psql(admin_query(role_column), "open_erp")) if found else None
    row = result.text if result is not None else ""
    if result is not None and (not result.ok or (row and row.count("|") < 2)):
        return Finding("problem", [Check("problem", "Couldn't read the server's accounts")], problem=(
            "PostgreSQL didn't answer the account check as expected, so this step won't change any "
            f"accounts. It said:\n{row or '(nothing)'}"))
    if not row:
        return Finding("not_set_up", [Check("not_set_up", "No setup administrator yet")], [
            Question("username", "Username", "A username for the server's first account, the setup "
                     "administrator. For example your first name."),
            *_password_questions("Its password: 12 or more characters. Dots show instead of what you type."),
            _employee_question(),
        ], {"admin": "", "roles": "", "employee": ""})
    employee, roles, username = row.split("|", 2)
    checks = [Check("ok", f"Setup administrator {username}")]
    if role_column == "role":
        checks.append(Check("info", "Accounts still use the Open ERP 0.4 layout; the server updates it the "
                                    "next time someone signs in"))
    questions = []
    if roles:
        checks.append(Check("ok", f"Business roles: {roles.replace(',', ', ')}"))
    else:
        checks.append(Check("attention", "No business role yet, so it can't open the business screens"))
        questions += _password_questions(
            f"Giving {username} the Admin role sets a fresh password for it. Type a new one or the same one "
            "again (12 or more characters).")
    if employee:
        checks.append(Check("ok", "Linked to an employee"))
    else:
        checks.append(Check("info", "Not linked to an employee (optional: records show the username)"))
        questions.append(_employee_question())
    return Finding(_worst(checks), checks, questions, {"admin": username, "roles": roles, "employee": employee})


def plan_admin(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    facts = finding.facts
    if finding.status == "ok" or finding.problem:
        return []
    username = facts["admin"] or answers.get("username", "").strip()
    password = answers.get("password", "")
    commands = []
    if not facts["admin"]:
        commands.append(openerp("erp_api.auth_admin", "--answers-stdin", answer=f"{username}\n{password}\n"))
    if not facts["roles"]:
        commands.append(openerp("erp_api.auth_admin", "--answers-stdin", "--role", "admin",
                                answer=f"{username}\n{password}\n"))
    number = answers.get("employee", "").strip()
    if not facts["employee"] and number:
        commands.append(openerp("erp_api.auth_admin", "--answers-stdin", "--employee",
                                answer=f"{username}\n{number}\n"))
    return commands


# Step 8 -------------------------------------------------------------------------------------

def _register() -> Command:
    return openerp("erp_api.server_pilot", "--document-folder", DOCUMENTS)


def check_documents(system: System) -> Finding:
    if workspace_tables(system) <= 0:
        return _waiting_for_workspace()
    marked = system.exists(f"{DOCUMENTS}/{MARKER}")
    registered = f'"{DOCUMENTS}"' in (system.read(ROOTS) or "")
    if marked and registered:
        return Finding("ok", [Check("ok", f"Document folder {DOCUMENTS}")])
    user, home = home_folder(system)
    copy = f"{home}/{COPY}"
    facts = {"home": home, "way": "register"}
    checks = [Check("not_set_up", "The server's document folder isn't set up yet")]
    if marked:
        checks.append(Check("info", f"{DOCUMENTS} already holds the shop's documents"))
        return Finding("not_set_up", checks, facts=facts)
    if system.exists(f"{copy}/{MARKER}"):
        facts["way"] = "copy"
        checks.append(Check("info", f"Found the shop's document folder in {copy}"))
        return Finding("not_set_up", checks, [Question("copy", "Copy the documents", (
            f"Copy everything in {copy}, hidden files included, into the server's document folder? "
            "This can take a while for a big folder."), confirm=True)], facts)
    if system.exists(copy):
        checks.append(Check("problem", f"{copy} has no hidden {MARKER} file"))
        return Finding("problem", checks, facts=facts, problem=(
            f"Open ERP recognizes its document folder by a hidden {MARKER} file, and {copy} doesn't have one at "
            f"the top. Check that the PC copied the document folder itself (Database > Document Folder... "
            f"shows which one). ls -a {copy} lists what arrived. Then choose Check again."))
    if MARKER in system.list(home):
        facts["way"] = "marker"
        checks.append(Check("info", f"Found the document folder's {MARKER} file in {home}"))
        return Finding("not_set_up", checks, [Question("marker", "Only the marker file", (
            "Set up the server's document folder with just this hidden file? The server then has no documents "
            "of its own, so its file lists start empty. That's fine for a trial."), confirm=True)], facts)
    there = f"{user}@{address(system)}"
    facts["way"] = "empty"
    checks += [Check("attention", f"Nothing copied to {home} yet. On the PC, from the folder holding it:"),
               Check("info", f'scp -r "Shop documents" {there}:{COPY}'),
               Check("info", f'or only its hidden file: scp "Shop documents\\{MARKER}" {there}:')]
    return Finding("not_set_up", checks, [Question("empty", "No document folder", (
        "Has the shop never set up a document folder? Then the server starts with an empty one.\n\n"
        "If it has one, choose No and copy it from the PC first (the command is in the step's details), then "
        "press r to check again."), confirm=True)], facts)


def plan_documents(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status == "ok" or finding.problem:
        return []
    home, way = finding.facts["home"], finding.facts["way"]
    commands = []
    if way == "copy":
        commands.append(command("cp", "-a", f"{home}/{COPY}/.", f"{DOCUMENTS}/"))
    if way == "marker":
        commands += [command("install", "-o", "openerp", "-g", "openerp", "-m", "644", f"{home}/{MARKER}",
                             f"{DOCUMENTS}/{MARKER}"),
                     command("rm", f"{home}/{MARKER}")]
    if way in ("copy", "register"):
        commands.append(command("chown", "-R", "openerp:openerp", DOCUMENTS))
    return commands + [_register()]


# Steps 9-12 share ---------------------------------------------------------------------------

def unit_state(system: System, unit: str) -> str:
    """The unit's state ('active', 'inactive', 'failed' ...) or '' when it isn't installed."""
    loaded = system.run(command("systemctl", "show", "-p", "LoadState", "--value", unit)).text
    if loaded in ("", "not-found"):
        return ""
    return system.run(command("systemctl", "is-active", unit)).text


def settings(system: System) -> dict[str, str] | None:
    """The NAME=value lines of the server settings file, or None before step 10 makes it."""
    text = system.read(ENV)
    if text is None:
        return None
    pairs = (line.partition("=") for line in text.splitlines() if not line.lstrip().startswith("#"))
    return {name.strip(): value.strip() for name, equals, value in pairs if equals}


def _restart_api(system: System) -> list[Command]:
    # try-restart leaves a stopped API stopped; an API that isn't installed yet has nothing to restart.
    return [command("systemctl", "try-restart", "open-erp-api")] if unit_state(system, "open-erp-api") else []


def custom_setup(system: System) -> tuple[str, str] | None:
    """The setting that sends the API away from the guide's setup and what it uses, or None as in the guide.

    The API and the nightly backup load the settings file, so these names send them to another database
    or settings folder than the one steps 5-8 and 10 check and change.
    """
    values = settings(system) or {}
    path = values.get("OPEN_ERP_DATABASE_PATH", "").strip("\"'")
    if path:
        return "OPEN_ERP_DATABASE_PATH", f"the SQLite file {path}"
    folder = values.get("APPDATA", "").strip("\"'")
    if not folder:
        return None
    try:
        saved = json.loads(system.read(f"{folder}/Open ERP/databases.json") or "{}")
        server = next(entry for entry in saved["servers"] if entry["credential_id"] == saved["default"])
        return "APPDATA", f"database {server['database']}"
    except (ValueError, KeyError, TypeError, StopIteration):
        return "APPDATA", f"the database saved in {folder}/Open ERP"


def _guide_setup_only(check: Callable[[System], Finding]) -> Callable[[System], Finding]:
    def guarded(system: System) -> Finding:
        custom = custom_setup(system)
        if custom is None:
            return check(system)
        name, uses = custom
        return Finding("problem", [Check("problem", f"Custom setup: the API uses {uses}")], problem=(
            f"{name} in {ENV} points the API and the nightly backup at {uses}, not the guide's open_erp "
            "database and the openerp account's own settings. This step would check and change the guide's "
            "ones, so it won't change anything here.\n\nTo use these screens, first put the server back to "
            "the guide's setup by hand, or keep following the guide yourself."))
    return guarded


def _no_address() -> Finding:
    return Finding("problem", [Check("problem", "Couldn't find the server's network address")], problem=(
        "The server doesn't seem to be on a network. Check its network cable, then choose Check again."))


# Step 9 -------------------------------------------------------------------------------------

def connection_code(system: System, host: str) -> str:
    """The code PCs paste in Connection Code...: the address and the fingerprint of the shop's CA."""
    pem = system.read(f"{TLS}/shop-ca.crt") or ""
    body = "".join(line for line in pem.splitlines() if line and not line.startswith("-----"))
    if not body:
        return ""
    fingerprint = hashlib.sha256(base64.b64decode(body)).hexdigest()
    port = (settings(system) or {}).get("OPEN_ERP_PORT", "8443")
    server = host if port == "443" else f"{host}:{port}"
    return f"open-erp://{server}?ca-sha256={fingerprint}"


def check_certificate(system: System) -> Finding:
    here = address(system)
    if here.startswith("<"):
        return _no_address()
    if not system.exists(f"{TLS}/server.pem"):
        return Finding("not_set_up", [Check("not_set_up", "No HTTPS certificate yet")], facts={"address": here})
    shown = system.run(command("openssl", "x509", "-in", f"{TLS}/server.pem", "-noout", "-enddate",
                               "-ext", "subjectAltName", "-checkend", str(30 * 24 * 3600)))
    names = re.findall(r"IP Address:([0-9.]+)", shown.output)
    until = next(iter(re.findall(r"notAfter=(.+)", shown.output)), "an unknown date").strip()
    checks, questions = [], []
    if not names:
        checks.append(Check("attention", f"Couldn't read the certificate in {TLS}, so it gets made again"))
    elif here not in names:
        checks.append(Check("attention", f"The certificate is for {', '.join(names)}, "
                                         f"but the server's address is now {here}"))
        questions.append(Question("renew", "New address", (
            f"Make a new certificate for {here}? The connection code changes with the address, so every PC "
            "needs the new code (step 13)."), confirm=True))
    elif "Certificate will expire" in shown.output:
        checks.append(Check("attention", f"The certificate runs out on {until}. A new one needs nothing new "
                                         "on the PCs."))
    else:
        checks.append(Check("ok", f"Certificate for {here}, valid until {until}"))
    code = connection_code(system, here)
    if code and not questions:
        checks += [Check("info", "Connection code for the PCs (step 13). It isn't secret. Press c to copy it:"),
                   Check("info", code)]
    status = _worst(checks)
    # A running API only uses a new certificate after a restart.
    restart = _restart_api(system) if status != "ok" else []
    return Finding(status, checks, questions, {"address": here, "code": code, "restart": restart})


def plan_certificate(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status == "ok" or finding.problem:
        return []
    return [command("bash", "packaging/linux/make-certificates.sh", finding.facts["address"], cwd=CODE),
            *finding.facts.get("restart", [])]


# Step 10 ------------------------------------------------------------------------------------

# The template's own values, which are meant to be replaced.
EXAMPLES = ("192.168.1.50", "paste-the-connection-id-here")


def check_settings(system: System) -> Finding:
    found = CONNECTION.search(system.run(command(*AS_OPENERP, "show", cwd=CODE)).output)
    if not found:
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the database connection (step 5)")],
                       problem="The settings need the connection ID from step 5. Finish step 5 first.")
    here = address(system)
    if here.startswith("<"):
        return _no_address()
    wanted = {"OPEN_ERP_BIND_ADDRESS": here, "OPEN_ERP_PILOT_HOST": here,
              "OPEN_ERP_BACKUP_CONNECTION": found.group(1)}
    values = settings(system)
    checks = [] if values is not None else [Check("not_set_up", f"No settings file yet ({ENV})")]
    changes = {}
    for name, value in wanted.items():
        old = (values or {}).get(name)
        if old == value:
            checks.append(Check("ok", f"{name}={value}"))
        else:
            changes[name] = old
            if values is not None:
                checks.append(Check("attention", f"{name}: {old or '(missing)'} → {value}"))
    questions = []
    if any(old not in (None, *EXAMPLES) for old in changes.values()):
        questions.append(Question("change", "Change the settings", (
            "Someone changed these settings by hand. Replace them with the values shown? The API restarts "
            "to use them if it's running."), confirm=True))
    facts = {"new": values is None, "changes": {name: wanted[name] for name in changes},
             "missing": [name for name in changes if name not in (values or {})] if values is not None else [],
             "restart": _restart_api(system) if changes else []}
    return Finding(_worst(checks), checks, questions, facts)


def plan_settings(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    facts = finding.facts
    if finding.status == "ok" or finding.problem:
        return []
    commands = []
    if facts["new"]:
        commands.append(command("install", "-m", "640", "-g", "openerp", "packaging/linux/api.env.example", ENV,
                                cwd=CODE))
    edits = []
    for name, value in facts["changes"].items():
        edits += ["-e", f"$a {name}={value}" if name in facts["missing"] else f"s|^{name}=.*|{name}={value}|"]
    return commands + ([command("sed", "-i", *edits, ENV)] if edits else []) + facts["restart"]


# Step 11 ------------------------------------------------------------------------------------

def network_range(system: System, here: str) -> str:
    """The shop network's range, as in 192.168.1.0/24: the route Linux made for the server's own address."""
    for line in system.run(command("ip", "-4", "route")).output.splitlines():
        words = line.split()
        if "kernel" in words and "src" in words[:-1] and words[words.index("src") + 1] == here:
            return words[0]
    return ""


def check_firewall(system: System) -> Finding:
    here = address(system)
    if here.startswith("<"):
        return _no_address()
    shop = network_range(system, here)
    if not shop:
        return Finding("problem", [Check("problem", f"Couldn't find the network range for {here}")], problem=(
            f"ip -4 route shows no shop network for {here}. Check the server's network settings, then "
            "choose Check again."))
    port = (settings(system) or {}).get("OPEN_ERP_PORT", "8443")
    added = system.run(command("ufw", "show", "added"))
    if added.code == 127:
        return Finding("problem", [Check("problem", "ufw isn't installed")],
                       problem="The firewall program is missing. Install it with  apt install ufw, then Check again.")
    rules = {line.strip() for line in added.output.splitlines()}
    wanted = (("ufw", "allow", "OpenSSH"), ("ufw", "allow", "from", shop, "to", "any", "port", port, "proto", "tcp"))
    missing = [rule for rule in wanted if " ".join(rule) not in rules]
    active = "Status: active" in system.run(command("ufw", "status")).output
    checks = [
        Check("not_set_up" if wanted[0] in missing else "ok", "SSH allowed, so this window stays connected"),
        Check("not_set_up" if wanted[1] in missing else "ok", f"Open ERP's port {port} open to {shop} only"),
        Check("ok" if active else "not_set_up", "Firewall on" if active else "Firewall off"),
    ]
    questions = [] if active else [Question("firewall", "Turn on the firewall", (
        f"Turn on the firewall? SSH stays open, so this window keeps working, and Open ERP answers only PCs on "
        f"{shop}. PostgreSQL stays closed to the network. Tailscale, if you add it, has its own rules."),
        confirm=True)]
    return Finding(_worst(checks), checks, questions, {"missing": missing, "active": active})


def plan_firewall(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status == "ok" or finding.problem:
        return []
    # --force skips ufw's "may disrupt existing ssh connections" question; the SSH rule comes first.
    enable = [] if finding.facts["active"] else [command("ufw", "--force", "enable")]
    return [command(*rule) for rule in finding.facts["missing"]] + enable


# Step 12 ------------------------------------------------------------------------------------

UNITS = ("open-erp-api.service", "open-erp-backup.service", "open-erp-backup.timer")


def _compatibility(host: str, port: str, *, retry: bool = False) -> Command:
    waiting = ("--retry", "10", "--retry-connrefused", "--retry-delay", "1") if retry else ("--max-time", "10")
    return command("curl", "--silent", "--show-error", *waiting, "--cacert", f"{TLS}/shop-ca.crt",
                   f"https://{host}:{port}/v1/compatibility")


def check_service(system: System) -> Finding:
    values = settings(system)
    if values is None:
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the server settings (step 10)")],
                       problem="The server needs its settings file. Finish step 10 first.")
    if not system.exists(f"{TLS}/server.pem"):
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the HTTPS certificate (step 9)")],
                       problem="The server needs its HTTPS certificate. Finish step 9 first.")
    host, port = values.get("OPEN_ERP_PILOT_HOST", ""), values.get("OPEN_ERP_PORT", "8443")
    stale = any(system.read(f"/etc/systemd/system/{unit}") != system.read(f"{CODE}/packaging/linux/{unit}")
                for unit in UNITS)
    api, timer = unit_state(system, "open-erp-api"), unit_state(system, "open-erp-backup.timer")
    enabled = system.run(command("systemctl", "is-enabled", "open-erp-api", "open-erp-backup.timer")).output.split()
    checks = [
        Check("not_set_up" if stale else "ok", "Service files from this release" if not stale else
              "Service files not installed yet" if not api else "Service files differ from this release"),
        Check("ok" if api == "active" else "not_set_up" if not api else "problem" if api == "failed" else "attention",
              f"The API is {api or 'not installed'}"),
        Check("ok" if timer == "active" else "not_set_up", f"Nightly backup timer {timer or 'not installed'}"),
        Check("ok" if enabled == ["enabled", "enabled"] else "not_set_up",
              "Both start with the server" if enabled == ["enabled", "enabled"] else "Not started with the server yet"),
    ]
    facts = {"stale": stale, "running": api == "active", "host": host, "port": port}
    if _worst(checks) == "ok":
        answer = system.run(_compatibility(host, port))
        if answer.ok and "api_version" in answer.output:
            checks.append(Check("ok", f"The API answers over checked HTTPS at https://{host}:{port}"))
        else:
            checks.append(Check("problem", "The API runs but doesn't answer over HTTPS"))
            return Finding("problem", checks, facts=facts, problem=(
                f"{answer.output.strip() or 'No answer.'}\n\nThe API's log says why:\n"
                "  journalctl -u open-erp-api -n 50 --no-pager\n\nIt can take a few seconds to start; "
                "choose Check again."))
    return Finding(_worst(checks), checks, facts=facts)


def plan_service(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    facts = finding.facts
    if finding.status == "ok" or finding.problem:
        return []
    commands = []
    if facts["stale"]:
        commands += [command("cp", *(f"packaging/linux/{unit}" for unit in UNITS), "/etc/systemd/system/",
                             cwd=CODE),
                     command("systemctl", "daemon-reload")]
    commands.append(command("systemctl", "enable", "--now", "open-erp-api", "open-erp-backup.timer"))
    if facts["stale"] and facts["running"]:
        commands.append(command("systemctl", "restart", "open-erp-api"))
    return commands + [_compatibility(facts["host"], facts["port"], retry=True)]


# Step 13 ------------------------------------------------------------------------------------

# The active accounts, then the PCs signed in now. Signing out deletes a PC's row, so only the PCs
# signed in now show. to_jsonb reads the device name also on servers from before that column.
PCS_QUERY = (
    "SELECT (SELECT count(*) FROM erp_user_accounts WHERE active = 1) || '|' || count(s.id) || '|' || "
    "COALESCE(string_agg(DISTINCT COALESCE(to_jsonb(s)->>'device_name', 'a PC') || ' as ' || a.username, ', '), '') "
    "FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id = s.account_id "
    "WHERE s.expires_at::timestamptz > now() AND a.active = 1"
)


def _waiting_for_server() -> Finding:
    return Finding("not_set_up", [Check("not_set_up", "Waiting for the server to start (step 12)")],
                   problem="This needs the running server. Finish step 12 first.")


def check_pcs(system: System) -> Finding:
    if unit_state(system, "open-erp-api") != "active":
        return _waiting_for_server()
    result = system.run(_psql(PCS_QUERY, "open_erp"))
    fields = result.text.split("|", 2)
    if not result.ok or len(fields) < 3:
        return Finding("problem", [Check("problem", "Couldn't read the server's accounts")], problem=(
            f"PostgreSQL didn't answer the check as expected. It said:\n{result.text or '(nothing)'}"))
    accounts, signed_in, pcs = fields
    checks = [Check("ok", f"Signed in now: {pcs}") if signed_in != "0" else
              Check("not_set_up", "No PC is signed in right now")]
    if accounts == "1":
        checks.append(Check("info", "Only the setup administrator's account so far"))
    else:
        checks.append(Check("info", f"{accounts} accounts on the server"))
    here = address(system)
    code = "" if here.startswith("<") else connection_code(system, here)
    if code:
        checks += [Check("info", "Connection code for the PCs. It isn't secret. Press c to copy it:"),
                   Check("info", code)]
    if signed_in != "0":
        return Finding("ok", checks, facts={"code": code})
    return Finding("not_set_up", checks, facts={"code": code}, problem=(
        "On a PC, start Open ERP and open the Private Server tab. Choose Connection Code..., paste the code "
        "(c copies it) and choose Check Code, then Continue to Sign In with the account from step 7. Add "
        "everyone else there: Administration > Users & Permissions > Accounts.\n\n"
        "Then press r here. This step shows ✓ while a PC is signed in."))


# Step 14 ------------------------------------------------------------------------------------

BACKUPS = FOLDERS[1]
# The name holds the UTC time it was made, as in open-erp-20270104-083012-<letters>.dump.
BACKUP_NAME = re.compile(r"^open-erp-(\d{8}-\d{6})-\w+\.dump$")
PAIRED = "/etc/systemd/system/open-erp-backup.service.d/workspace-backup.conf"


def newest_backup_age(system: System) -> float | None:
    """How many hours ago the newest backup was made, or None when there is none."""
    made = [datetime.strptime(found.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
            for name in system.list(BACKUPS) if (found := BACKUP_NAME.match(name))]
    if not made:
        return None
    return (datetime.now(timezone.utc) - max(made)).total_seconds() / 3600


def check_backups(system: System) -> Finding:
    if unit_state(system, "open-erp-backup.timer") != "active":
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the nightly backup timer (step 12)")],
                       problem="The nightly backup starts with the server. Finish step 12 first.")
    job = unit_state(system, "open-erp-backup.service")
    if job in ("active", "activating"):
        return Finding("attention", [Check("attention", "A backup is running now")],
                       problem="A backup is running now. Wait a minute, then choose Check again.")
    paired = system.exists(PAIRED)
    checks = [Check("problem", "The last backup failed")] if job == "failed" else []
    hours = newest_backup_age(system)
    if hours is None:
        checks.append(Check("not_set_up", "No backup yet"))
    else:
        age = "made in the last hour" if hours < 1 else f"{hours:.0f} hours old" if hours < 48 else \
            f"{hours / 24:.0f} days old"
        checks.append(Check("ok" if hours < 26 else "attention", f"Newest backup {age}"))
    checks.append(Check("info", "Database and documents, checked by restoring them" if paired else
                                "Database only: documents aren't in the nightly backup (guide: “Optional local "
                                "Restic backup”)"))
    upcoming = system.run(command("systemctl", "show", "-p", "NextElapseUSecRealtime", "--value",
                                  "open-erp-backup.timer")).text
    if upcoming:
        checks.append(Check("info", f"Next backup: {upcoming}"))
    checks.append(Check("info", "Backups stay on this server: copy them somewhere else regularly"))
    status = _worst(checks)
    questions = [Question("backup", "Back up now", (
        "Run a backup now? It pauses the API for a few seconds, so anyone saving just then waits a moment."),
        confirm=True)] if paired and status != "ok" else []
    return Finding(status, checks, questions, {"paired": paired})


def plan_backups(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status == "ok" or finding.problem:
        return []
    # The paired backup reports only to the journal, where "Verified local snapshot" shows it worked.
    journal = [command("journalctl", "-u", "open-erp-backup", "-n", "50", "--no-pager")] if finding.facts["paired"] \
        else []
    return [command("systemctl", "start", "open-erp-backup"), *journal, command("ls", "-lh", BACKUPS),
            command("systemctl", "list-timers", "open-erp-backup.timer", "--no-pager")]


# Step 15 ------------------------------------------------------------------------------------

BOOT_ID = "/proc/sys/kernel/random/boot_id"
# The boot the restart test started from. Any later boot shows whether everything came back by itself.
RESTART_MARK = "/var/lib/open-erp-setup/restart-test"


def check_restart(system: System) -> Finding:
    api = unit_state(system, "open-erp-api")
    mark, boot = ((system.read(path) or "").strip() for path in (RESTART_MARK, BOOT_ID))
    if not mark or mark == boot:
        if api != "active":
            return _waiting_for_server()
        return Finding("not_set_up", [Check("not_set_up", "Waiting for the restart" if mark else
                                            "Not restarted since the setup")], [
            Question("restart_test", "Restart the server", (
                "Restart the server now? First sign out and close Open ERP on every PC: one left open shows "
                "“did not answer” while the server restarts. These screens close first. After a minute or two, "
                "connect again with ssh and run  sudo open-erp-setup  to see the result."), confirm=True)])
    values = settings(system) or {}
    answer = system.run(_compatibility(values.get("OPEN_ERP_PILOT_HOST", ""), values.get("OPEN_ERP_PORT", "8443")))
    answering = answer.ok and "api_version" in answer.output
    timer = unit_state(system, "open-erp-backup.timer")
    firewall = "Status: active" in system.run(command("ufw", "status")).output
    online = cluster(system) == "online"
    checks = [
        Check("ok", "The server restarted since the test began"),
        Check("ok" if online else "problem", "PostgreSQL 17 came back" if online else "PostgreSQL 17 isn't running"),
        Check("ok" if api == "active" else "problem", "The API came back" if api == "active" else
              f"The API is {api or 'not installed'}"),
        Check("ok" if answering else "problem",
              "The API answers over checked HTTPS" if answering else "The API doesn't answer over HTTPS"),
        Check("ok" if timer == "active" else "problem", "Nightly backup timer on" if timer == "active" else
              f"Nightly backup timer {timer or 'not installed'}"),
        Check("ok" if firewall else "problem", "Firewall on" if firewall else "Firewall off"),
    ]
    if _worst(checks) == "ok":
        return Finding("ok", checks + [Check("info", "Connect from a PC again (step 13) to finish the test")])
    return Finding("problem", checks, problem=(
        "Something didn't come back by itself after the restart. The steps above check and fix each part; "
        "for the API, its log says why:\n  journalctl -b -u open-erp-api -n 50 --no-pager"))


def plan_restart(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.status == "ok" or finding.problem:
        return []
    return [command("install", "-D", "-m", "644", BOOT_ID, RESTART_MARK), RESTART]


# When a command fails -----------------------------------------------------------------------

HINTS = (
    ("Could not get lock", "Ubuntu is installing its own updates in the background. Wait a few minutes, "
                           "then choose Retry."),
    ("Temporary failure resolving", "The server can't reach the internet. Check its network cable, then Retry."),
    ("No space left on device", "The disk is full. Free some space, then Retry."),
    ("is not marked as an Open ERP document folder",
     f"This workspace already has a document folder. Copy it from the PC, or just its hidden {MARKER} file, "
     "into your home folder on the server, then Retry."),
    ("is older than work saved on", "This copy is older than the newest work. Let Google Drive finish on the PC, "
                                    "copy the file again, then Retry."),
    ("Failed to connect to", "The API isn't answering. Its log says why: journalctl -u open-erp-api -n 50 "
                             "--no-pager. Fix that, then Retry."),
    ("no alternative certificate subject name", "The certificate is for another address. Run step 9 again, "
                                                "then Retry."),
    ("SSL certificate problem", "The API shows a certificate the shop's authority didn't make. Run step 9 "
                                "again, then Retry."),
    ("Job for open-erp-backup.service failed", "The backup failed. Its log says why: journalctl -u "
                                               "open-erp-backup -n 50 --no-pager. Fix that, then Retry."),
)


def hint(lines: list[str]) -> str:
    """Plain-language advice for a failed command's output, or '' when nothing familiar shows."""
    for pattern, advice in HINTS:
        if any(pattern in line for line in lines):
            return advice
    return ""


STEPS = (
    Step(1, "Ubuntu", "Checks Ubuntu 24.04, sets the time zone and installs the updates.",
         "1. Install Ubuntu Server", check_ubuntu, plan_ubuntu),
    Step(2, "PostgreSQL 17", "Installs the database server from the PostgreSQL project's own packages.",
         "2. Install PostgreSQL 17", check_postgres, plan_postgres),
    Step(3, "Account and folders", "Creates Open ERP's own Linux account, its database and its folders.",
         "3. Create Open ERP's account, database and folders", check_account, plan_account),
    Step(4, "Open ERP", "Installs the server parts of this release in their own Python.",
         "4. Download and install Open ERP", check_code, plan_code),
    Step(5, "Connect the database", "Saves the database connection in the openerp account's settings.",
         "5. Connect Open ERP to its database", _guide_setup_only(check_connection), plan_connection),
    Step(6, "Move the workspace", "Moves the shop's workspace file from the PCs into the server's database.",
         "6. Move the shop's workspace onto the server", _guide_setup_only(check_workspace), plan_workspace),
    Step(7, "First administrator", "Creates the server's first account, gives it the Admin role and links it "
         "to your employee record.", "7. Create the first administrator", _guide_setup_only(check_admin),
         plan_admin),
    Step(8, "Document folder", "Puts the shop's document folder on the server and registers it.",
         "8. Copy the document folder", _guide_setup_only(check_documents), plan_documents),
    Step(9, "HTTPS certificate", "Makes the certificate the PCs check, and the connection code they paste.",
         "9. Make the HTTPS certificate", check_certificate, plan_certificate),
    Step(10, "Server settings", "Fills in the server's address and backup connection in its settings file.",
         "10. Fill in the server settings", _guide_setup_only(check_settings), plan_settings),
    Step(11, "Firewall", "Keeps SSH open, opens Open ERP's port to the shop network only and turns the firewall on.",
         "11. Turn on the firewall", check_firewall, plan_firewall),
    Step(12, "Start the server", "Installs the API and nightly backup services, starts them and checks HTTPS.",
         "12. Start the server", check_service, plan_service),
    Step(13, "Connect the PCs", "Shows the connection code and waits for a PC to sign in. The rest happens on "
         "the PC.", "13. Connect the PCs", _guide_setup_only(check_pcs)),
    Step(14, "Backups", "Runs a backup now and shows the newest one and the next nightly run.",
         "14. Check the backups", check_backups, plan_backups),
    Step(15, "Restart test", "Restarts the server, then checks that everything came back by itself.",
         "15. Restart test", check_restart, plan_restart),
)
