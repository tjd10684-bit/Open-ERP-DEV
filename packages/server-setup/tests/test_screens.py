"""The setup screens, driven by key presses against the practice server."""

import asyncio

import pytest
from textual.widgets import Input, OptionList, RichLog, Static

from open_erp_setup import app as setup_app
from open_erp_setup import steps
from open_erp_setup.app import AskScreen, DashboardScreen, InstallScreen, ProblemScreen, SetupApp
from open_erp_setup.demo import COPIED, DemoSystem

WIDE = (120, 34)


def play(system, start, script, size=WIDE):
    async def main():
        app = SetupApp(system, start)
        async with app.run_test(size=size) as pilot:
            await settle(app, pilot)
            await script(app, pilot)

    asyncio.run(main())


async def settle(app, pilot):
    # Finishing one worker can start the next (a step re-checks the ones after it).
    for _ in range(3):
        await app.workers.wait_for_complete()
        await pilot.pause()


def install(app):
    return next(screen for screen in app.screen_stack if isinstance(screen, InstallScreen))


def output(app):
    return "\n".join(line.text for line in install(app).query_one("#output", RichLog).lines)


def mark(app, index):
    return install(app).query_one("#steps", OptionList).get_option_at_index(index).prompt.plain[0]


async def run_step(app, pilot, index):
    app.screen.query_one("#steps", OptionList).highlighted = index
    await pilot.press("enter")
    await settle(app, pilot)


def test_welcome_opens_the_install_steps():
    async def script(app, pilot):
        await pilot.press("enter")
        await settle(app, pilot)
        assert isinstance(app.screen, InstallScreen)
        assert [mark(app, index) for index in range(15)] == ["▲", *"——————————————"]

    play(DemoSystem(delay=0), "welcome", script)


def test_the_connection_code_can_be_copied_from_step_9():
    async def script(app, pilot):
        steps_list = app.screen.query_one("#steps", OptionList)
        steps_list.highlighted = 7
        await pilot.pause()
        assert not app.screen.check_action("copy_code", ())
        steps_list.highlighted = 8
        await pilot.pause()
        await pilot.press("c")
        assert app.clipboard.startswith("open-erp://192.168.1.50:8443?ca-sha256=")

    play(DemoSystem(finished=True, delay=0), "install", script)


def test_check_again_finds_the_copied_file_and_passwords_stay_hidden():
    system = DemoSystem(finished=True, delay=0)
    system.state.update(copied=set(), installed=set(), tables=0, admin="", roles="", employee="")
    password = "correct horse battery"

    async def script(app, pilot):
        await run_step(app, pilot, 5)
        assert isinstance(app.screen, ProblemScreen)
        assert "you@192.168.1.50:" in app.screen.message
        system.state["copied"] = set(COPIED)
        await pilot.press("enter")  # Check again
        await settle(app, pilot)
        await run_step(app, pilot, 5)
        await pilot.press("enter")  # Yes, move it
        await settle(app, pilot)
        assert mark(app, 5) == "✓"

        await run_step(app, pilot, 6)
        await pilot.press(*"owner", "enter")
        typed = app.screen.query_one(Input)
        assert typed.password
        await pilot.press(*"too short", "enter")
        assert "at least 12" in str(app.screen.query_one("#error", Static).content)
        typed.value = password
        await pilot.press("enter")
        app.screen.query_one(Input).value = "something else"
        await pilot.press("enter")
        assert "don't match" in str(app.screen.query_one("#error", Static).content)
        app.screen.query_one(Input).value = password
        await pilot.press("enter")
        await pilot.press("enter")  # No employee number
        await settle(app, pilot)
        assert mark(app, 6) == "✓"
        assert password not in output(app)

    play(system, "install", script)
    assert system.state["admin"] == "owner" and system.state["employee"] == ""
    assert password not in "\n".join(system.logged)


def test_a_step_shows_its_commands_as_they_run_and_is_marked_done():
    async def script(app, pilot):
        await run_step(app, pilot, 1)
        assert mark(app, 1) == "✓"
        shown = output(app)
        assert "$ apt-get install -y postgresql-17 python3-venv git" in shown
        assert "Creating new PostgreSQL cluster 17/main ..." in shown
        assert "✓ Step 2 finished" in shown
        # The next steps are checked again: step 3 can now see PostgreSQL.
        assert "Waiting for PostgreSQL" not in str(app.screen.findings[2].checks)

    play(DemoSystem(delay=0), "install", script)


def test_a_failed_command_explains_itself_and_retry_carries_on():
    system = DemoSystem(delay=0, fail="postgresql-17")

    async def script(app, pilot):
        await run_step(app, pilot, 1)
        assert isinstance(app.screen, ProblemScreen)
        assert "Wait a few minutes" in app.screen.query_one("#advice", Static).content.plain
        assert mark(app, 1) == "✕"
        await pilot.press("enter")  # Retry
        await settle(app, pilot)
        assert isinstance(app.screen, InstallScreen)
        assert mark(app, 1) == "✓"

    play(system, "install", script)
    # The retry only ran what was still needed.
    shown = [cmd.shown() for cmd in system.ran]
    assert shown.count("apt-get install -y postgresql-common") == 1
    assert shown.count("apt-get install -y postgresql-17 python3-venv git") == 2


def test_the_time_zone_must_be_one_the_server_knows():
    system = DemoSystem(delay=0)

    async def script(app, pilot):
        await run_step(app, pilot, 0)
        assert isinstance(app.screen, AskScreen)
        await pilot.press(*"Mars/Base", "enter")
        assert isinstance(app.screen, AskScreen)
        assert "isn't on the list" in str(app.screen.query_one("#error", Static).content)
        app.screen.query_one(Input).value = "America/Chicago"
        await pilot.press("enter")
        await settle(app, pilot)
        # The updates want a restart, so the step is not finished yet.
        assert mark(app, 0) == "▲"

    play(system, "install", script)
    assert system.ran[0].shown() == "timedatectl set-timezone America/Chicago"


def test_quitting_waits_for_a_running_step():
    exits = []

    async def script(app, pilot):
        app.exit = lambda *args, **kwargs: exits.append(args)
        app.screen.query_one("#steps", OptionList).highlighted = 1
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert app.busy
        await app.action_quit()
        assert exits == []
        await settle(app, pilot)
        await app.action_quit()
        assert exits == [()]

    play(DemoSystem(delay=0.05), "install", script)


def test_a_restart_closes_the_screens_before_the_connection_drops(monkeypatch):
    monkeypatch.setattr(setup_app, "RESTART_DELAY", 1)
    system = DemoSystem(finished=True, delay=0)
    system.closes_for_restart = True
    system.state["files"].clear()
    exits = []

    async def script(app, pilot):
        app.exit = lambda *args, **kwargs: exits.append(args)
        await run_step(app, pilot, 14)
        assert isinstance(app.screen, AskScreen)
        await pilot.press("enter")
        await settle(app, pilot)
        assert "The server restarts in 1 seconds" in output(app)
        assert exits == []
        await pilot.pause(0.7)
        assert exits == [()]
        # Step 15 isn't checked again: the server hasn't restarted yet.
        assert install(app).running == 14

    play(system, "install", script)
    assert system.ran[-1] == steps.RESTART


@pytest.mark.parametrize(("size", "stacked"), [(WIDE, False), ((80, 24), True)])
def test_the_dashboard_fits_the_window(size, stacked):
    async def script(app, pilot):
        assert isinstance(app.screen, DashboardScreen)
        cpu, side = (app.screen.query_one(name).region for name in ("#cpu", "#side"))
        assert (cpu.y < side.y) is stacked
        assert "16 cores" in app.screen.query_one("#cpu-text", Static).content.plain
        assert app.screen.query_one("#memory-text", Static).content.plain.endswith("GB in use")

    play(DemoSystem(finished=True, delay=0), "dashboard", script, size)
