"""Frozen-app entry point; PyInstaller needs a script, not the ``python -m`` package form."""

import sys

if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        from master_front_end.__main__ import run_self_test

        raise SystemExit(run_self_test())
    from master_qt.__main__ import main

    raise SystemExit(main())
