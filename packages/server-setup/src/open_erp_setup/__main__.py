"""``open-erp-setup``: start the server setup screens."""

from __future__ import annotations

import argparse
import os
import sys


def main(argv: list[str] | None = None) -> str | None:
    parser = argparse.ArgumentParser(
        prog="open-erp-setup",
        description="Set up the Open ERP server step by step, then watch it. Run it with sudo on the server.",
    )
    parser.add_argument("screen", nargs="?", default="welcome", choices=("welcome", "install", "dashboard"),
                        help="the screen to open first (default: welcome)")
    parser.add_argument("--demo", action="store_true",
                        help="practise on a pretend server: nothing on this computer changes")
    args = parser.parse_args(argv)

    if args.demo:
        from .demo import DemoSystem

        system = DemoSystem(finished=args.screen == "dashboard")
    else:
        if sys.platform != "linux":
            return "open-erp-setup sets up the Linux server, so it only runs there. To look around, add --demo."
        if os.geteuid() != 0:
            return "The setup installs software, so it needs administrator rights. Run:  sudo open-erp-setup"
        from .system import RealSystem

        system = RealSystem()
    from .app import SetupApp

    SetupApp(system, args.screen).run()
    return None


if __name__ == "__main__":
    raise SystemExit(main())
