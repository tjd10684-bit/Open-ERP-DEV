"""The install steps run the guide's commands, only the ones still needed, and leave foreign data alone."""

import ast
import hashlib
import re
import sys
from pathlib import Path

import pytest

from open_erp_setup import facts, look, steps
from open_erp_setup.demo import CA_BYTES, CONNECTION_ID, DemoSystem
from open_erp_setup.system import RealSystem, Result, command

REPO = Path(__file__).resolve().parents[3]
PIP = f"{steps.VENV}/bin/pip"
AS_OPENERP = " ".join(steps.AS_OPENERP)
PY = " ".join(steps.OPENERP_PYTHON)
PASSWORD = "correct horse battery "
ANSWERS = {"zone": "America/Chicago", "move": "yes", "username": "owner", "password": PASSWORD,
           "password2": PASSWORD, "employee": "7", "copy": "yes", "firewall": "yes"}
UNITS = "packaging/linux/open-erp-api.service packaging/linux/open-erp-backup.service " \
        "packaging/linux/open-erp-backup.timer"
CACERT = f"--cacert {steps.TLS}/shop-ca.crt https://192.168.1.50:8443/v1/compatibility"
# docs/linux-server-install.md steps 1-15 on a new server, without the guide's sudo. The admin tool
# gets --answers-stdin so the screens can type the answers the guide types by hand, sed fills in
# the settings the guide has you type in nano, ufw --force skips ufw's own "Proceed?", and restarts wait a few
# seconds so the screens can close first.
GUIDE_COMMANDS = [
    "timedatectl set-timezone America/Chicago",
    "apt-get update",
    "apt-get full-upgrade -y",
    "systemd-run --on-active=10 --unit=open-erp-setup-restart systemctl reboot",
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
    f"install -o openerp -g openerp -m 600 /home/you/Shop.sqlite3 {steps.MOVED}",
    f"install -o openerp -g openerp -m 600 /home/you/Shop.open-erp-stamp.json {steps.MOVED_STAMP}",
    f"{PY} erp_api.server_migration check {steps.MOVED}",
    f"{PY} erp_api.server_migration move {steps.MOVED}",
    f"{PY} erp_api.auth_admin --answers-stdin",
    f"{PY} erp_api.auth_admin --answers-stdin --role admin",
    f"{PY} erp_api.auth_admin --answers-stdin --employee",
    "cp -a /home/you/documents-copy/. /srv/open-erp/documents/",
    "chown -R openerp:openerp /srv/open-erp/documents",
    f"{PY} erp_api.server_pilot --document-folder /srv/open-erp/documents",
    "bash packaging/linux/make-certificates.sh 192.168.1.50",
    f"install -m 640 -g openerp packaging/linux/api.env.example {steps.ENV}",
    "sed -i -e 's|^OPEN_ERP_BIND_ADDRESS=.*|OPEN_ERP_BIND_ADDRESS=192.168.1.50|' "
    "-e 's|^OPEN_ERP_PILOT_HOST=.*|OPEN_ERP_PILOT_HOST=192.168.1.50|' "
    f"-e 's|^OPEN_ERP_BACKUP_CONNECTION=.*|OPEN_ERP_BACKUP_CONNECTION={CONNECTION_ID}|' {steps.ENV}",
    "ufw allow OpenSSH",
    "ufw allow from 192.168.1.0/24 to any port 8443 proto tcp",
    "ufw --force enable",
    f"cp {UNITS} /etc/systemd/system/",
    "systemctl daemon-reload",
    "systemctl enable --now open-erp-api open-erp-backup.timer",
    f"curl --silent --show-error --retry 10 --retry-connrefused --retry-delay 1 {CACERT}",
    "systemctl start open-erp-backup",
    "ls -lh /srv/open-erp/backups",
    "systemctl list-timers open-erp-backup.timer --no-pager",
    f"install -D -m 644 {steps.BOOT_ID} {steps.RESTART_MARK}",
    "systemd-run --on-active=10 --unit=open-erp-setup-restart systemctl reboot",
]


def run_plan(system, step, answers):
    finding = step.check(system)
    for cmd in step.plan(finding, answers):
        assert system.stream(cmd, lambda line: None) == 0, cmd.shown()
    return step.check(system)


def test_a_new_server_runs_the_guides_commands_once():
    system = DemoSystem(delay=0)
    for step in steps.STEPS:
        if step.number == 13:
            # The rest of step 13 happens on a PC, which signs in with the step 7 account.
            assert step.check(system).status == "not_set_up"
            system.state["sessions"].append("OFFICE-PC as owner")
        if step.number == 15:
            assert [question.key for question in step.check(system).questions] == ["restart_test"]
        finding = run_plan(system, step, ANSWERS)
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
    # The script and the unit files are read from the code folder.
    assert places[("bash", "packaging/linux/make-certificates.sh", "192.168.1.50")] == steps.CODE
    assert places[("cp", *UNITS.split()[:3])] == steps.CODE
    # The password is typed into the admin tool, never shown or logged.
    assert [cmd.answer for cmd in system.ran if cmd.answer] == [
        f"owner\n{PASSWORD}\n", f"owner\n{PASSWORD}\n", "owner\n7\n"]
    assert PASSWORD.strip() not in "\n".join(system.logged)


def test_a_set_up_server_needs_nothing():
    system = DemoSystem(finished=True, delay=0)
    for step in steps.STEPS:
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


def empty_server():
    """Steps 1-5 done, nothing moved yet and nothing copied from a PC."""
    system = DemoSystem(finished=True, delay=0)
    system.state.update(copied=set(), installed=set(), tables=0, admin="", roles="", employee="",
                        marker=False, registered=False)
    return system


def test_the_move_waits_for_the_workspace_file_and_says_how_to_copy_it():
    system = empty_server()
    finding = steps.STEPS[5].check(system)
    assert finding.status == "not_set_up" and steps.STEPS[5].plan(finding, {}) == []
    assert "scp Shop.sqlite3 Shop.open-erp-stamp.json you@192.168.1.50:" in finding.problem
    # Steps 7 and 8 wait for the move.
    assert "step 6" in steps.STEPS[6].check(system).problem
    assert "step 6" in steps.STEPS[7].check(system).problem


def test_a_workspace_copied_while_open_is_not_moved():
    system = empty_server()
    system.state["copied"] = {"Shop.sqlite3", "Shop.open-erp-in-use.json"}
    finding = steps.STEPS[5].check(system)
    assert finding.status == "problem" and "Close Open ERP there" in finding.problem
    assert steps.STEPS[5].plan(finding, {"move": "yes"}) == []


def test_a_move_without_a_stamp_clears_an_old_one():
    system = empty_server()
    system.state["copied"] = {"Shop.sqlite3"}
    finding = steps.STEPS[5].check(system)
    assert [cmd.shown() for cmd in steps.STEPS[5].plan(finding, {"move": "yes"})][1] == f"rm -f {steps.MOVED_STAMP}"


def test_an_administrator_without_a_role_gets_one_and_a_new_password():
    system = DemoSystem(finished=True, delay=0)
    system.state.update(roles="", employee="")
    finding = steps.STEPS[6].check(system)
    assert [question.key for question in finding.questions] == ["password", "password2", "employee"]
    # Blank employee number: linked later from a PC.
    plan = steps.STEPS[6].plan(finding, {"password": PASSWORD, "password2": PASSWORD, "employee": ""})
    assert [cmd.shown() for cmd in plan] == [f"{PY} erp_api.auth_admin --answers-stdin --role admin"]
    assert plan[0].answer == f"owner\n{PASSWORD}\n"


def test_accounts_still_in_the_0_4_layout_are_read_from_the_old_role_column():
    system = DemoSystem(finished=True, delay=0)
    system.state["role_column"] = "role"
    finding = steps.STEPS[6].check(system)
    assert finding.status == "ok"
    assert [check.text for check in finding.checks][:3] == [
        "Setup administrator owner",
        "Accounts still use the Open ERP 0.4 layout; the server updates it the next time someone signs in",
        "Business roles: admin"]


def test_an_account_check_psql_refuses_is_a_problem_and_changes_nothing():
    system = DemoSystem(finished=True, delay=0)
    run = system.run
    system.run = lambda cmd: (Result(1, "ERROR:  permission denied for table erp_user_accounts\n")
                              if "FROM erp_user_accounts a" in cmd.shown() else run(cmd))
    finding = steps.STEPS[6].check(system)
    assert finding.status == "problem"
    assert "permission denied for table erp_user_accounts" in finding.problem
    assert [check.text for check in finding.checks] == ["Couldn't read the server's accounts"]
    assert steps.STEPS[6].plan(finding, {}) == []


def test_a_server_whose_api_uses_another_database_is_explained_not_changed():
    # Like a server left from a by-hand rehearsal: api.env's APPDATA sends the API to another database.
    system = DemoSystem(finished=True, delay=0)
    profile = "/srv/open-erp/rehearsal/profile"
    system.state["env"]["APPDATA"] = profile
    system.state["files"][f"{profile}/Open ERP/databases.json"] = (
        '{"default": "postgresql:r", "servers": [{"credential_id": "postgresql:r", "database": "open_erp_r"}]}')
    for number in (5, 6, 7, 8, 10):
        step = steps.STEPS[number - 1]
        finding = step.check(system)
        assert finding.status == "problem", number
        assert [check.text for check in finding.checks] == ["Custom setup: the API uses database open_erp_r"]
        assert f"APPDATA in {steps.ENV}" in finding.problem
        assert step.plan(finding, {"change": "yes"}) == []
    assert facts.Fact("Setup", "custom: the API uses database open_erp_r", "attention") in facts.server_status(system)


def test_a_document_copy_without_its_marker_is_not_used():
    system = DemoSystem(finished=True, delay=0)
    system.state.update(marker=False, registered=False, copied={"documents-copy"})
    finding = steps.STEPS[7].check(system)
    assert finding.status == "problem" and "ls -a /home/you/documents-copy" in finding.problem
    assert steps.STEPS[7].plan(finding, {}) == []


def test_a_shop_without_documents_gets_an_empty_folder():
    system = empty_server()
    system.state["tables"] = 212
    finding = steps.STEPS[7].check(system)
    assert any('scp -r "Shop documents" you@192.168.1.50:documents-copy' in check.text for check in finding.checks)
    assert [question.key for question in finding.questions] == ["empty"]
    assert run_plan(system, steps.STEPS[7], {"empty": "yes"}).status == "ok"
    assert [cmd.shown() for cmd in system.ran] == [
        f"{PY} erp_api.server_pilot --document-folder /srv/open-erp/documents"]


def test_the_connection_code_holds_the_address_and_the_shop_certificates_fingerprint():
    system = DemoSystem(finished=True, delay=0)
    fingerprint = hashlib.sha256(CA_BYTES).hexdigest()
    finding = steps.STEPS[8].check(system)
    assert finding.checks[-1].text == f"open-erp://192.168.1.50:8443?ca-sha256={fingerprint}"
    # Port 443 is left out, as in an https:// address.
    system.state["env"]["OPEN_ERP_PORT"] = "443"
    assert steps.connection_code(system, "192.168.1.50") == f"open-erp://192.168.1.50?ca-sha256={fingerprint}"


def test_a_certificate_running_out_is_made_again_without_asking():
    system = DemoSystem(finished=True, delay=0)
    system.state["expiring"] = True
    finding = steps.STEPS[8].check(system)
    assert finding.status == "attention" and finding.questions == []
    assert [cmd.shown() for cmd in steps.STEPS[8].plan(finding, {})] == [
        "bash packaging/linux/make-certificates.sh 192.168.1.50", "systemctl try-restart open-erp-api"]


def test_a_server_on_a_new_address_gets_a_new_certificate_and_settings():
    old = "192.168.1.60"
    system = DemoSystem(finished=True, delay=0, address="192.168.1.77")
    system.state["cert"] = old
    system.state["env"].update(OPEN_ERP_BIND_ADDRESS=old, OPEN_ERP_PILOT_HOST=old)
    certificate = steps.STEPS[8].check(system)
    assert [question.key for question in certificate.questions] == ["renew"]
    assert "for 192.168.1.60, but the server's address is now 192.168.1.77" in certificate.checks[0].text
    # Hand-typed values are only replaced after asking.
    settings = steps.STEPS[9].check(system)
    assert [question.key for question in settings.questions] == ["change"]
    assert [check.text for check in settings.checks if check.status == "attention"] == [
        f"OPEN_ERP_BIND_ADDRESS: {old} → 192.168.1.77", f"OPEN_ERP_PILOT_HOST: {old} → 192.168.1.77"]
    for step in steps.STEPS[8:10]:
        assert run_plan(system, step, {}).status == "ok"
    assert [cmd.shown() for cmd in system.ran] == [
        "bash packaging/linux/make-certificates.sh 192.168.1.77",
        "systemctl try-restart open-erp-api",
        "sed -i -e 's|^OPEN_ERP_BIND_ADDRESS=.*|OPEN_ERP_BIND_ADDRESS=192.168.1.77|' "
        f"-e 's|^OPEN_ERP_PILOT_HOST=.*|OPEN_ERP_PILOT_HOST=192.168.1.77|' {steps.ENV}",
        "systemctl try-restart open-erp-api",
    ]
    assert steps.STEPS[11].check(system).status == "ok"


def test_a_missing_setting_is_added_to_the_file():
    system = DemoSystem(finished=True, delay=0)
    del system.state["env"]["OPEN_ERP_BACKUP_CONNECTION"]
    finding = steps.STEPS[9].check(system)
    assert finding.questions == []
    assert [cmd.argv for cmd in steps.STEPS[9].plan(finding, {})][0] == (
        "sed", "-i", "-e", f"$a OPEN_ERP_BACKUP_CONNECTION={CONNECTION_ID}", steps.ENV)


def test_the_firewall_keeps_ssh_open_and_opens_the_port_to_the_shop_only():
    system = DemoSystem(finished=True, delay=0)
    system.state.update(rules={"ufw allow OpenSSH"}, firewall=False)
    finding = steps.STEPS[10].check(system)
    assert [question.key for question in finding.questions] == ["firewall"]
    assert [cmd.shown() for cmd in steps.STEPS[10].plan(finding, {"firewall": "yes"})] == [
        "ufw allow from 192.168.1.0/24 to any port 8443 proto tcp", "ufw --force enable"]


def test_the_server_starts_after_its_certificate_and_settings_and_restarts_for_new_service_files():
    system = DemoSystem(finished=True, delay=0)
    system.state.update(env=None)
    assert "step 10" in steps.STEPS[11].check(system).problem
    system = DemoSystem(finished=True, delay=0)
    system.state.update(cert="")
    assert "step 9" in steps.STEPS[11].check(system).problem
    system = DemoSystem(finished=True, delay=0)
    system.state.update(units=False)
    shown = [cmd.shown() for cmd in steps.STEPS[11].plan(steps.STEPS[11].check(system), {})]
    assert shown[1:4] == ["systemctl daemon-reload", "systemctl enable --now open-erp-api open-erp-backup.timer",
                          "systemctl restart open-erp-api"]


def test_an_api_that_runs_but_does_not_answer_says_where_to_look():
    system = DemoSystem(finished=True, delay=0)
    system.state["cert"] = "192.168.1.60"
    finding = steps.STEPS[11].check(system)
    assert finding.status == "problem" and steps.STEPS[11].plan(finding, {}) == []
    assert "no alternative certificate subject name" in finding.problem
    assert "journalctl -u open-erp-api" in finding.problem


def test_step_13_waits_for_a_pc_to_sign_in_and_offers_the_connection_code():
    system = DemoSystem(finished=True, delay=0)
    system.state["sessions"] = []
    finding = steps.STEPS[12].check(system)
    assert finding.status == "not_set_up" and "Connection Code..." in finding.problem
    assert finding.facts["code"] == steps.connection_code(system, "192.168.1.50")
    system.state["sessions"] = ["OFFICE-PC as owner", "SHOP-PC as sam"]
    finding = steps.STEPS[12].check(system)
    assert finding.status == "ok" and finding.checks[0].text == "Signed in now: OFFICE-PC as owner, SHOP-PC as sam"
    assert finding.facts["code"]


def test_a_failed_or_old_backup_is_run_again_and_a_database_only_backup_says_so():
    system = DemoSystem(finished=True, delay=0)
    finding = steps.STEPS[13].check(system)
    assert finding.status == "ok"
    assert any("Database only" in check.text for check in finding.checks)
    system.state["backup"] = "failed"
    finding = steps.STEPS[13].check(system)
    assert finding.status == "problem" and finding.questions == []
    assert [cmd.shown() for cmd in steps.STEPS[13].plan(finding, {})][0] == "systemctl start open-erp-backup"
    system.state.update(backup="", backups=[f"open-erp-20250101-073005-{'a' * 32}.dump"], paired=True)
    finding = steps.STEPS[13].check(system)
    # The paired backup pauses the API for a moment, so it asks first and shows its journal.
    assert finding.status == "attention" and [question.key for question in finding.questions] == ["backup"]
    assert "journalctl -u open-erp-backup -n 50 --no-pager" in [cmd.shown() for cmd in
                                                                steps.STEPS[13].plan(finding, {})]
    assert "journalctl -u open-erp-backup" in steps.hint([
        "Job for open-erp-backup.service failed because the control process exited with error code."])


def test_the_restart_test_restarts_once_then_checks_what_came_back():
    system = DemoSystem(finished=True, delay=0)
    system.state["files"].clear()
    finding = steps.STEPS[14].check(system)
    assert finding.status == "not_set_up" and finding.questions[0].confirm
    for cmd in steps.STEPS[14].plan(finding, {}):
        system.stream(cmd, lambda line: None)
    # The server came back with the backup timer stopped.
    system.state["timer"] = "inactive"
    finding = steps.STEPS[14].check(system)
    assert finding.status == "problem" and steps.STEPS[14].plan(finding, {}) == []
    assert "Nightly backup timer inactive" in [check.text for check in finding.checks]
    system.state["timer"] = "active"
    assert steps.STEPS[14].check(system).status == "ok"


def test_passwords_keep_their_spaces_and_must_match():
    password, again = steps._password_questions("?")
    assert password.problem("too short") == "Use at least 12 characters."
    # Spaces are part of a password, so they count.
    assert password.problem("  too short ") is None
    assert password.problem(PASSWORD) is None
    assert again.problem(PASSWORD.strip(), {"password": PASSWORD})
    assert again.problem(PASSWORD, {"password": PASSWORD}) is None
    assert steps._employee_question().problem("") is None


def test_the_time_zone_must_be_one_the_server_knows():
    question = steps.STEPS[0].check(DemoSystem(delay=0)).questions[0]
    assert question.key == "zone"
    assert question.problem("america/chicago")
    assert question.problem("  ")
    assert question.problem("America/Chicago") is None


def test_familiar_failures_get_plain_advice():
    assert "Wait a few minutes" in steps.hint(["Reading package lists...", "E: Could not get lock /var/lib/dpkg"])
    assert "journalctl" in steps.hint(["curl: (7) Failed to connect to 192.168.1.50 port 8443 after 0 ms"])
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
