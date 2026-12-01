"""Frozen-app entry point; PyInstaller needs a script, not the ``python -m`` package form."""

from master_front_end.__main__ import main

if __name__ == "__main__":
    main()
