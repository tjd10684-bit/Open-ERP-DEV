"""The setup screens, driven by key presses against the practice server."""

import asyncio

import pytest
from textual.widgets import Input, OptionList, RichLog, Static

from open_erp_setup.app import AskScreen, DashboardScreen, InstallScreen, ProblemScreen, SetupApp
from open_erp_setup.demo import DemoSystem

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
        assert [mark(app, index) for index in range(6)] == ["▲", "—", "—", "—", "—", "·"]

    play(DemoSystem(delay=0), "welcome", script)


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


@pytest.mark.parametrize(("size", "stacked"), [(WIDE, False), ((80, 24), True)])
def test_the_dashboard_fits_the_window(size, stacked):
    async def script(app, pilot):
        assert isinstance(app.screen, DashboardScreen)
        cpu, side = (app.screen.query_one(name).region for name in ("#cpu", "#side"))
        assert (cpu.y < side.y) is stacked
        assert "16 cores" in app.screen.query_one("#cpu-text", Static).content.plain
        assert app.screen.query_one("#memory-text", Static).content.plain.endswith("GB in use")

    play(DemoSystem(finished=True, delay=0), "dashboard", script, size)
