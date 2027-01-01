"""The install steps run the guide's commands, only the ones still needed, and leave foreign data alone."""

import ast
import re
import sys
from pathlib import Path

import pytest

from open_erp_setup import look, steps
from open_erp_setup.demo import CONNECTION_ID, DemoSystem
from open_erp_setup.system import RealSystem, command

REPO = Path(__file__).resolve().parents[3]
INSTALL = steps.STEPS[:5]
PIP = f"{steps.VENV}/bin/pip"
AS_OPENERP = " ".join(steps.AS_OPENERP)
# docs/linux-server-install.md steps 1-5 on a new server, without the guide's sudo.
GUIDE_COMMANDS = [
    "timedatectl set-timezone America/Chicago",
    "apt-get update",
    "apt-get full-upgrade -y",
    "systemctl reboot",
    "apt-get install -y postgresql-common",
    f"{steps.PGDG_SCRIPT} -y",
    "apt-get install -y postgresql-17 python3-venv git",
    "pg_lsclusters",
    "adduser --system --group --home /var/lib/open-erp openerp",
    "chmod 750 /var/lib/open-erp",
    "sudo -u postgres createuser openerp",
    "sudo -u postgres createdb --owner openerp open_erp",
    "sudo -u openerp psql -d open_erp -c 'SELECT current_user'",
    "mkdir -p /srv/open-erp/documents /srv/open-erp/backups /etc/open-erp",
    "chown openerp:openerp /srv/open-erp/documents /srv/open-erp/backups",
    "chmod 750 /srv/open-erp/documents /srv/open-erp/backups",
    "adduser you openerp",
    f"python3 -m venv {steps.VENV}",
    f"{PIP} install -c packaging/linux/server-constraints.txt setuptools",
    f"{PIP} install --no-build-isolation -r packaging/linux/server-requirements.txt",
    f"{PIP} check",
    f"{AS_OPENERP} save --peer --database open_erp --username openerp",
    f"{AS_OPENERP} show",
]


def run_plan(system, step, answers):
    finding = step.check(system)
    for cmd in step.plan(finding, answers):
        assert system.stream(cmd, lambda line: None) == 0, cmd.shown()
    return step.check(system)


def test_a_new_server_runs_the_guides_commands_once():
    system = DemoSystem(delay=0)
    for step in INSTALL:
        finding = run_plan(system, step, {"zone": "America/Chicago"})
        if step.number == 1:
            # The updates need a restart, which the step asks about before running it.
            assert [question.key for question in finding.questions] == ["restart"]
            finding = run_plan(system, step, {"restart": "yes"})
        assert finding.status == "ok", (step.title, finding.checks)
        assert step.plan(finding, {}) == []
    assert [cmd.shown() for cmd in system.ran] == GUIDE_COMMANDS
    places = {cmd.argv[:4]: cmd.cwd for cmd in system.ran}
    # postgres can't read root's folder, and pip and the server read paths relative to the code.
    assert places[("sudo", "-u", "postgres", "createdb")] == "/tmp"
    assert places[(PIP, "install", "--no-build-isolation", "-r")] == steps.CODE
    assert places[steps.AS_OPENERP[:4]] == steps.CODE
    assert steps.STEPS[4].check(system).checks[1].text.endswith(CONNECTION_ID)


def test_a_set_up_server_needs_nothing():
    system = DemoSystem(finished=True, delay=0)
    for step in INSTALL:
        finding = step.check(system)
        assert finding.status == "ok", (step.title, finding.checks)
        assert step.plan(finding, {}) == []


def test_a_database_someone_else_owns_is_left_alone():
    system = DemoSystem(finished=True, delay=0)
    system.state["owner"] = "postgres"
    finding = steps.STEPS[2].check(system)
    assert finding.status == "problem" and "belongs to postgres" in finding.problem
    assert steps.STEPS[2].plan(finding, {}) == []


class Debian(DemoSystem):
    def read(self, path):
        return 'PRETTY_NAME="Debian GNU/Linux 12"\nID=debian\nVERSION_ID="12"\n' if path == "/etc/os-release" \
            else super().read(path)


def test_only_ubuntu_24_04_is_set_up():
    finding = steps.STEPS[0].check(Debian(delay=0))
    assert finding.status == "problem" and "Debian GNU/Linux 12" in finding.problem
    assert finding.questions == []


def test_the_time_zone_must_be_one_the_server_knows():
    question = steps.STEPS[0].check(DemoSystem(delay=0)).questions[0]
    assert question.key == "zone"
    assert question.problem("america/chicago")
    assert question.problem("  ")
    assert question.problem("America/Chicago") is None


def test_familiar_failures_get_plain_advice():
    assert "Wait a few minutes" in steps.hint(["Reading package lists...", "E: Could not get lock /var/lib/dpkg"])
    assert steps.hint(["E: Something new"]) == ""


def test_answers_typed_into_a_command_stay_out_of_the_log(tmp_path):
    system = RealSystem(log_path=str(tmp_path / "setup.log"))
    shown = []
    typed = command(sys.executable, "-c", "print(len(input()))", answer="hunter2\n")
    assert system.stream(typed, shown.append) == 0
    assert shown == ["7"]
    log = (tmp_path / "setup.log").read_text(encoding="utf-8")
    assert "print(len(input()))" in log and "(finished with code 0)" in log
    assert "hunter2" not in log


def xterm_256():
    steps_ = (0, 95, 135, 175, 215, 255)
    cube = {(r, g, b) for r in steps_ for g in steps_ for b in steps_}
    return cube | {(level, level, level) for level in range(8, 239, 10)}


def test_every_colour_survives_a_256_colour_terminal():
    source = Path(look.__file__).read_text(encoding="utf-8")
    colours = set(re.findall(r'"#([0-9a-fA-F]{6})"', source))
    assert len(colours) > 10
    palette = xterm_256()
    for colour in colours:
        assert tuple(int(colour[i:i + 2], 16) for i in (0, 2, 4)) in palette, f"#{colour}"


def test_status_words_match_the_desktop():
    tree = ast.parse((REPO / "packages/master-qt/src/master_qt/monitoring.py").read_text(encoding="utf-8"))
    desktop = next(ast.literal_eval(node.value) for node in tree.body
                   if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "STATUS_TEXT")
    assert look.STATUS_TEXT == desktop


@pytest.mark.parametrize(("values", "bottom"), [([0.0], " "), ([0.01], "▁"), ([1.0], "█")])
def test_any_work_shows_in_the_graph(values, bottom):
    assert look.graph(values, 1, 4).plain.splitlines()[-1] == bottom
