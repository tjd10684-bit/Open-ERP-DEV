"""The setup's screens: Welcome, Install (the guide's steps) and Dashboard, plus their pop-ups."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Sequence
from dataclasses import replace

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.reactive import reactive
from textual.screen import ModalScreen, Screen
from textual.suggester import SuggestFromList
from textual.widget import Widget
from textual.widgets import Footer, Input, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from . import facts, look
from .steps import RESTART, RESTART_DELAY, STEPS, Check, Finding, Question, hint, os_release
from .system import Command, System

CSS = """
Screen { background: $background; color: $foreground; }
OptionList:focus, Input:focus { background-tint: $foreground 0%; }
.row { height: auto; }
Screen.-narrow .row { layout: vertical; }
#bar { height: 1; background: $panel; }
.panel { height: auto; width: 1fr; padding: 0 1; border: round $cyan; border-title-color: $cyan;
         border-title-style: bold; }

#welcome { align: center middle; padding: 1 2; }
#logo, #tagline { width: 100%; content-align-horizontal: center; }
#tagline { margin: 1 0; }
#welcome .row { max-width: 100; }
#facts { border: round $cyan; border-title-color: $cyan; }
#menu { width: 1fr; height: auto; padding: 0 1; background: $background; border: round $magenta;
        border-title-color: $magenta; border-title-style: bold; }

#install-body { height: 1fr; }
#steps { width: 34; height: 1fr; background: $background; border: round $violet;
         border-title-color: $violet; border-title-style: bold; }
#install-right { width: 1fr; height: 1fr; }
#detail { height: auto; max-height: 60%; padding: 0 1; border: round $cyan; border-title-color: $cyan;
          border-title-style: bold; overflow-y: auto; }
#output { height: 1fr; padding: 0 1; background: $background; border: round $green;
          border-title-color: $green; border-title-style: bold; }
Screen.-narrow #install-body { layout: vertical; }
Screen.-narrow #steps { width: 1fr; height: 8; }

#dash { height: 1fr; }
#cpu { width: 2fr; height: 12; padding: 0 1; border: round $cyan; border-title-color: $cyan;
       border-title-style: bold; }
#cpu-graph { height: 1fr; }
#side { width: 1fr; height: 12; }
#memory, #disk { height: 1fr; padding: 0 1; border-title-style: bold; }
#memory { border: round $magenta; border-title-color: $magenta; }
#disk { border: round $green; border-title-color: $green; }
#server { border: round $violet; border-title-color: $violet; }
#openerp { border: round $amber; border-title-color: $amber; }
.later { border: round $empty; border-title-color: $dim; }
Screen.-narrow #cpu, Screen.-narrow #side { width: 1fr; }
Screen.-narrow #side { height: auto; }
Screen.-narrow #memory, Screen.-narrow #disk { height: 4; }

ModalScreen { align: center middle; background: $background 70%; }
#dialog { width: 76; max-width: 95%; height: auto; max-height: 90%; padding: 1 2; background: $panel;
          border: round $magenta; border-title-color: $magenta; border-title-style: bold; }
#dialog.problem { border: round $problem; border-title-color: $problem; }
#dialog.log { width: 95%; height: 90%; padding: 0 1; border: round $cyan; border-title-color: $cyan; }
#dialog OptionList { height: auto; margin-top: 1; border: none; background: $panel; }
#dialog Input { margin-top: 1; background: $background; border: round $cyan; }
#dialog RichLog { background: $panel; }
#tail { margin-top: 1; padding: 0 1; background: $background; }
#error { height: auto; color: $problem; }
#keys { margin-top: 1; color: $dim; }
"""


def glyph(status: str) -> Text:
    return Text(look.STATUS_TEXT[status][0], style=look.STATUS_COLORS[status])


def title_bar(page: str, right: str = "") -> Table:
    grid = Table.grid(expand=True)
    grid.add_column()
    grid.add_column(justify="right")
    grid.add_row(
        Text.assemble((" ◆ OPEN ERP ", f"bold {look.BACKGROUND} on {look.CYAN}"),
                      (f"  {page}", f"bold {look.MAGENTA}")),
        Text(f"{right} ", style=look.DIM),
    )
    return grid


def fact_table(rows: Sequence[facts.Fact]) -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=look.DIM, no_wrap=True)
    grid.add_column()
    for fact in rows:
        value = Text(fact.value, style=look.TEXT)
        grid.add_row(fact.label, Text.assemble(look.status(fact.status), "  ", value) if fact.status else value)
    return grid


class Meter(Widget):
    DEFAULT_CSS = "Meter { height: 1; }"
    fraction = reactive(0.0)

    def render(self) -> Text:
        return look.meter(self.fraction, self.size.width)


class Graph(Widget):
    DEFAULT_CSS = "Graph { height: 1fr; }"

    def __init__(self, values: deque | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.values = values if values is not None else deque()

    def render(self) -> Text:
        return look.graph(self.values, self.size.width, self.size.height)


# Pop-ups ------------------------------------------------------------------------------------

class AskScreen(ModalScreen[str | None]):
    """One question before a step runs. Returns the answer, or None when cancelled."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question: Question, answers: dict[str, str] | None = None) -> None:
        super().__init__()
        self.question = question
        self.answers = answers or {}

    def compose(self) -> ComposeResult:
        question = self.question
        with Vertical(id="dialog"):
            yield Static(Text(question.prompt, style=look.TEXT))
            if question.confirm:
                yield OptionList(Option(Text("Yes, go ahead", style=look.OK), id="yes"),
                                 Option(Text("No, not now", style=look.TEXT), id="no"), id="choice")
                keys = "↑↓ choose   Enter OK   Esc cancel"
            else:
                suggester = SuggestFromList(question.choices, case_sensitive=False) if question.choices else None
                yield Input(value=question.default, password=question.secret, suggester=suggester, id="answer")
                yield Static("", id="error")
                keys = "Enter OK   Esc cancel" + ("   → accepts the suggestion" if suggester else "")
            yield Static(keys, id="keys")

    def on_mount(self) -> None:
        self.query_one("#dialog").border_title = self.question.title

    def on_input_submitted(self, event: Input.Submitted) -> None:
        problem = self.question.problem(event.value, self.answers)
        if problem:
            self.query_one("#error", Static).update(problem)
        else:
            self.dismiss(event.value if self.question.secret else event.value.strip())

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ProblemScreen(ModalScreen[str]):
    """Says what went wrong. Returns 'retry', 'log' or 'close'."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, title: str, message: str, lines: Sequence[str] = (), advice: str = "",
                 retry: bool = True, problem: bool = True, retry_label: str = "Retry") -> None:
        super().__init__()
        self.heading = f"{look.STATUS_TEXT['problem' if problem else 'not_set_up']} · {title}"
        self.message, self.lines, self.advice, self.retry, self.problem = message, lines, advice, retry, problem
        self.retry_label = retry_label

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="problem" if self.problem else ""):
            yield Static(Text(self.message, style=look.TEXT))
            if self.lines:
                yield Static(Text("\n".join(self.lines[-8:]), style=look.DIM), id="tail")
            if self.advice:
                yield Static(Text(f"→ {self.advice}", style=f"bold {look.AMBER}"), id="advice")
            options = [Option(self.retry_label, id="retry")] if self.retry else []
            options += [Option("Full log", id="log"), Option("Close", id="close")]
            yield OptionList(*options, id="choice")

    def on_mount(self) -> None:
        self.query_one("#dialog").border_title = self.heading

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_close(self) -> None:
        self.dismiss("close")


class LogScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "close", "Close"), Binding("q", "close", "Close", show=False)]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="log"):
            yield RichLog(wrap=True, min_width=20, id="log")

    def on_mount(self) -> None:
        dialog = self.query_one("#dialog")
        dialog.border_title = "Setup log · /var/log/open-erp-setup.log"
        dialog.border_subtitle = "Esc closes"
        log = self.query_one(RichLog)
        lines = self.app.system.log_tail()
        for line in lines or ["Nothing in the log yet."]:
            log.write(Text(line, style=look.COMMAND if " $ " in f" {line}" else look.TEXT))

    def action_close(self) -> None:
        self.dismiss(None)


# Welcome ------------------------------------------------------------------------------------

class WelcomeScreen(Screen):
    BINDINGS = [
        Binding("i", "open('install')", "Install"),
        Binding("d", "open('dashboard')", "Dashboard"),
        Binding("q", "app.quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="welcome"):
            yield Static(look.logo(), id="logo")
            yield Static(Text("S E R V E R   S E T U P", style=f"bold {look.MAGENTA}"), id="tagline")
            with Horizontal(classes="row"):
                yield Static(Text("Looking at this server…", style=look.DIM), id="facts", classes="panel")
                yield OptionList(
                    Option(Text.assemble(("▶ Install or finish setting up", f"bold {look.TEXT}"),
                                         ("\n  Works through the guide's steps", look.DIM)), id="install"),
                    Option(Text.assemble(("◉ Watch the server", f"bold {look.TEXT}"),
                                         ("\n  Live meters and Open ERP's status", look.DIM)), id="dashboard"),
                    Option(Text("✕ Quit", style=f"bold {look.TEXT}"), id="quit"),
                    id="menu",
                )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#facts").border_title = "This server"
        self.query_one("#menu").border_title = "What would you like to do?"
        self.query_one("#menu").focus()
        self.load_facts()

    @work(thread=True)
    def load_facts(self) -> None:
        rows = facts.welcome_facts(self.app.system)
        self.app.call_from_thread(self.query_one("#facts", Static).update, fact_table(rows))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.action_open(event.option.id)

    def action_open(self, name: str) -> None:
        if name == "quit":
            self.app.exit()
        else:
            self.app.switch_screen(SCREENS[name]())


# Install ------------------------------------------------------------------------------------

def _placeholders(finding: Finding) -> dict[str, str]:
    return {question.key: f"<{question.title.lower()}>" for question in finding.questions if not question.confirm}


class InstallScreen(Screen):
    BINDINGS = [
        Binding("enter", "run_step", "Run", priority=True),
        Binding("s", "skip", "Skip"),
        Binding("r", "recheck", "Check again"),
        Binding("c", "copy_code", "Copy code"),
        Binding("b", "back", "Back"),
        Binding("l", "log", "Log"),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.findings: dict[int, Finding] = {}
        self.running: int | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="bar")
        with Horizontal(id="install-body"):
            yield OptionList(*(Option(self._prompt(index)) for index in range(len(STEPS))), id="steps")
            with Vertical(id="install-right"):
                yield Static(id="detail")
                yield RichLog(wrap=True, min_width=20, id="output")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#steps").border_title = "Steps"
        self.query_one("#output").border_title = "Output"
        self.query_one("#steps").focus()
        self._write(Text("Checking what's already done. Nothing changes until you press Enter on a step.",
                         style=look.DIM))
        self._update_bar()
        self._show(0)
        self.check_all()

    # Checking ---------------------------------------------------------------------------

    def _check(self, index: int) -> Finding:
        try:
            return STEPS[index].check(self.app.system)
        except Exception as error:  # A surprise on the server must not close the screens.
            return Finding("problem", [Check("problem", f"Couldn't check this step: {error}")],
                           problem=f"Couldn't check this step: {error}")

    @work(thread=True, exclusive=True, group="check")
    def check_all(self, start: int = 0) -> None:
        for index in range(start, len(STEPS)):
            self.app.call_from_thread(self._checked, index, self._check(index))
        self.app.call_from_thread(self._highlight_first_unfinished)

    def _checked(self, index: int, finding: Finding) -> None:
        self.findings[index] = finding
        self._refresh_step(index)

    def _highlight_first_unfinished(self) -> None:
        for index in range(len(STEPS)):
            if self.findings.get(index, Finding("ok")).status not in ("ok", "info"):
                self.query_one("#steps", OptionList).highlighted = index
                self._show(index)
                return

    # Showing ----------------------------------------------------------------------------

    def _prompt(self, index: int) -> Text:
        step = STEPS[index]
        finding = self.findings.get(index)
        if self.running == index:
            mark = Text("▶", style=f"bold {look.AMBER}")
        elif finding is None:
            mark = Text("…", style=look.DIM)
        else:
            mark = glyph(finding.status)
        return Text.assemble(mark, f" {step.number:>2}  ", (step.title, look.TEXT))

    def _refresh_step(self, index: int) -> None:
        self.query_one("#steps", OptionList).replace_option_prompt_at_index(index, self._prompt(index))
        if self._highlighted() == index:
            self._show(index)
        self._update_bar()

    def _highlighted(self) -> int:
        return self.query_one("#steps", OptionList).highlighted or 0

    def _update_bar(self) -> None:
        done = sum(1 for index in range(len(STEPS)) if self.findings.get(index, Finding("")).status == "ok")
        self.query_one("#bar", Static).update(title_bar("Install", f"{done} of {len(STEPS)} steps done"))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._show(event.option_index)

    def _show(self, index: int) -> None:
        step = STEPS[index]
        detail = self.query_one("#detail", Static)
        detail.border_title = f"Step {step.number} · {step.title}"
        detail.update(self._describe(index))
        self.refresh_bindings()

    def _code(self) -> str:
        if not self.findings:  # Also true before the step list exists.
            return ""
        return self.findings.get(self._highlighted(), Finding("")).facts.get("code", "")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        return bool(self._code()) if action == "copy_code" else True

    def _describe(self, index: int) -> Group:
        step = STEPS[index]
        finding = self.findings.get(index)
        parts: list = [Text(step.about, style=look.DIM), Text("")]
        if finding is None:
            return Group(*parts, Text("Checking…", style=look.DIM))
        parts += [Text.assemble(glyph(check.status), " ", check.text) for check in finding.checks]
        parts.append(Text(""))
        plan = step.plan(finding, _placeholders(finding))
        if finding.problem and not plan:
            parts.append(Text(finding.problem, style=look.PROBLEM if finding.status == "problem" else look.AMBER))
        elif plan:
            parts.append(Text("Enter runs:", style=f"bold {look.TEXT}"))
            parts += [Text(f"  $ {command.shown()}", style=look.COMMAND) for command in plan]
            asks = [question.title for question in finding.questions]
            if asks:
                parts.append(Text(f"It asks first: {', '.join(asks)}.", style=look.DIM))
        else:
            parts.append(Text("Nothing to do: this step is finished. Press s for the next one.", style=look.OK))
        return Group(*parts)

    def _write(self, text: Text) -> None:
        self.query_one("#output", RichLog).write(text)

    # Running ----------------------------------------------------------------------------

    def action_run_step(self) -> None:
        if self.running is not None:
            self.notify("A step is already running.")
            return
        index = self._highlighted()
        step, finding = STEPS[index], self.findings.get(index)
        if finding is None:
            self.notify("Still checking this step…")
        elif not step.plan(finding, _placeholders(finding)):
            if finding.problem:
                def chosen(choice: str | None) -> None:
                    if choice == "retry":
                        self.action_recheck()

                self.app.push_screen(ProblemScreen(f"Step {step.number} · {step.title}", finding.problem,
                                                   problem=finding.status == "problem", retry_label="Check again"),
                                     chosen)
            else:
                self.notify(f"Step {step.number} is already finished.")
                self.action_skip()
        else:
            self._ask(index, finding, list(finding.questions), {})

    def _ask(self, index: int, finding: Finding, questions: list[Question], answers: dict[str, str]) -> None:
        if not questions:
            self.do_step(index, finding, answers)
            return
        question = questions[0]

        def answered(answer: str | None) -> None:
            if answer is None or (question.confirm and answer != "yes"):
                self._write(Text(f"Step {STEPS[index].number} not run.", style=look.DIM))
                return
            self._ask(index, finding, questions[1:], {**answers, question.key: answer})

        self.app.push_screen(AskScreen(question, answers), answered)

    @work(thread=True, exclusive=True, group="step")
    def do_step(self, index: int, finding: Finding, answers: dict[str, str], recheck: bool = False) -> None:
        call = self.app.call_from_thread
        step = STEPS[index]
        call(self._started, index)
        if recheck:
            finding = self._check(index)
        plan = step.plan(finding, answers)
        for command in plan:
            call(self._write, Text(f"$ {command.shown()}", style=f"bold {look.COMMAND}"))
            tail: deque[str] = deque(maxlen=12)

            def line(text: str, tail: deque[str] = tail) -> None:
                tail.append(text)
                call(self._write, Text(text))

            code = self.app.system.stream(command, line)
            if code != 0:
                call(self._failed, index, finding, answers, command, code, list(tail))
                return
        if RESTART in plan and self.app.system.closes_for_restart:
            call(self._restarting)
        else:
            call(self._finished, index, self._check(index))

    def _restarting(self) -> None:
        # The step stays "running" so nothing else starts before the screens close.
        self._write(Text(f"↻ The server restarts in {RESTART_DELAY} seconds. These screens close first. "
                         "Wait a minute or two, connect again with ssh and run  sudo open-erp-setup  to carry on.",
                         style=f"bold {look.AMBER}"))
        self.set_timer(RESTART_DELAY / 2, self.app.exit)

    def _started(self, index: int) -> None:
        self.running = index
        self.app.busy = True
        step = STEPS[index]
        self.query_one("#output").border_title = f"Output · step {step.number} · {step.title}"
        self._write(Text(f"▶ Step {step.number} · {step.title}", style=f"bold {look.AMBER}"))
        self._refresh_step(index)

    def _stopped(self, index: int) -> None:
        self.running = None
        self.app.busy = False
        self._refresh_step(index)

    def _failed(self, index: int, finding: Finding, answers: dict[str, str], command: Command, code: int,
                lines: list[str]) -> None:
        step = STEPS[index]
        self.findings[index] = replace(finding, status="problem", checks=[
            *finding.checks, Check("problem", f"Stopped: {command.argv[0]} ended with error {code}")])
        self._stopped(index)
        self._write(Text(f"✕ Step {step.number} stopped: error {code}", style=f"bold {look.PROBLEM}"))
        self._report(index, answers, f"This command stopped with error {code}:\n$ {command.shown()}", lines)

    def _report(self, index: int, answers: dict[str, str], message: str, lines: list[str]) -> None:
        step = STEPS[index]

        def chosen(choice: str | None) -> None:
            if choice == "retry":
                self.do_step(index, self.findings[index], answers, recheck=True)
            elif choice == "log":
                self.app.push_screen(LogScreen(), lambda _: self._report(index, answers, message, lines))

        self.app.push_screen(ProblemScreen(f"Step {step.number} · {step.title}", message, lines, hint(lines)), chosen)

    def _finished(self, index: int, finding: Finding) -> None:
        step = STEPS[index]
        self.findings[index] = finding
        self._stopped(index)
        if finding.status == "ok":
            self._write(Text(f"✓ Step {step.number} finished", style=f"bold {look.OK}"))
        else:
            self._write(Text(f"{look.STATUS_TEXT[finding.status]}: step {step.number} needs another look",
                             style=f"bold {look.STATUS_COLORS[finding.status]}"))
        self.check_all(index + 1)

    # Moving around ----------------------------------------------------------------------

    def action_skip(self) -> None:
        steps_list = self.query_one("#steps", OptionList)
        steps_list.highlighted = min(self._highlighted() + 1, len(STEPS) - 1)

    def action_recheck(self) -> None:
        if self.running is not None:
            self.notify("Wait for the step to finish first.", severity="warning")
            return
        index = self._highlighted()
        self.findings.pop(index, None)
        self._refresh_step(index)
        self.check_all(index)

    def action_back(self) -> None:
        if self.running is not None:
            self.notify("Wait for the step to finish first.", severity="warning")
        else:
            self.app.switch_screen(WelcomeScreen())

    def action_log(self) -> None:
        self.app.push_screen(LogScreen())

    def action_copy_code(self) -> None:
        if code := self._code():
            # The terminal puts it on the clipboard of the PC you're connecting from (OSC 52).
            self.app.copy_to_clipboard(code)
            self.notify("Copied the connection code. If pasting gives nothing, hold Shift and select it with "
                        "the mouse instead.")


# Dashboard ----------------------------------------------------------------------------------

class DashboardScreen(Screen):
    BINDINGS = [Binding("s", "setup", "Setup steps"), Binding("q", "app.quit", "Quit")]
    METERS_EVERY = 2
    STATUS_EVERY = 30

    def compose(self) -> ComposeResult:
        yield Static(id="bar")
        with VerticalScroll(id="dash"):
            with Horizontal(classes="row"):
                with Vertical(id="cpu"):
                    yield Graph(id="cpu-graph")
                    yield Meter(id="cpu-meter")
                    yield Static(id="cpu-text")
                with Vertical(id="side"):
                    with Vertical(id="memory"):
                        yield Meter(id="memory-meter")
                        yield Static(id="memory-text")
                    with Vertical(id="disk"):
                        yield Meter(id="disk-meter")
                        yield Static(id="disk-text")
            with Horizontal(classes="row"):
                yield Static(id="server", classes="panel")
                yield Static(Text("Checking…", style=look.DIM), id="openerp", classes="panel")
            with Horizontal(classes="row"):
                yield Static(Text("Later: the last backup, its size and the next one.", style=look.DIM),
                             id="backups", classes="panel later")
                yield Static(Text("Later: who is signed in to Open ERP.", style=look.DIM),
                             id="signed-in", classes="panel later")
                yield Static(Text("Later: the server's recent activity.", style=look.DIM),
                             id="activity", classes="panel later")
        yield Footer()

    def on_mount(self) -> None:
        titles = {"cpu": "CPU", "memory": "Memory", "disk": "Disk", "server": "Server", "openerp": "Open ERP",
                  "backups": "Backups", "signed-in": "Signed in", "activity": "Activity"}
        for name, title in titles.items():
            self.query_one(f"#{name}").border_title = title
        system: System = self.app.system
        self.name_of_server = system.hostname()
        self.system_name = os_release(system).get("PRETTY_NAME", "unknown")
        self.query_one("#bar", Static).update(title_bar("Dashboard", self.name_of_server))
        self.meters = facts.Meters(system)
        self.query_one(Graph).values = self.meters.cpu
        self.sample()
        self.set_interval(self.METERS_EVERY, self.sample)
        self.set_interval(self.STATUS_EVERY, self.load_status)
        self.load_status()

    def sample(self) -> None:
        meters = self.meters
        meters.sample()
        heat = f" · {meters.temperature:.0f} °C" if meters.temperature is not None else ""
        self.query_one("#cpu-meter", Meter).fraction = meters.cpu_now
        self.query_one("#cpu-text", Static).update(
            Text(f"{meters.cpu_now:.0%} busy · {meters.cores} cores{heat}", style=look.TEXT))
        if meters.memory:
            total, used = meters.memory
            self.query_one("#memory-meter", Meter).fraction = used / total
            self.query_one("#memory-text", Static).update(
                Text(f"{used / facts.GB:.1f} of {total / facts.GB:.1f} GB in use", style=look.TEXT))
        total, used = meters.disk
        self.query_one("#disk-meter", Meter).fraction = used / total if total else 0
        self.query_one("#disk-text", Static).update(
            Text(f"{used / facts.GB:.0f} of {total / facts.GB:.0f} GB used", style=look.TEXT))
        self.query_one("#server", Static).update(fact_table([
            facts.Fact("Name", self.name_of_server), facts.Fact("System", self.system_name),
            facts.Fact("Time", time.strftime("%H:%M %Z")), facts.Fact("Up for", meters.uptime),
            facts.Fact("Load", meters.load),
        ]))
        self.query_one(Graph).refresh()

    @work(thread=True, exclusive=True, group="status")
    def load_status(self) -> None:
        rows = facts.server_status(self.app.system)
        self.app.call_from_thread(self.query_one("#openerp", Static).update, fact_table(rows))

    def action_setup(self) -> None:
        self.app.switch_screen(InstallScreen())


SCREENS = {"welcome": WelcomeScreen, "install": InstallScreen, "dashboard": DashboardScreen}


class SetupApp(App):
    CSS = CSS
    TITLE = "Open ERP server setup"
    ENABLE_COMMAND_PALETTE = False
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]

    def __init__(self, system: System, start: str = "welcome") -> None:
        super().__init__()
        self.system = system
        self.start = start
        self.busy = False

    def get_theme_variable_defaults(self) -> dict[str, str]:
        return dict(look.CSS_COLORS)

    def on_mount(self) -> None:
        self.register_theme(look.THEME)
        self.theme = look.THEME.name
        self.push_screen(SCREENS[self.start]())

    async def action_quit(self) -> None:
        if self.busy:
            self.notify("A step is still running. Stopping it halfway can leave things half installed, "
                        "so wait for it to finish.", severity="warning")
        else:
            self.exit()
