"""TaskCalendar package."""

import os
import sys

if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
    try:
        import importlib.util

        spec = importlib.util.find_spec("PySide6")
        if spec and spec.submodule_search_locations:
            for p in spec.submodule_search_locations:
                if os.path.isdir(p):
                    os.add_dll_directory(p)
    except Exception:
        pass

from taskcalendar.app_version import APP_VERSION  # noqa: E402

__version__ = APP_VERSION

