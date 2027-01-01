#!/usr/bin/env python3
"""Start Open ERP's server setup screens, installing them first when needed.

Run it with sudo from the downloaded code (docs/linux-server-install.md, "Quick way"):

    sudo python3 /opt/open-erp/code/packaging/linux/open-erp-setup.py

The first run builds the screens' own Python environment in /opt/open-erp/setup-venv and adds
the short command  sudo open-erp-setup . Later runs rebuild that environment only when the files
that define it change (a new release), then open the screens straight away. Uses only Python's
standard library, because it runs before anything else is installed.

The screens run inside tmux, so they and a running step keep going if the SSH connection drops.
Running  sudo open-erp-setup  again, from any SSH window, rejoins them.
"""

import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

CODE = Path("/opt/open-erp/code")
SETUP_VENV = Path("/opt/open-erp/setup-venv")
LAUNCHER = Path("/usr/local/sbin/open-erp-setup")
DEFINED_BY = (
    "packaging/linux/setup-requirements.txt",
    "packaging/linux/setup-constraints.txt",
    "packages/server-setup/pyproject.toml",
)
NO_VENV = ("Python couldn't make the setup's environment. Install Python's venv tool, then try again:\n"
           "    sudo apt install -y python3-venv")
# The setup's own tmux, apart from any tmux the administrator runs.
TMUX = ("-u", "-L", "open-erp-setup")
SESSION = "setup"
TMUX_SETTINGS = "packaging/linux/setup-tmux.conf"
# Tells the screens they are inside the setup's tmux.
KEPT_RUNNING = "OPEN_ERP_SETUP_TMUX"
NO_TMUX = ("tmux isn't installed, so a dropped SSH connection would stop a running step. To keep "
           "steps running, quit and install it:  sudo apt install -y tmux")


def fingerprint(code):
    digest = hashlib.sha256()
    for name in DEFINED_BY:
        digest.update(name.encode() + b"\0" + (code / name).read_bytes() + b"\0")
    return digest.hexdigest()


def build(code, venv, run=subprocess.run, python=sys.executable):
    """Build the environment when it is missing or out of date. Returns a problem, or None."""
    stamp = venv / "open-erp-setup.stamp"
    wanted = fingerprint(code)
    if (venv / "bin" / "python").exists() and stamp.exists() and stamp.read_text().strip() == wanted:
        return None
    print("Installing the setup screens. This takes a minute the first time...", flush=True)
    if run([python, "-m", "venv", "--clear", str(venv)], cwd=code).returncode != 0:
        return NO_VENV
    pip = str(venv / "bin" / "pip")
    for command in (
        [pip, "install", "--quiet", "-c", "packaging/linux/setup-constraints.txt", "setuptools"],
        [pip, "install", "--quiet", "--no-build-isolation", "-r", "packaging/linux/setup-requirements.txt"],
    ):
        if run(command, cwd=code).returncode != 0:
            return ("Installing the setup screens failed; the messages above say why. Check the "
                    "server's internet connection, then try again.")
    stamp.write_text(wanted + "\n")
    return None


def launcher_text(script):
    return ("#!/bin/sh\n"
            f"# Opens Open ERP's server setup screens. Written by {script}.\n"
            f'exec /usr/bin/python3 {script} "$@"\n')


def install_launcher(script, launcher):
    """Write the short  open-erp-setup  command, in a folder sudo searches."""
    text = launcher_text(script)
    if not launcher.exists() or launcher.read_text() != text:
        launcher.write_text(text)
    launcher.chmod(0o755)


def already_open(tmux, run):
    """True when the screens are still running, for example after the SSH connection dropped."""
    found = run([tmux, *TMUX, "has-session", "-t", SESSION], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return found.returncode == 0


def in_tmux(tmux, code, screens):
    """The command that opens the screens in the setup's tmux. If they stop with an error, the
    message stays on screen until Enter instead of disappearing with tmux."""
    shell = f"{shlex.join(screens)} || {{ printf '\\nPress Enter to close. '; read -r _; }}"
    return [tmux, *TMUX, "-f", str(code / TMUX_SETTINGS), "new-session", "-A", "-s", SESSION,
            "-e", f"{KEPT_RUNNING}=1", shell]


def main(argv=None, code=CODE, venv=SETUP_VENV, launcher=LAUNCHER, run=subprocess.run, execv=os.execv,
         which=shutil.which):
    argv = sys.argv[1:] if argv is None else argv
    if sys.platform != "linux":
        return "This sets up the Linux server, so it only runs there."
    if os.geteuid() != 0:
        return f"The setup installs software, so it needs administrator rights. Run:\n    sudo python3 {__file__}"
    script = Path(__file__).resolve()
    if code.resolve() not in script.parents:
        return (f"Run the setup from Open ERP's code in {code}. Download it there as "
                "docs/linux-server-install.md shows, then run it again.")
    tmux = which("tmux")
    # Rejoin before building: the open screens are using the environment.
    if tmux and already_open(tmux, run):
        print("The setup screens are already open. Joining them...", flush=True)
        execv(tmux, [tmux, *TMUX, "attach-session", "-t", SESSION])
        return None
    problem = build(code, venv, run)
    if problem:
        return problem
    install_launcher(script, launcher)
    python = str(venv / "bin" / "python")
    screens = [python, "-m", "open_erp_setup", *argv]
    if tmux:
        execv(tmux, in_tmux(tmux, code, screens))
    else:
        print(NO_TMUX, flush=True)
        execv(python, screens)
    return None


if __name__ == "__main__":
    sys.exit(main())
