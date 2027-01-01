"""What the welcome screen and the dashboard show: the server's facts, status and live meters.

Everything is read straight from the server (files under /proc, systemctl, PostgreSQL's own
tools), so the dashboard still works while Open ERP itself is stopped.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from . import steps
from .system import System, command

GB = 1024 ** 3
SENSORS = ("k10temp", "coretemp", "zenpower", "cpu_thermal")


@dataclass(frozen=True)
class Fact:
    label: str
    value: str
    status: str = ""


def welcome_facts(system: System) -> list[Fact]:
    release = steps.os_release(system)
    memory = meminfo(system)
    total, used = system.disk("/")
    tag = steps.release(system)
    online = system.internet()
    return [
        Fact("Server", system.hostname()),
        Fact("System", release.get("PRETTY_NAME", "unknown")),
        Fact("Memory", f"{memory[0] / GB:.1f} GB" if memory else "unknown"),
        Fact("Disk free", f"{(total - used) / GB:.0f} of {total / GB:.0f} GB"),
        Fact("Internet", "connected" if online else "no connection", "ok" if online else "problem"),
        Fact("Open ERP", f"release {tag}" if tag else "development copy", "ok" if tag else "attention"),
        Fact("If SSH drops", "the screens keep running: sudo open-erp-setup rejoins them" if system.kept_running
             else "a running step stops. Quit, then: sudo apt install -y tmux",
             "ok" if system.kept_running else "attention"),
    ]


def server_status(system: System) -> list[Fact]:
    service = steps.unit_state(system, "open-erp-api")
    database = steps.cluster(system)
    tag = steps.release(system)
    timer = steps.unit_state(system, "open-erp-backup.timer")
    firewall = system.run(command("ufw", "status"))
    active = firewall.ok and "Status: active" in firewall.output
    custom = steps.custom_setup(system)
    return [
        Fact("Service", {"active": "running", "": "not installed yet"}.get(service, service),
             {"active": "ok", "": "not_set_up"}.get(service, "problem")),
        Fact("Database", {"online": "PostgreSQL 17 running", "down": "PostgreSQL 17 stopped",
                          "": "not installed yet"}[database],
             {"online": "ok", "down": "problem", "": "not_set_up"}[database]),
        *([Fact("Setup", f"custom: the API uses {custom[1]}", "attention")] if custom else []),
        Fact("Release", tag or "development copy", "ok" if tag else "attention"),
        Fact("Backups", {"active": "nightly at 02:30", "": "not set up yet"}.get(timer, f"timer {timer}"),
             {"active": "ok", "": "not_set_up"}.get(timer, "problem")),
        Fact("Firewall", "on" if active else "off" if firewall.ok else "not set up yet",
             "ok" if active else "attention" if firewall.ok else "not_set_up"),
    ]


def meminfo(system: System) -> tuple[int, int] | None:
    """(total, used) bytes of memory, counting memory Linux can free at once as free."""
    values = {}
    for line in (system.read("/proc/meminfo") or "").splitlines():
        name, _, rest = line.partition(":")
        if rest.split():
            values[name] = int(rest.split()[0]) * 1024
    if "MemTotal" not in values or "MemAvailable" not in values:
        return None
    return values["MemTotal"], values["MemTotal"] - values["MemAvailable"]


def uptime(system: System) -> str:
    text = system.read("/proc/uptime")
    if not text:
        return "unknown"
    minutes = int(float(text.split()[0]) // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    return f"{days} d {hours} h {minutes} min" if days else f"{hours} h {minutes} min"


def temperature(system: System) -> float | None:
    for entry in system.list("/sys/class/hwmon"):
        folder = f"/sys/class/hwmon/{entry}"
        if (system.read(f"{folder}/name") or "").strip() in SENSORS:
            value = system.read(f"{folder}/temp1_input")
            if value and value.strip().isdigit():
                return int(value) / 1000
    return None


class Meters:
    """Samples CPU, memory and disk use. CPU use is the change since the previous sample."""

    def __init__(self, system: System, history: int = 240) -> None:
        self.system = system
        self.cpu = deque(maxlen=history)
        self.cores = 0
        self._last: tuple[int, int] | None = None
        self.sample()

    def _cpu_times(self) -> tuple[int, int] | None:
        lines = (self.system.read("/proc/stat") or "").splitlines()
        self.cores = sum(1 for line in lines if line.startswith("cpu") and line[3:4].isdigit())
        for line in lines:
            if line.startswith("cpu "):
                numbers = [int(value) for value in line.split()[1:]]
                idle = numbers[3] + (numbers[4] if len(numbers) > 4 else 0)
                return sum(numbers), idle
        return None

    def sample(self) -> None:
        times = self._cpu_times()
        if times and self._last:
            total, idle = times[0] - self._last[0], times[1] - self._last[1]
            self.cpu.append(1 - idle / total if total > 0 else 0.0)
        self._last = times
        self.memory = meminfo(self.system)
        self.disk = self.system.disk("/")
        self.temperature = temperature(self.system)
        load = (self.system.read("/proc/loadavg") or "").split()
        self.load = " ".join(load[:3]) if len(load) >= 3 else "unknown"
        self.uptime = uptime(self.system)

    @property
    def cpu_now(self) -> float:
        return self.cpu[-1] if self.cpu else 0.0
