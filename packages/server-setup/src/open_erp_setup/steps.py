"""The install steps, in the same order and with the same commands as docs/linux-server-install.md.

Each step first looks at the server (``check``) and says what is already done. ``plan`` then lists
only the commands still needed, so running a step twice is safe. The setup runs as root, so the
guide's ``sudo`` at the start of each command is left off.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .system import Command, System, apt, command

GUIDE = "docs/linux-server-install.md"
CODE = "/opt/open-erp/code"
VENV = "/opt/open-erp/venv"
PGDG_SCRIPT = "/usr/share/postgresql-common/pgdg/apt.postgresql.org.sh"
PGDG_SOURCE = "/etc/apt/sources.list.d/pgdg.sources"
FOLDERS = ("/srv/open-erp/documents", "/srv/open-erp/backups")
HOME = "/var/lib/open-erp"
CONNECTION = re.compile(r"^\* open_erp on \S+:5432 as openerp \(peer sign-in\) - (postgresql:\S+)$", re.M)
SERVER_PYTHON = f"{VENV}/bin/python"
AS_OPENERP = ("sudo", "-u", "openerp", "-H", SERVER_PYTHON, "-m", "erp_api.server_database")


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

    def problem(self, answer: str) -> str | None:
        answer = answer.strip()
        if not answer:
            return "Type an answer, or press Esc to go back."
        if self.choices and answer not in self.choices:
            return f"“{answer}” isn't on the list. Check the spelling, capitals included."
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
    later: bool = False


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
            "restart", "Restart the server", "The server restarts now, which closes this window. Wait a "
            "minute, connect again with ssh and run  sudo open-erp-setup  to carry on.", confirm=True,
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


def plan_ubuntu(finding: Finding, answers: Mapping[str, str]) -> list[Command]:
    if finding.facts.get("reboot"):
        return [command("systemctl", "reboot")]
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

def _psql(query: str) -> Command:
    return command("sudo", "-u", "postgres", "psql", "-XtAc", query, cwd="/tmp")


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


# When a command fails -----------------------------------------------------------------------

HINTS = (
    ("Could not get lock", "Ubuntu is installing its own updates in the background. Wait a few minutes, "
                           "then choose Retry."),
    ("Temporary failure resolving", "The server can't reach the internet. Check its network cable, then Retry."),
    ("No space left on device", "The disk is full. Free some space, then Retry."),
)


def hint(lines: list[str]) -> str:
    """Plain-language advice for a failed command's output, or '' when nothing familiar shows."""
    for pattern, advice in HINTS:
        if any(pattern in line for line in lines):
            return advice
    return ""


# Later steps --------------------------------------------------------------------------------

def _later(number: int, title: str, guide: str) -> Step:
    def check(system: System) -> Finding:
        return Finding("info", [Check("info", f"Coming later. For now, follow “{guide}” in the guide.")])

    return Step(number, title, f"Section {number} of the guide.", guide, check, later=True)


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
         "5. Connect Open ERP to its database", check_connection, plan_connection),
    _later(6, "Move the workspace", "6. Move the shop's workspace onto the server"),
    _later(7, "First administrator", "7. Create the first administrator"),
    _later(8, "Document folder", "8. Copy the document folder"),
    _later(9, "HTTPS certificate", "9. Make the HTTPS certificate"),
    _later(10, "Server settings", "10. Fill in the server settings"),
    _later(11, "Firewall", "11. Turn on the firewall"),
    _later(12, "Start the server", "12. Start the server"),
    _later(13, "Connect the PCs", "13. Connect the PCs"),
    _later(14, "Backups", "14. Check the backups"),
    _later(15, "Restart test", "15. Restart test"),
)
