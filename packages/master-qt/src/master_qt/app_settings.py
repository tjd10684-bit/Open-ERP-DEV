"""Where the Qt client keeps window and appearance preferences."""

import os

from PySide6.QtCore import QSettings

SETTINGS_FILE_ENV = "OPEN_ERP_QT_SETTINGS"


def app_settings() -> QSettings:
    """The user's Qt client preferences, or the INI file named by ``OPEN_ERP_QT_SETTINGS`` (tests)."""
    path = os.environ.get(SETTINGS_FILE_ENV)
    if path:
        return QSettings(path, QSettings.Format.IniFormat)
    return QSettings("OpenERP", "QtClient")
