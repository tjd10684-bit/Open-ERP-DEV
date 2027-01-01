"""Running commands and reading files on the server, with a log of everything the setup did.

The screens and steps only talk to a ``System``. ``RealSystem`` does the work on the Linux
server; ``open_erp_setup.demo.DemoSystem`` pretends, for practice runs and tests.
"""

from __future__ import annotations

import os
import shlex
import shutil
import socket
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

LOG_PATH = "/var/log/open-erp-setup.log"
# apt must never stop to ask a question nobody can see; needrestart restarts services itself.
APT_ENV = {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    cwd: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    # Typed into the command as if at the keyboard. Never written to the log or the screen.
    answer: str | None = None

    def shown(self) -> str:
        return shlex.join(self.argv)


def command(*argv: str, cwd: str | None = None, env: Mapping[str, str] | None = None,
            answer: str | None = None) -> Command:
    return Command(tuple(argv), cwd, dict(env or {}), answer)


def apt(*arguments: str) -> Command:
    return command("apt-get", *arguments, env=APT_ENV)


@dataclass(frozen=True)
class Result:
    code: int
    output: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def text(self) -> str:
        return self.output.strip()


class System:
    """What the setup needs from a computer. Every method here is answered by both systems."""

    sudo_user: str | None = None
    # True when the screens run in the setup's tmux, so a dropped SSH connection doesn't stop a step.
    kept_running: bool = True
    # True when a restart ends the SSH connection, so the screens close before it does.
    closes_for_restart: bool = True

    def run(self, cmd: Command, timeout: float = 120) -> Result:
        raise NotImplementedError

    def stream(self, cmd: Command, on_line: Callable[[str], None]) -> int:
        raise NotImplementedError

    def read(self, path: str) -> str | None:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        raise NotImplementedError

    def list(self, path: str) -> list[str]:
        raise NotImplementedError

    def disk(self, path: str) -> tuple[int, int]:
        """(total, used) bytes."""
        raise NotImplementedError

    def hostname(self) -> str:
        raise NotImplementedError

    def internet(self) -> bool:
        raise NotImplementedError

    def log(self, message: str) -> None:
        raise NotImplementedError

    def log_tail(self, lines: int = 300) -> list[str]:
        raise NotImplementedError


class RealSystem(System):
    def __init__(self, log_path: str = LOG_PATH) -> None:
        self.log_path = log_path
        self.sudo_user = os.environ.get("SUDO_USER") or None
        # Set by packaging/linux/open-erp-setup.py when it opens the screens in tmux.
        self.kept_running = os.environ.get("OPEN_ERP_SETUP_TMUX") == "1"

    def _environment(self, cmd: Command) -> dict[str, str]:
        return {**os.environ, "LC_ALL": "C.UTF-8", **cmd.env}

    def run(self, cmd: Command, timeout: float = 120) -> Result:
        try:
            done = subprocess.run(
                cmd.argv, cwd=cmd.cwd, env=self._environment(cmd), input=cmd.answer,
                stdin=None if cmd.answer is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                timeout=timeout, start_new_session=True,
            )
        except FileNotFoundError:
            return Result(127, f"{cmd.argv[0]}: not installed")
        except subprocess.TimeoutExpired:
            return Result(124, f"{cmd.argv[0]}: no answer after {timeout:g} seconds")
        return Result(done.returncode, done.stdout)

    def stream(self, cmd: Command, on_line: Callable[[str], None]) -> int:
        self.log(f"$ {cmd.shown()}")
        try:
            # A session of its own: no child can take the SSH terminal from the screens.
            process = subprocess.Popen(
                cmd.argv, cwd=cmd.cwd, env=self._environment(cmd),
                stdin=subprocess.PIPE if cmd.answer is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                bufsize=1, start_new_session=True,
            )
        except FileNotFoundError:
            line = f"{cmd.argv[0]}: not installed"
            self.log(line)
            on_line(line)
            return 127
        if cmd.answer is not None:
            try:
                process.stdin.write(cmd.answer)
                process.stdin.close()
            except BrokenPipeError:
                pass
        for line in process.stdout:
            line = line.rstrip("\n")
            self.log(line)
            on_line(line)
        code = process.wait()
        self.log(f"(finished with code {code})")
        return code

    def read(self, path: str) -> str | None:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError:
            return None

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def list(self, path: str) -> list[str]:
        try:
            return sorted(os.listdir(path))
        except OSError:
            return []

    def disk(self, path: str) -> tuple[int, int]:
        usage = shutil.disk_usage(path)
        return usage.total, usage.used

    def hostname(self) -> str:
        return socket.gethostname()

    def internet(self) -> bool:
        try:
            socket.create_connection(("github.com", 443), timeout=4).close()
            return True
        except OSError:
            return False

    def log(self, message: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            handle = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
        except OSError:
            return
        with os.fdopen(handle, "a", encoding="utf-8") as log:
            log.write(f"{stamp} {message}\n")

    def log_tail(self, lines: int = 300) -> list[str]:
        return (self.read(self.log_path) or "").splitlines()[-lines:]
